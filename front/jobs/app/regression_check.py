#!/usr/bin/env python3
"""正答率と回帰の判定: 更新前(基準)と更新後(候補)の 2 回の実行を問い単位で比べ、回帰の有無を判定する。

判定の基準: 正→誤 の件数から 誤→正 の件数を引いた差(純減)が、2 問以上(比べた問いが 100 問以上なら 3% 以上)で「回帰あり」。
あわせて McNemar の正確検定(両側)の p 値と、平均点の差を出す。正誤は 2 値(0.5 以上を正)で数える。

入力はどちらも次のいずれか:
  - 正誤付けの jsonl({qid, label})          例: /out/labels/<run 名>.jsonl
  - fetch_experiment_run.py の出力({qid, scores.Correctness}) 例: /out/runs/<run 名>.jsonl
実行: python3 regression_check.py <基準> <候補> [--out 結果.json]
"""
import argparse
import json
import math


def load(path):
    out = {}
    for l in open(path, encoding="utf-8"):
        if not l.strip():
            continue
        d = json.loads(l)
        if "label" in d:
            out[d["qid"]] = float(d["label"])
        else:
            a = str(d.get("answer") or "")
            s = (d.get("scores") or {}).get("Correctness")
            if a and not a.startswith("Error:") and s is not None:
                out[d["qid"]] = float(s)
    return out


def mcnemar_exact(b, c):
    """不一致の対 b(正→誤)と c(誤→正)に対する二項検定(両側)。"""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    p = sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n
    return min(1.0, 2 * p)


def judge(base, cand):
    qs = sorted(set(base) & set(cand))
    b = sum(base[q] >= 0.5 and cand[q] < 0.5 for q in qs)    # 正→誤
    c = sum(base[q] < 0.5 and cand[q] >= 0.5 for q in qs)    # 誤→正
    n = len(qs)
    threshold = 2 if n < 100 else 0.03 * n
    net = b - c
    return {
        "n": n, "right_to_wrong": b, "wrong_to_right": c, "net_regression": net,
        "threshold": round(threshold, 2), "regression": net >= threshold,
        "mcnemar_p": round(mcnemar_exact(b, c), 4),
        "mean_base": round(sum(base[q] for q in qs) / n, 4), "mean_cand": round(sum(cand[q] for q in qs) / n, 4),
        "right_to_wrong_qids": [q for q in qs if base[q] >= 0.5 and cand[q] < 0.5],
        "wrong_to_right_qids": [q for q in qs if base[q] < 0.5 and cand[q] >= 0.5],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("base")
    ap.add_argument("cand")
    ap.add_argument("--out")
    a = ap.parse_args()
    r = judge(load(a.base), load(a.cand))
    r["base"], r["cand"] = a.base, a.cand
    if a.out:
        json.dump(r, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(json.dumps({k: v for k, v in r.items() if not k.endswith("qids")}, ensure_ascii=False))
    print("正→誤:", r["right_to_wrong_qids"])
    print("誤→正:", r["wrong_to_right_qids"])


if __name__ == "__main__":
    main()
