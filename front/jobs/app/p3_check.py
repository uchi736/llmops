#!/usr/bin/env python3
"""法令適合チェック(compliance-check)のフライホイール。

タスク: 条文(article) + 対象文書(document) → 判定(適合/不適合) + 指摘(finding)
データ: make_checkset.py が生成した /out/checkset/{tune,dev,golden}.jsonl
採点: 判定が外れ=0点。不適合を正しく検出したら、指摘内容のjudge一致で 0.5〜1.0。

QAタスク(p0_flywheel)との狙いの違い:
  QAは検索の質が良いとプロンプト最適化の寄与が小さい。
  チェック系は判定基準の細かな線引きを指示文に書くことが本体なので、プロンプト最適化
  (bootstrap / MIPRO / GEPA)の差が出やすい。その差を測る。

使い方(ジョブのコンテナ内。compose からは docker compose run --rm --entrypoint python optimize /app/p3_check.py ...):
  python /app/p3_check.py --eval-only baseline            # 素プロンプトの採点
  python /app/p3_check.py --optimizer gepa                # 最適化(AUTO_REGISTER=1で登録+ゲート)
"""
import argparse
import json
import os
import time

import dspy
from dspy.evaluate import Evaluate

from p0_flywheel import safe_judge, PlainJPAdapter  # judge・adapter基盤を再利用

GEN_BASE = os.getenv("GEN_BASE", "http://gemma4:8000/v1")
GEN_MODEL = os.getenv("GEN_MODEL", "google/gemma-4-26B-A4B-it")
JUDGE_URL = os.getenv("JUDGE_URL", "http://gemma4:8000/v1/chat/completions")
JUDGE_MODEL = os.getenv("JUDGE_MODEL", "google/gemma-4-26B-A4B-it")
MLFLOW_URI = os.getenv("MLFLOW_URI", "http://mlflow-server:5000")
DATA_TRAIN = os.getenv("DATA_TRAIN", "/out/checkset/tune.jsonl")
DATA_DEV = os.getenv("DATA_DEV", "/out/checkset/dev.jsonl")
DATA_GOLDEN = os.getenv("DATA_GOLDEN", "/out/checkset/golden.jsonl")
OUT_DIR = os.getenv("OUT_DIR", "/out")
TASK = os.getenv("REGISTRY_CHECK_MODEL", "check")


class ComplianceCheck(dspy.Signature):
    """技術法令・規格の条文に照らして、対象文書(設計記述・作業手順)の適合性を判定する。"""
    article: str = dspy.InputField(desc="根拠となる条文の抜粋")
    document: str = dspy.InputField(desc="チェック対象の記述")
    verdict: str = dspy.OutputField(desc="「適合」または「不適合」のどちらか一語")
    finding: str = dspy.OutputField(desc="不適合の場合: どの規定にどう違反しているか(1〜2文)。適合の場合: 「なし」")


def load_examples(path):
    out = []
    for line in open(path):
        if not line.strip():
            continue
        d = json.loads(line)
        out.append(dspy.Example(article=d["article"], document=d["document"],
                                label=d["label"], violation=d.get("violation", ""))
                   .with_inputs("article", "document"))
    return out


def parse_verdict(text):
    t = text or ""
    if "不適合" in t:
        return "不適合"
    if "適合" in t:
        return "適合"
    return ""


def finding_matches(example, pred_finding):
    """不適合の指摘内容が正解の違反説明と一致するかをjudgeで判定。"""
    q = "この記述は条文のどの規定にどう違反しているか"
    return safe_judge(q, example.violation, pred_finding or "")


def check_metric(example, pred, trace=None):
    v = parse_verdict(getattr(pred, "verdict", ""))
    if v != example.label:
        return 0.0
    if example.label == "適合":
        return 1.0
    ok, _ = finding_matches(example, getattr(pred, "finding", ""))
    return 1.0 if ok else 0.5   # 検出は正解・指摘がズレ=部分点


def gepa_metric(gold, pred, trace=None, pred_name=None, pred_trace=None):
    """GEPA用: 何をどう間違えたかを自然言語で返す。"""
    v = parse_verdict(getattr(pred, "verdict", ""))
    if v != gold.label:
        fb = f"判定を誤った。正解は「{gold.label}」。"
        if gold.label == "不適合":
            fb += f" 見逃した違反: {gold.violation}"
        else:
            fb += " この記述は条文の規定を満たしており、過剰な指摘は誤検出になる。"
        return dspy.Prediction(score=0.0, feedback=fb)
    if gold.label == "適合":
        return dspy.Prediction(score=1.0, feedback="正しく適合と判定できた。")
    ok, reason = finding_matches(gold, getattr(pred, "finding", ""))
    fb = f"検出は正解。指摘内容の照合: {reason}\n正解の違反説明: {gold.violation}"
    return dspy.Prediction(score=1.0 if ok else 0.5, feedback=fb)


def detailed_report(program, examples, tag):
    """検出率/誤検出率/指摘一致率を分けて算出する。"""
    tp = fp = fn = tn = find_ok = 0
    for ex in examples:
        try:
            pred = program(article=ex.article, document=ex.document)
        except Exception:
            pred = dspy.Prediction(verdict="", finding="")
        v = parse_verdict(getattr(pred, "verdict", ""))
        if ex.label == "不適合":
            if v == "不適合":
                tp += 1
                ok, _ = finding_matches(ex, getattr(pred, "finding", ""))
                find_ok += int(ok)
            else:
                fn += 1
        else:
            if v == "不適合":
                fp += 1
            else:
                tn += 1
    n_bad, n_good = tp + fn, fp + tn
    m = {f"{tag}_recall_detect": tp / n_bad if n_bad else 0.0,      # 違反の検出率
         f"{tag}_false_positive": fp / n_good if n_good else 0.0,   # 適合への誤検出率
         f"{tag}_finding_match": find_ok / tp if tp else 0.0,       # 指摘内容の正しさ
         f"{tag}_accuracy": (tp + tn) / (n_bad + n_good)}
    print(f"[{tag}] 検出率={m[f'{tag}_recall_detect']:.2f} 誤検出={m[f'{tag}_false_positive']:.2f} "
          f"指摘一致={m[f'{tag}_finding_match']:.2f} 正解率={m[f'{tag}_accuracy']:.2f} "
          f"(不適合{n_bad}/適合{n_good})")
    return m


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--optimizer", choices=["bootstrap", "mipro", "gepa"], default="gepa")
    ap.add_argument("--gepa-budget", type=int, default=250)
    ap.add_argument("--eval-only", metavar="PROMPT_JSON|baseline", default=None)
    args = ap.parse_args()

    lock = os.path.join(OUT_DIR, "flywheel.lock")
    if os.path.exists(lock) and time.time() - os.path.getmtime(lock) < 3 * 3600:
        print("[lock] 別のflywheelが実行中。終了")
        return
    with open(lock, "w") as f:
        f.write(str(os.getpid()))
    import atexit
    atexit.register(lambda: os.path.exists(lock) and os.remove(lock))

    max_toks = int(os.getenv("MAX_TOKENS", "500"))
    lm = dspy.LM(f"openai/{GEN_MODEL}", api_base=GEN_BASE, api_key=os.getenv("GATEWAY_API_KEY", "EMPTY"),
                 temperature=0.0, max_tokens=max_toks)
    if os.getenv("ADAPTER") == "plain":
        dspy.configure(lm=lm, adapter=PlainJPAdapter())
    else:
        dspy.configure(lm=lm)
    if os.getenv("LANGFUSE_PUBLIC_KEY"):
        import litellm
        litellm.success_callback = ["langfuse"]

    train, dev = load_examples(DATA_TRAIN), load_examples(DATA_DEV)
    print(f"[data] train={len(train)} dev={len(dev)}")
    program = dspy.Predict(ComplianceCheck)
    evaluate = Evaluate(devset=dev, metric=check_metric, num_threads=1,
                        display_progress=False, display_table=0, failure_score=0.0)

    import mlflow
    mlflow.set_tracking_uri(MLFLOW_URI)
    mlflow.set_experiment("llmops-bench-p3-check")
    try:
        mlflow.dspy.autolog()
    except Exception as e:
        print(f"[mlflow] autolog不可(続行): {e}")

    with mlflow.start_run(run_name=f"p3-{args.eval_only and 'eval' or args.optimizer}"):
        mlflow.log_params({"task": TASK, "gen_model": GEN_MODEL, "judge_model": JUDGE_MODEL,
                           "optimizer": args.eval_only or args.optimizer,
                           "n_train": len(train), "n_dev": len(dev)})

        if args.eval_only:
            prog = dspy.Predict(ComplianceCheck)
            if args.eval_only != "baseline":
                prog.load(args.eval_only)
            m = detailed_report(prog, dev, "dev")
            if os.path.exists(DATA_GOLDEN):
                m.update(detailed_report(prog, load_examples(DATA_GOLDEN), "golden"))
            mlflow.log_metrics(m)
            return

        base = float(getattr(evaluate(program), "score", 0.0))
        mlflow.log_metric("score_baseline", base)
        print(f"[baseline] score = {base}")

        print(f"=== 最適化({args.optimizer}) ===")
        if args.optimizer == "gepa":
            judge_base = JUDGE_URL.rsplit("/chat/completions", 1)[0]
            reflection_lm = dspy.LM(f"openai/{JUDGE_MODEL}", api_base=judge_base,
                                    api_key=os.getenv("GATEWAY_API_KEY", "EMPTY"), temperature=1.0, max_tokens=5000)
            n_val = max(8, len(train) // 3)
            tp = dspy.GEPA(metric=gepa_metric, reflection_lm=reflection_lm,
                           max_metric_calls=args.gepa_budget, num_threads=4)
            compiled = tp.compile(program, trainset=train[n_val:], valset=train[:n_val])
        elif args.optimizer == "mipro":
            from dspy.teleprompt import MIPROv2
            tp = MIPROv2(metric=check_metric, auto="light")
            compiled = tp.compile(program, trainset=train, requires_permission_to_run=False)
        else:
            from dspy.teleprompt import BootstrapFewShot
            tp = BootstrapFewShot(metric=check_metric, max_bootstrapped_demos=4,
                                  max_labeled_demos=4)
            compiled = tp.compile(program, trainset=train)

        opt = float(getattr(evaluate(compiled), "score", 0.0))
        mlflow.log_metric("score_optimized", opt)
        out_json = os.path.join(OUT_DIR, f"check_compiled_{args.optimizer}.json")
        compiled.save(out_json)
        mlflow.log_artifact(out_json)
        m = detailed_report(compiled, dev, "dev")
        mlflow.log_metrics(m)
        print(f"\n{TASK}: baseline {base:.1f} -> {args.optimizer} {opt:.1f} (Δ{opt - base:+.1f})")

        if os.getenv("AUTO_REGISTER") == "1":
            import registry as reg
            c = reg.get_client()
            bundle = dict(task=TASK, gen_model=GEN_MODEL, judge_model=JUDGE_MODEL,
                          judge_rate=round(opt, 2), dataset="checkset-v1 dev",
                          prompt=f"check_compiled_{args.optimizer}.json",
                          retrieval="n/a(条文は入力で付与)",
                          note=f"{args.optimizer} 自動登録(p3 check)")
            reg.register(c, TASK, bundle, prompt_path=out_json, set_as="challenger")
            reg.promote(c, TASK)


if __name__ == "__main__":
    main()
