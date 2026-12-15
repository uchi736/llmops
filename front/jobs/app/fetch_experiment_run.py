#!/usr/bin/env python3
"""Langfuse の実験(データセットの run)から、問いごとの回答・自動採点・検索結果を取り出して jsonl に書く。

用途: 問いごとの正誤付け、同じ設定で繰り返した実行のばらつきの集計、回帰の判定(regression_check.py)の入力。
出力 1 行 = {qid, type, question, reference, evidence, gold_chunks, answer, scores, context, trace_id, dify_message_id}

実行(dify-eval の環境で): docker compose run --rm --entrypoint python dify-eval /app/fetch_experiment_run.py \
    --dataset "<データセット名>" --run "<run 名>" --out /out/runs/<run 名>.jsonl
"""
import argparse
import json
import os
import re

from langfuse import get_client


def _obs_list(trace):
    return getattr(trace, "observations", None) or []


def _retrieved(lf, message_id):
    """Dify 側のトレース(id = message_id)の入力から、回答に渡された文脈(<context>…</context>)を取り出す。
    この構成の Dify のトレースは子の観測を持たず、検索結果はシステムプロンプトの中にだけ残る。"""
    if not message_id:
        return ""
    try:
        tr = lf.api.trace.get(message_id)
    except Exception:
        return ""
    # 利用者が書いたタグは根拠に含めない。ここは旧実験の調査用。
    inp = tr.input
    messages = (inp.get("message") or inp.get("messages")) if isinstance(inp, dict) else inp
    if not isinstance(messages, list):
        return ""
    contexts = []
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "system":
            continue
        text = msg.get("text") or msg.get("content")
        if isinstance(text, str):
            contexts.extend(v.strip() for v in re.findall(r"<context>(.*?)</context>", text, re.S)
                            if v.strip())
    return contexts[0] if len(contexts) == 1 else ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", required=True)
    ap.add_argument("--run", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--no-retrieval", action="store_true")
    args = ap.parse_args()
    lf = get_client()
    ds = lf.get_dataset(args.dataset)
    items = {it.id: it for it in ds.items}
    page, rows = 1, []
    while True:
        res = lf.api.dataset_run_items.list(dataset_id=ds.id, run_name=args.run, page=page, limit=100)
        rows += res.data
        if page >= getattr(res.meta, "total_pages", 1):
            break
        page += 1
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    n_ok = 0
    with open(args.out, "w", encoding="utf-8") as f:
        for ri in rows:
            it = items.get(ri.dataset_item_id)
            meta = (it.metadata or {}) if it else {}
            tr = lf.api.trace.get(ri.trace_id)
            answer, mid = None, None
            for o in _obs_list(tr):
                if getattr(o, "name", "") == "dify-chat-messages":
                    answer = o.output if isinstance(o.output, str) else (o.output or {}).get("answer") if isinstance(o.output, dict) else o.output
                    mid = (o.metadata or {}).get("dify_message_id") if isinstance(o.metadata, dict) else None
            if answer is None:
                answer = tr.output if isinstance(tr.output, str) else None
            scores = {}
            for sc in getattr(tr, "scores", None) or []:
                scores[getattr(sc, "name", "?")] = getattr(sc, "value", None)
            n_ok += answer is not None
            f.write(json.dumps({
                "qid": meta.get("qid") if meta.get("qid") is not None else ri.dataset_item_id, "type": meta.get("type"), "source": meta.get("source"),
                "question": it.input if it else None, "reference": it.expected_output if it else None,
                "evidence": meta.get("evidence"), "gold_chunks": meta.get("gold_chunks"),
                "answer": answer, "scores": scores,
                "context": "" if args.no_retrieval else _retrieved(lf, mid),
                "trace_id": ri.trace_id, "dify_message_id": mid,
            }, ensure_ascii=False) + "\n")
    print(f"run={args.run} items={len(rows)} with_answer={n_ok} -> {args.out}")


if __name__ == "__main__":
    main()
