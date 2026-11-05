#!/usr/bin/env python3
"""Langfuseトレースの自動採点 — 根拠の有効性(grounding)版。

役割: ゲートウェイ層のトレースは Langfuse の純正の評価器が採点するため、
本scorerは**アプリ層(Dify)のRAGトレース専用**。Dify連携は旧来型ingestionで
純正評価器が発火しない(OTel限定問題)ので、その穴をここで埋める:

  新着トレース取得(public API)
    → dataset_retrieval観測がある(=RAG)トレースだけ対象
    → 質問+取得チャンク+回答を判定モデル(JUDGE_MODEL)へ
    → 「回答は出典に裏付けられているか」を Scores API で書き戻し

スコア名 "grounding"(1=裏付けあり/0=裏付けなし)+ comment に理由文。
指標「根拠の有効性」(ISO/IEC 25059 の functional correctness)を測る。
検索なしトレース(ゲートウェイ経由等)は既読マークのみ=二重採点しない。
状態は /out/scorer_state.json。conductorの5分ループから run_once()(SCORER_ENABLED=1)。
単体実行: python /app/langfuse_scorer.py
"""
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
STATE = os.path.join(os.getenv("OUT_DIR", "/out"), "scorer_state.json")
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
    req = urllib.request.Request(f"{LF_HOST}{path}", data=json.dumps(body).encode(),
                                 headers={"Authorization": _auth(),
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def _judge_grounding(q, a, ctx):
    prompt = GROUNDING_PROMPT.format(q=q[:1000], ctx=ctx[:8000], a=a[:3000])
    body = {"model": JUDGE_MODEL, "temperature": 0, "max_tokens": 300,
            "messages": [{"role": "user", "content": prompt}]}
    req = urllib.request.Request(JUDGE_URL, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json",
                                          # ゲートウェイ経由では仮想キーが要る(直接 vLLM でも無視されるだけ)
                                          "Authorization": f"Bearer {os.getenv('GATEWAY_API_KEY', 'EMPTY')}"})
    with urllib.request.urlopen(req, timeout=120) as r:
        text = json.load(r)["choices"][0]["message"]["content"]
    m = re.search(r"判定[:：]\s*(yes|no)", text, re.I)
    ok = bool(m and m.group(1).lower() == "yes")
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
                q = c if isinstance(c, str) else json.dumps(c, ensure_ascii=False)
                break
    elif isinstance(inp, str):
        q = inp
    # 回答: [{"role":"assistant","content":...}] / {"content":...} / 文字列
    if isinstance(out, list):
        for m in reversed(out):
            if isinstance(m, dict) and m.get("content"):
                a = m["content"] if isinstance(m["content"], str) else json.dumps(m["content"], ensure_ascii=False)
                break
    elif isinstance(out, dict):
        a = out.get("answer") or out.get("content") or out.get("text") or (
            out.get("message", {}).get("content") if isinstance(out.get("message"), dict) else None)
        if a is None:
            a = json.dumps(out, ensure_ascii=False)
    elif isinstance(out, str):
        a = out
    return (q or None), (a or None)


def _extract_context(trace):
    """dataset_retrieval観測から取得チャンク本文を連結して返す。無ければ None。"""
    for o in trace.get("observations", []) or []:
        if o.get("name") != "dataset_retrieval":
            continue
        out = o.get("output")
        if isinstance(out, str):
            try:
                out = json.loads(out)
            except Exception:
                continue
        if not isinstance(out, dict):
            continue
        chunks = [d.get("page_content", "") for d in out.get("documents", [])
                  if isinstance(d, dict) and d.get("page_content")]
        if chunks:
            return "\n--- chunk ---\n".join(chunks)
    return None


def run_once(limit=20, log=print):
    if not (LF_PK and LF_SK):
        log("[scorer] Langfuse鍵なし。スキップ")
        return 0
    try:
        state = json.load(open(STATE))
    except Exception:
        state = {"scored": []}
    scored = set(state["scored"])

    traces = _get("/api/public/traces", {"limit": limit, "orderBy": "timestamp.desc"}).get("data", [])
    n_new = 0
    for t in traces:
        tid = t["id"]
        if tid in scored:
            continue
        # trace一覧はinput/output/observationsが省略されるので個別取得
        full = _get(f"/api/public/traces/{tid}")
        ctx = _extract_context(full)
        if not ctx:
            scored.add(tid)          # RAGトレース以外は対象外(純正評価器の縄張り)
            continue
        q, a = _extract_qa(full)
        if not q or not a:
            scored.add(tid)
            continue
        try:
            ok, reason = _judge_grounding(q, a, ctx)
        except Exception as e:
            log(f"[scorer] judge失敗 {tid[:8]}: {type(e).__name__}")
            continue                 # 次周で再試行
        _post("/api/public/scores", {"traceId": tid, "name": SCORE_NAME,
                                     "value": 1 if ok else 0, "dataType": "NUMERIC",
                                     "comment": reason})
        scored.add(tid)
        n_new += 1
        log(f"[scorer] {tid[:8]} grounding {'○' if ok else '✕'} {reason[:60]}")
    state["scored"] = list(scored)[-2000:]
    with open(STATE, "w") as f:
        json.dump(state, f)
    if n_new:
        log(f"[scorer] {n_new}件採点")
    return n_new


if __name__ == "__main__":
    run_once()
