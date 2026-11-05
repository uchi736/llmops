#!/usr/bin/env python3
"""評価セット拡張: 既存の QA に新規生成の問いを足して増やし、3分割する。

目的はスコア向上ではなく、劣化を検知できる評価の基準を作ること。
  tune   : 最適化(Optuna/GEPA)に使ってよい
  dev    : 昇格ゲートの採点用(最適化には見せない)
  golden : 固定回帰セット。最適化にもゲートにも使わない。劣化検知の基準線。

生成は概念を問う形式(用語の意味・目的・特徴を問う)で、生成モデル(GEN_BASE / GEN_MODEL)を HTTP で呼ぶ。
生成した問いは自己検証ゲートを通ったものだけを採用する。

使い方(ジョブのコンテナ内。compose からは docker compose run --rm --entrypoint python optimize /app/make_evalset.py ...):
  python /app/make_evalset.py --target-new 110          # 生成+分割(1時間弱)
  python /app/make_evalset.py --target-new 0            # 既存の問題(LEGACY_QA)だけで分割(生成なし)
"""
import argparse
import json
import os
import random
import re
import urllib.request

GEN_BASE = os.getenv("GEN_BASE", "http://gemma4-31b:8000/v1")
GEN_MODEL = os.getenv("GEN_MODEL", "google/gemma-4-31B-it")
CORPUS = os.getenv("CORPUS", "/data/corpus.jsonl")
LEGACY = os.getenv("LEGACY_QA", "/data/qa_legacy.jsonl")
OUT_DIR = os.getenv("OUT_DIR", "/out")
SEED = 42

# 概念を問う問いの生成プロンプト
GEN_PROMPT = """以下は技術文書の抜粋です。この文書に登場する専門用語・手法・概念を1つ選び、その「意味・目的・特徴」を問う質問と、文書の内容に基づく簡潔な答え(1〜2文)を作成してください。

制約:
- term には選んだ用語そのもの(固有名詞・手法名・概念名)を入れる
- question は term の意味/目的/特徴を問う(「この文書」等の指示語は使わない。単独で意味が通るように)
- answer は文書の記述に基づく説明(1〜2文、120字以内)。固有の数値の暗記ではなく概念の説明にする
- 一般常識でなく、この分野の専門概念を選ぶ

出力は次のJSONのみ(他の文字を一切出力しない):
{{"term": "...", "question": "...", "answer": "..."}}

--- 文書 ---
{doc}
--- ここまで ---"""

# 品質ゲート: 評価セットに入れる前に自己検証する
VERIFY_PROMPT = """次の文書・質問・答えについて、以下を判定してください。
(a) 質問は文書を見なくても単独で意味が通るか
(b) 答えは文書の記述だけを根拠として正しいか
(c) 問われているのは工業・機械・エネルギー・化学・保安法規など技術分野の専門概念か
    (政治・経済・歴史・一般常識の話題なら no)

すべて満たすなら「判定: yes」、1つでも欠けるなら「判定: no」。理由を1文添えて、最後の行に判定だけを書く。

--- 文書 ---
{doc}
--- 質問 ---
{q}
--- 答え ---
{a}"""


def chat(prompt, max_tokens=400, temperature=0.7):
    body = {"model": GEN_MODEL, "temperature": temperature, "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt}]}
    req = urllib.request.Request(f"{GEN_BASE}/chat/completions",
                                 data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json",
                                          # ゲートウェイ経由では仮想キーが要る(直接 vLLM でも無視されるだけ)
                                          "Authorization": f"Bearer {os.getenv('GATEWAY_API_KEY', 'EMPTY')}"})
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.load(r)["choices"][0]["message"]["content"]


def extract_json(text):
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
        return {k: str(d[k]).strip() for k in ("term", "question", "answer") if k in d}
    except Exception:
        return None


def norm(s):
    return re.sub(r"\s+", "", s or "")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--target-new", type=int, default=110, help="新規生成の目標数")
    ap.add_argument("--out", default=os.path.join(OUT_DIR, "evalset"))
    args = ap.parse_args()
    rng = random.Random(SEED)

    corpus = [json.loads(l)["text"] for l in open(CORPUS) if l.strip()]
    legacy_raw = [json.loads(l) for l in open(LEGACY) if l.strip()]
    legacy = [{"question": d["question"], "gold": d["answer"], "source": d["source"],
               "term": d.get("term", ""), "origin": "legacy"} for d in legacy_raw]
    print(f"[data] corpus={len(corpus)} legacy={len(legacy)}")

    # 既出のsource/term/questionは新規生成から除外
    used_src = {norm(d["source"])[:200] for d in legacy}
    used_term = {norm(d["term"]) for d in legacy}
    used_q = {norm(d["question"]) for d in legacy}

    cand = [i for i, t in enumerate(corpus)
            if len(t) >= 200 and norm(t)[:200] not in used_src]
    rng.shuffle(cand)
    print(f"[gen] 候補chunk={len(cand)} 目標={args.target_new}")

    new_items, tried = [], 0
    for ci in cand:
        if len(new_items) >= args.target_new:
            break
        tried += 1
        doc = corpus[ci][:2400]
        try:
            qa = extract_json(chat(GEN_PROMPT.format(doc=doc)))
        except Exception as e:
            print(f"  gen error({type(e).__name__}) chunk={ci}")
            continue
        # 形式の検査(必須項目・用語が文書にあるか・答えの長さ・既出の問いとの重複)
        if not qa or not all(qa.get(k) for k in ("term", "question", "answer")):
            continue
        if norm(qa["term"]) not in norm(doc) or not (10 <= len(qa["answer"]) <= 160):
            continue
        if norm(qa["question"]) in used_q or norm(qa["term"]) in used_term:
            continue
        # 自己検証ゲート(temperature 0)
        try:
            v = chat(VERIFY_PROMPT.format(doc=doc, q=qa["question"], a=qa["answer"]),
                     max_tokens=200, temperature=0.0)
        except Exception:
            continue
        if not re.search(r"判定[:：]\s*yes", v, re.I):
            continue
        used_q.add(norm(qa["question"]))
        used_term.add(norm(qa["term"]))
        new_items.append({"question": qa["question"], "gold": qa["answer"],
                          "source": corpus[ci], "term": qa["term"], "origin": "gen"})
        if len(new_items) % 10 == 0:
            print(f"  [gen] {len(new_items)}/{args.target_new} (試行{tried})")

    print(f"[gen] 採用{len(new_items)} / 試行{tried}")

    # 層化3分割(legacy/genそれぞれをシャッフルして比例配分)
    allq = legacy + new_items
    rng2 = random.Random(SEED)
    splits = {"tune": [], "dev": [], "golden": []}
    for origin in ("legacy", "gen"):
        grp = [d for d in allq if d["origin"] == origin]
        rng2.shuffle(grp)
        n = len(grp)
        n_gold, n_dev = round(n * 0.20), round(n * 0.27)
        splits["golden"] += grp[:n_gold]
        splits["dev"] += grp[n_gold:n_gold + n_dev]
        splits["tune"] += grp[n_gold + n_dev:]

    os.makedirs(args.out, exist_ok=True)
    for name, rows in splits.items():
        rng2.shuffle(rows)
        with open(os.path.join(args.out, f"{name}.jsonl"), "w") as f:
            for d in rows:
                f.write(json.dumps(d, ensure_ascii=False) + "\n")
    manifest = {"seed": SEED, "generator": GEN_MODEL, "legacy": len(legacy),
                "generated": len(new_items),
                "sizes": {k: len(v) for k, v in splits.items()},
                "note": "goldenは最適化・ゲート採点に使用禁止(固定回帰セット)"}
    with open(os.path.join(args.out, "manifest.json"), "w") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    print(f"[out] {args.out}: " + " ".join(f"{k}={len(v)}" for k, v in splits.items()))


if __name__ == "__main__":
    main()
