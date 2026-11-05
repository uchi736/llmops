#!/usr/bin/env python3
"""Dify アプリ経由のオフライン評価 — Langfuse データセットを実験(Dataset Run)として流す。

  データセットのアイテム(質問+正解)を SDK で取得
    → 質問を Dify アプリの API へ(Dify は普段どおり自分のトレースを Langfuse へ送る)
    → SDK の run_experiment が1問ごとに実験のトレースを作り、アイテムに紐付ける

採点はここではしない。実験向けの評価器(公開API: target=experiment)が、実験のトレースの
ルート観測(input=質問 / output=回答 / expected_output=正解)を見て採点する。

なぜ Dify のトレースをそのまま紐付けないか(Langfuse 3.225.9 の実装による):
  実験向けの評価器は OTel 取り込みのルート観測だけを見る(scheduleObservationEvals)。
  Dify の連携は旧来型 ingestion なので、Dify のトレースを紐付けても採点されない。
  そこで SDK(OTel)で実験のトレースを別に作り、Dify のトレースへの参照は子の観測に残す。
  ※ chat 型アプリは X-Trace-Id を無視する(トレースID = message_id)ため同一トレースにはできない。

対応は blocking で呼べる chat / advanced-chat のみ(agent-chat は streaming 専用、workflow は未対応)。
回答モデル(gemma)が並列の要求でハングするのを避けるため、1問ずつ直列に流す(max_concurrency=1)。
実行: docker compose run --rm dify-eval --dataset "<データセット名>" --limit 3
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

from langfuse import Langfuse

DIFY_BASE = os.getenv("DIFY_BASE", "http://api:5001/v1")
DIFY_KEY = os.getenv("DIFY_API_KEY", "")
DIFY_USER = os.getenv("DIFY_USER", "offline-eval")
DIFY_TIMEOUT = int(os.getenv("DIFY_TIMEOUT", "300"))
RATE_LIMIT_RETRIES = int(os.getenv("DIFY_RATE_LIMIT_RETRIES", "3"))   # ゲートウェイの 429 を受けた時の再送回数
RATE_LIMIT_WAIT = int(os.getenv("DIFY_RATE_LIMIT_WAIT", "70"))         # 再送までの待ち秒数(上限の窓 60 秒より長く)
LF_UI = os.getenv("LANGFUSE_UI_URL", os.getenv("LANGFUSE_HOST", ""))   # 結果を開くブラウザ用URL


def _dify(method, path, body=None, trace_id=None):
    headers = {"Authorization": f"Bearer {DIFY_KEY}"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if trace_id:
        headers["X-Trace-Id"] = trace_id
    req = urllib.request.Request(f"{DIFY_BASE}{path}", method=method, headers=headers,
                                 data=json.dumps(body).encode() if body is not None else None)
    with urllib.request.urlopen(req, timeout=DIFY_TIMEOUT) as r:
        return json.load(r)


def _err(e):
    """HTTPError は本文に理由が入っている(Dify の provider エラー等)ので一緒に出す。"""
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code} {e.read().decode(errors='replace')[:200]}"
    return f"{type(e).__name__}: {e}"


def _question(inp):
    """アイテムの input から質問文を取り出す(文字列 or {"question"|"query"|"input"|"text": ...})。"""
    if isinstance(inp, str):
        return inp
    if isinstance(inp, dict):
        for key in ("question", "query", "input", "text"):
            if isinstance(inp.get(key), str):
                return inp[key]
    return json.dumps(inp, ensure_ascii=False)


def _ui(url):
    """SDK が返すURLはコンテナ間のホスト名なので、ブラウザ用に差し替える。"""
    if not url or not LF_UI:
        return url
    return LF_UI.rstrip("/") + url[url.find("/project/"):] if "/project/" in url else url


def run(dataset, run_name=None, limit=0, description=None, dry_run=False, log=print):
    if not (os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY") and DIFY_KEY):
        log("[exp] 鍵なし(LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY / DIFY_API_KEY)。中止")
        return 1
    app = _dify("GET", "/info")
    name, mode = app.get("name", "dify"), app.get("mode")
    if mode not in ("chat", "advanced-chat"):
        log(f"[exp] 未対応のアプリ種別: {mode}(chat / advanced-chat のみ)。中止")
        return 1
    lf = Langfuse()
    items = [it for it in lf.get_dataset(dataset).items if getattr(it, "status", "ACTIVE") == "ACTIVE"]
    if limit:
        items = items[:limit]
    run_name = run_name or f"{name}-{time.strftime('%Y%m%d-%H%M')}"
    log(f"[exp] {dataset} {len(items)}問 → Dify「{name}」({mode})  run={run_name}")
    if dry_run:
        for it in items:
            log(f"[exp] (dry-run) {it.id[:8]} {_question(it.input)[:60]}")
        return 0
    project_id = lf.api.projects.get().data[0].id
    state = {"i": 0, "ok": 0}

    def task(*, item, **_):
        state["i"] += 1
        q = _question(item.input)
        # Dify の呼び出しは子の観測として残し、Dify 側トレースへの参照(message_id)もここに置く
        with lf.start_as_current_observation(name="dify-chat-messages", input={"query": q}) as obs:
            body = {"inputs": {}, "query": q, "response_mode": "blocking", "user": DIFY_USER,
                    "auto_generate_name": False}   # 会話名の自動生成は余計なLLM呼び出しとトレースを生むので切る
            for attempt in range(RATE_LIMIT_RETRIES + 1):
                try:
                    res = _dify("POST", "/chat-messages", body=body)
                    break
                except Exception as e:
                    msg = _err(e)
                    # ゲートウェイの回数・トークン上限(429)は待てば通るので、待って同じ問いを再送する
                    if ("429" in msg or "Rate limit" in msg) and attempt < RATE_LIMIT_RETRIES:
                        log(f"[exp] {state['i']}/{len(items)} … 上限で拒否、{RATE_LIMIT_WAIT}秒待って再送({attempt + 1}/{RATE_LIMIT_RETRIES})")
                        time.sleep(RATE_LIMIT_WAIT)
                        continue
                    log(f"[exp] {state['i']}/{len(items)} ✕ Dify失敗 {msg}")
                    raise
            answer = (res.get("answer") or "").strip()
            mid = res.get("message_id")
            obs.update(output=answer, metadata={
                "dify_message_id": mid, "dify_conversation_id": res.get("conversation_id"),
                "dify_trace_url": f"{LF_UI}/project/{project_id}/traces/{mid}" if LF_UI and mid else None})
        state["ok"] += 1
        log(f"[exp] {state['i']}/{len(items)} ○ Q: {q[:30]} → A: {answer[:40]!r}")
        return answer

    result = lf.run_experiment(
        name=f"dify:{name}", run_name=run_name, description=description, data=items, task=task,
        max_concurrency=1, metadata={"dify_app": name, "dify_mode": mode})
    lf.flush()
    log(f"[exp] 完了 {state['ok']}/{len(items)}問  run={run_name}")
    url = _ui(getattr(result, "dataset_run_url", None))
    if url:
        log(f"[exp] 結果: {url}")
    lf.shutdown()
    return 0 if state["ok"] == len(items) else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Langfuse データセットを Dify アプリに流して実験として記録する")
    ap.add_argument("--dataset", required=True, help="Langfuse のデータセット名")
    ap.add_argument("--run-name", help="実験名(既定: <Difyアプリ名>-<日時>)")
    ap.add_argument("--limit", type=int, default=0, help="先頭から何問流すか(0=全問)")
    ap.add_argument("--description", help="実験の説明(Langfuse の run に残る)")
    ap.add_argument("--dry-run", action="store_true", help="Dify には流さず、対象アプリとアイテムだけ表示")
    a = ap.parse_args()
    sys.exit(run(a.dataset, a.run_name, a.limit, a.description, a.dry_run))
