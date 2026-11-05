#!/usr/bin/env python3
"""法令適合チェックUC用データ生成: 条文チャンク → (適合例, 不備注入例) のペアを合成。

タスク定義(条文カバレッジ問題は対象外・条文は文脈で与えられる前提):
  入力: 条文(article) + 対象文書(document)
  出力: 適合/不適合 の判定 + 不適合なら指摘

各条文チャンクから2例(適合1・不適合1)を生成するので、ラベルは自動で正確。
不適合例は「適合例とほぼ同文だが違反を1箇所だけ注入」なので、表面的な文体では
判別できず、条文と突き合わせないと解けない(=チェック能力を測れる)。

使い方(ジョブのコンテナ内。compose からは docker compose run --rm --entrypoint python optimize /app/make_checkset.py ...):
  python /app/make_checkset.py --target 60          # 60ペア=120例を生成して3分割
"""
import argparse
import json
import os
import random
import re
import urllib.request

GEN_BASE = os.getenv("GEN_BASE", "http://gemma4:8000/v1")
GEN_MODEL = os.getenv("GEN_MODEL", "google/gemma-4-26B-A4B-it")
CORPUS = os.getenv("CORPUS", "/data/corpus.jsonl")
OUT_DIR = os.getenv("OUT_DIR", "/out")
SEED = 42

GEN_PROMPT = """以下は技術法令・規格の条文抜粋です。この条文に含まれる具体的な規定(数値基準・必須要件・資格要件・手続き等)を1つ選び、架空の会社の「設計記述または作業手順記述」を2通り作成してください。

1) compliant: その規定を満たしている記述(2〜4文。具体的な数値・手配・記載を含む現実的な文)
2) noncompliant: compliantとほぼ同じ内容だが、選んだ規定への違反を1箇所だけ含む記述
   (数値を規定外にする / 必須の措置・記載を欠落させる / 資格・手続きを満たさない、のいずれか)
3) violation: noncompliantが条文のどの規定にどう違反しているかの説明(1〜2文)

制約:
- 文体は両者で揃える(違反箇所以外は同じ内容にする)
- 条文を読まずに文面だけで見分けられる書き方(「違反して」等の露骨な語)は禁止
- rule には選んだ規定の要約を書く

出力は次のJSONのみ(他の文字を出力しない):
{{"rule": "...", "compliant": "...", "noncompliant": "...", "violation": "..."}}

--- 条文 ---
{doc}
--- ここまで ---"""

VERIFY_PROMPT = """次の条文と2つの記述について判定してください。
(a) 記述Aは、条文の「{rule}」の規定に適合しているか
(b) 記述Bは、「{violation}」の通りにこの規定へ違反しているか
(c) 記述Bの違反は、条文と照合して初めて分かるものか(文面だけで露骨に分かる書き方ではないか)

すべて満たすなら「判定: yes」、1つでも欠けるなら「判定: no」。理由を1文添えて、最後の行に判定だけを書く。

--- 条文 ---
{doc}
--- 記述A ---
{comp}
--- 記述B ---
{noncomp}"""

# 規範的な条文チャンクの抽出(数値基準や義務規定を含むもの)
NORM_PAT = re.compile(r"しなければならない|してはならない|以上|以下|超える|未満|適合する|定めるところ|規定")


def chat(prompt, max_tokens=700, temperature=0.7):
    body = {"model": GEN_MODEL, "temperature": temperature, "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt}]}
    req = urllib.request.Request(f"{GEN_BASE}/chat/completions",
                                 data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json",
                                          # ゲートウェイ経由では仮想キーが要る(直接 vLLM でも無視されるだけ)
                                          "Authorization": f"Bearer {os.getenv('GATEWAY_API_KEY', 'EMPTY')}"})
    with urllib.request.urlopen(req, timeout=240) as r:
        return json.load(r)["choices"][0]["message"]["content"]


def extract_json(text):
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
        return {k: str(d[k]).strip() for k in ("rule", "compliant", "noncompliant", "violation")
                if k in d}
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", type=int, default=60, help="生成ペア数(×2例)")
    ap.add_argument("--out", default=os.path.join(OUT_DIR, "checkset"))
    args = ap.parse_args()
    rng = random.Random(SEED)

    corpus = [json.loads(l)["text"] for l in open(CORPUS) if l.strip()]
    # 規範的チャンク: 義務・数値規定の密度が高いもの
    cand = [i for i, t in enumerate(corpus)
            if len(t) >= 400 and len(NORM_PAT.findall(t)) >= 4]
    rng.shuffle(cand)
    print(f"[data] corpus={len(corpus)} 規範的チャンク={len(cand)} 目標={args.target}ペア")

    pairs, tried = [], 0
    for ci in cand:
        if len(pairs) >= args.target:
            break
        tried += 1
        doc = corpus[ci][:2600]
        try:
            qa = extract_json(chat(GEN_PROMPT.format(doc=doc)))
        except Exception as e:
            print(f"  gen error({type(e).__name__})")
            continue
        if not qa or not all(qa.get(k) for k in ("rule", "compliant", "noncompliant", "violation")):
            continue
        if not (60 <= len(qa["compliant"]) <= 600 and 60 <= len(qa["noncompliant"]) <= 600):
            continue
        try:
            v = chat(VERIFY_PROMPT.format(doc=doc, rule=qa["rule"], violation=qa["violation"],
                                          comp=qa["compliant"], noncomp=qa["noncompliant"]),
                     max_tokens=250, temperature=0.0)
        except Exception:
            continue
        if not re.search(r"判定[:：]\s*yes", v, re.I):
            continue
        pairs.append({"article": doc, "rule": qa["rule"], "compliant": qa["compliant"],
                      "noncompliant": qa["noncompliant"], "violation": qa["violation"],
                      "chunk_idx": ci})
        if len(pairs) % 10 == 0:
            print(f"  [gen] {len(pairs)}/{args.target} (試行{tried})")
    print(f"[gen] 採用{len(pairs)}ペア / 試行{tried}")

    # ペア→2例に展開。ペア単位で分割(同じ条文の適合/不適合が別splitに割れてリークするのを防ぐ)
    rng2 = random.Random(SEED)
    rng2.shuffle(pairs)
    n = len(pairs)
    n_gold, n_dev = round(n * 0.20), round(n * 0.27)
    split_pairs = {"golden": pairs[:n_gold], "dev": pairs[n_gold:n_gold + n_dev],
                   "tune": pairs[n_gold + n_dev:]}

    os.makedirs(args.out, exist_ok=True)
    sizes = {}
    for name, ps in split_pairs.items():
        rows = []
        for p in ps:
            base = {"article": p["article"], "rule": p["rule"], "chunk_idx": p["chunk_idx"]}
            rows.append(dict(base, document=p["compliant"], label="適合", violation=""))
            rows.append(dict(base, document=p["noncompliant"], label="不適合",
                             violation=p["violation"]))
        rng2.shuffle(rows)
        with open(os.path.join(args.out, f"{name}.jsonl"), "w") as f:
            for d in rows:
                f.write(json.dumps(d, ensure_ascii=False) + "\n")
        sizes[name] = len(rows)
    with open(os.path.join(args.out, "manifest.json"), "w") as f:
        json.dump({"seed": SEED, "generator": GEN_MODEL, "pairs": n, "sizes": sizes,
                   "task": "compliance-check(条文+文書→適合/不適合+指摘)",
                   "note": "goldenは最適化・ゲート採点に使用禁止。ペア単位分割でリーク防止"},
                  f, ensure_ascii=False, indent=2)
    print(f"[out] {args.out}: " + " ".join(f"{k}={v}" for k, v in sizes.items()))


if __name__ == "__main__":
    main()
