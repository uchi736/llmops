#!/usr/bin/env python3
"""領域内の非同期採点。収集と採点を分け、遅着と送信失敗を再処理する。"""

import hashlib
import trace_state
import base64
import json
import os
import re
import urllib.parse
import urllib.request

LF_HOST = os.getenv("LANGFUSE_HOST", "http://langfuse-web:3000")
LF_PK = os.getenv("LANGFUSE_PUBLIC_KEY", "")
LF_SK = os.getenv("LANGFUSE_SECRET_KEY", "")
JUDGE_URL = os.getenv("JUDGE_URL", "http://gemma4:8000/v1/chat/completions")
JUDGE_MODEL = os.getenv("JUDGE_MODEL", "google/gemma-4-26B-A4B-it")
STATE = os.path.join(os.getenv("OUT_DIR", "/out"), "scorer.sqlite3")
SCORE_NAME = "grounding"

GROUNDING_PROMPT = """あなたは技術文書QAの監査員です。回答が「出典チャンク」の内容に裏付けられているかを検査します。
基準: 回答の主要な主張(数値・固有名詞・因果関係)が出典のどこかに根拠を持つなら裏付けあり。
出典に無い数値や事実を述べていたら裏付けなし。「資料にありません」等の正直な不知は裏付けありとみなす。
1〜2文で理由(裏付けなしの場合はどの主張が出典に無いか)を述べ、最後の行に必ず「判定: yes」か「判定: no」だけを書く。

--- 質問 ---
{q}
--- 出典チャンク ---
{ctx}
--- 回答 ---
{a}"""


def _auth():
    return "Basic " + base64.b64encode(f"{LF_PK}:{LF_SK}".encode()).decode()


def _get(path, params=None):
    url = f"{LF_HOST}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Authorization": _auth()})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def _post(path, body):
    req = urllib.request.Request(
        f"{LF_HOST}{path}",
        data=json.dumps(body).encode(),
        headers={"Authorization": _auth(), "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def _judge_grounding(q, a, ctx):
    prompt = GROUNDING_PROMPT.format(q=q, ctx=ctx, a=a)
    body = {
        "model": JUDGE_MODEL,
        "temperature": 0,
        "max_tokens": 300,
        "messages": [{"role": "user", "content": prompt}],
    }
    req = urllib.request.Request(
        JUDGE_URL,
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            # ゲートウェイ経由では仮想キーが要る(直接 vLLM でも無視されるだけ)
            "Authorization": f"Bearer {os.getenv('GATEWAY_API_KEY', 'EMPTY')}",
        },
    )
    with urllib.request.urlopen(req, timeout=120) as r:
        text = json.load(r)["choices"][0]["message"]["content"]
    if not isinstance(text, str) or not text.strip():
        raise ValueError("empty judgement")
    m = re.fullmatch(r"判定[:：]\s*(yes|no)", text.strip().splitlines()[-1], re.I)
    if not m:
        raise ValueError("invalid judgement")
    ok = m.group(1).lower() == "yes"
    return ok, text.strip().replace("\n", " ")[:400]


def _extract_qa(trace):
    """Dify/LiteLLM系トレースから (質問, 回答) を推定。取れなければ (None, None)。"""
    q = a = None
    inp, out = trace.get("input"), trace.get("output")
    # 質問: message/messages配列の最後のuser発話(Difyはtextキー、OpenAI系はcontentキー)
    msgs = None
    if isinstance(inp, dict):
        for key in ("message", "messages"):
            if isinstance(inp.get(key), list):
                msgs = inp[key]
                break
    elif isinstance(inp, list):
        msgs = inp
    if msgs:
        for m in reversed(msgs):
            if isinstance(m, dict) and m.get("role") == "user":
                c = m.get("text") or m.get("content")
                q = c if isinstance(c, str) else None
                break
    elif isinstance(inp, str):
        q = inp
    # 回答: [{"role":"assistant","content":...}] / {"content":...} / 文字列
    if isinstance(out, list):
        for m in reversed(out):
            if isinstance(m, dict) and m.get("role", "assistant") == "assistant" and m.get("content"):
                a = (
                    m["content"]
                    if isinstance(m["content"], str)
                    else json.dumps(m["content"], ensure_ascii=False)
                )
                break
    elif isinstance(out, dict):
        a = (
            out.get("answer")
            or out.get("content")
            or out.get("text")
            or (out.get("message", {}).get("content") if isinstance(out.get("message"), dict) else None)
        )
    elif isinstance(out, str):
        a = out
    return tuple(v.strip() if isinstance(v, str) and v.strip() else None for v in (q, a))


def _context(trace):
    meta = trace.get("metadata") or {}
    if meta.get("retrieval_required") is False:
        return "not_applicable", None
    docs = meta.get("presented_documents")
    if docs is None:
        obs = [o for o in trace.get("observations") or [] if o.get("name") == "dataset_retrieval"]
        if not obs and meta.get("retrieval_required") is not True:
            return "unknown", None
        if len(obs) != 1:
            return "missing", None
        out = obs[0].get("output")
        if isinstance(out, str):
            try:
                out = json.loads(out)
            except ValueError:
                return "missing", None
        docs = out.get("documents") if isinstance(out, dict) else None
    if docs == []:
        return "no_documents", None
    if not isinstance(docs, list):
        return "missing", None
    chunks = [d.get("page_content") if isinstance(d, dict) else d for d in docs]
    if not all(isinstance(c, str) and c.strip() for c in chunks):
        return "missing", None
    return "ready", "\n--- chunk ---\n".join(chunks)


def _score(db, key, trace, remote):
    """Return (new posts, needs another fetch). Retry the same score ID and value."""
    sid = trace_state.score_id(*key)
    row = db.execute("SELECT status,value FROM scores WHERE score_id=?", (sid,)).fetchone()
    if row and row[0] in ("scored", "shadow"):
        return 0, False
    for score in remote:
        if (
            isinstance(score, dict)
            and score.get("name") == SCORE_NAME
            and (score.get("observationId") or "") == key[2]
            and not (score.get("metadata") or {}).get("scoring_version")
            and score.get("id") != sid
        ):
            trace_state.record(db, key, "legacy")
            return 0, False
        if isinstance(score, dict) and score.get("id") == sid:
            trace_state.record(db, key, "scored", score["value"])
            return 0, False
    reason = ""
    if row and row[0] == "sending":
        value = row[1]
    else:
        state, ctx = _context(trace)
        if state != "ready":
            trace_state.record(db, key, state)
            return 0, state in ("missing", "unknown")
        q, a = _extract_qa(trace)
        if not q or not a:
            trace_state.record(db, key, "missing")
            return 0, True
        try:
            ok, reason = _judge_grounding(q, a, ctx)
            value = int(ok)
        except Exception:
            trace_state.record(db, key, "judge_failed")
            return 0, True
    if os.getenv("SCORER_WRITEBACK", "0") != "1":
        trace_state.record(db, key, "shadow", value)
        return 0, False
    trace_state.record(db, key, "sending", value)
    body = {
        "id": sid,
        "traceId": key[1],
        "name": SCORE_NAME,
        "value": value,
        "dataType": "NUMERIC",
        "comment": reason,
        "metadata": {"scoring_version": key[3], "judge": JUDGE_MODEL},
    }
    if key[2]:
        body["observationId"] = key[2]
    _post("/api/public/scores", body)
    trace_state.record(db, key, "scored", value)
    return 1, False


def run_once(limit=20, log=print):
    if not (LF_PK and LF_SK):
        log("[scorer] Langfuse鍵なし。スキップ")
        return 0
    project = hashlib.sha256((LF_HOST + "/" + LF_PK).encode()).hexdigest()
    version = hashlib.sha256(
        json.dumps(
            [
                GROUNDING_PROMPT,
                JUDGE_MODEL,
                os.getenv("SCORER_VERSION", "1"),
                os.getenv("SCORER_WRITEBACK", "0"),
            ]
        ).encode()
    ).hexdigest()
    total = 0
    with trace_state.inbox(STATE) as db:
        trace_state.collect(
            db,
            project,
            version,
            _get,
            limit,
            int(os.getenv("SCORER_OVERLAP_SECONDS", "900")),
            int(os.getenv("SCORER_LOOKBACK_SECONDS", "3600")),
        )
        pending = db.execute(
            """SELECT trace FROM queue WHERE project=? AND version=?
                             ORDER BY rowid LIMIT ?""",
            (project, version, int(os.getenv("SCORER_BATCH", "200"))),
        ).fetchall()
        for (tid,) in pending:
            try:
                full = _get("/api/public/traces/" + urllib.parse.quote(tid, safe=""))
                meta = full.get("metadata") or {}
                excluded = {
                    "experiment",
                    "evaluation",
                    "development",
                    "monitoring",
                    "caller:bench",
                    "caller:probe",
                    "offline-eval",
                    "scorer",
                }
                labels = set(full.get("tags") or []) | {
                    full.get("environment"),
                    full.get("userId"),
                    meta.get("origin"),
                    meta.get("caller"),
                }
                retry = False
                if not labels & excluded and not meta.get("dify_message_id"):
                    nodes = [
                        o
                        for o in full.get("observations") or []
                        if (o.get("metadata") or {}).get("evaluation_node") is True
                    ]
                    for node in nodes or [full]:
                        key = (project, tid, node["id"] if nodes else "", version)
                        added, again = _score(db, key, node, full.get("scores") or [])
                        total += added
                        retry |= again
            except Exception as exc:
                log("[scorer] retry " + type(exc).__name__)
                retry = True
            with db:
                args = (project, tid, version)
                if retry:
                    # Rotate to the tail so a burst of new arrivals cannot starve old retries.
                    db.execute(
                        """INSERT OR REPLACE INTO queue(project,trace,version,attempt)
                        SELECT project,trace,version,attempt+1 FROM queue
                        WHERE project=? AND trace=? AND version=?""",
                        args,
                    )
                else:
                    db.execute("INSERT OR IGNORE INTO finished VALUES(?,?,?)", args)
                    db.execute("DELETE FROM queue WHERE project=? AND trace=? AND version=?", args)
        log("[scorer] " + json.dumps(trace_state.summary(db, project, version)))
    return total


if __name__ == "__main__":
    run_once()
