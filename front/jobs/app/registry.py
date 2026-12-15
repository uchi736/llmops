#!/usr/bin/env python3
"""MLflow Model Registry によるバンドル管理(champion/challenger ステージング)。

バンドル = (モデル × プロンプト × 検索config) を1つの Model Version として登録し、
alias(@champion / @challenger)で昇格を管理する。

使い方(ジョブのコンテナ内。compose のサービス registry):
  python registry.py status  [--name qa]
  python registry.py register --name qa --gen-model X --prompt out/compiled_program.json \
                              --score 33.3 --dataset qa_rag --note "GEPA v1" [--as challenger]
  python registry.py promote  --name qa [--min-delta 0]   # ゲート判定して昇格/却下
  python registry.py seed-p0                                     # P0結果からv1/v2を登録しゲートを1回回す
"""
import argparse
import tracking
import json
import os
import tempfile

import mlflow
from mlflow import MlflowClient
from mlflow.exceptions import MlflowException

# 台帳(登録モデル)と実験の名前。既存の台帳を引き継ぐ時は、引き継ぎ元の名前を環境変数で渡す
MODEL_NAME = os.getenv("REGISTRY_MODEL", "qa")
EXPERIMENT = os.getenv("MLFLOW_EXPERIMENT", "llmops-p0-qa")
REGISTRY_EXP = "llmops-bench-registry"


def get_client():
    tracking.configure(mlflow)
    return MlflowClient()


def ensure_model(c, name):
    try:
        c.create_registered_model(
            name, description="LLMOpsベンチ: (model×prompt×retrieval)バンドル。aliasで昇格管理")
    except MlflowException as exc:
        if exc.error_code != "RESOURCE_ALREADY_EXISTS":
            raise


def get_alias(c, name, alias):
    try:
        version = (c.get_registered_model(name).aliases or {}).get(alias)
        return c.get_model_version(name, version) if version else None
    except MlflowException as exc:
        if exc.error_code != "RESOURCE_DOES_NOT_EXIST":
            raise
        return None


def register(c, name, bundle, prompt_path=None, set_as=None):
    """bundle情報をartifactに焼いてModel Versionを作成。set_as='challenger'等でalias付与。"""
    tracking.configure(mlflow, REGISTRY_EXP)
    # flywheel等のrun内から呼ばれても壊れないようnested許容
    with mlflow.start_run(run_name=f"register-{name}", nested=mlflow.active_run() is not None) as r:
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "bundle.json")
            with open(p, "w") as f:
                json.dump(bundle, f, ensure_ascii=False, indent=2)
            mlflow.log_artifact(p, artifact_path="bundle")
        if prompt_path and os.path.exists(prompt_path):
            mlflow.log_artifact(prompt_path, artifact_path="bundle")
        if bundle.get("judge_rate") is not None:
            mlflow.log_metric("judge_rate", float(bundle["judge_rate"]))
        run_id = r.info.run_id

    ensure_model(c, name)
    mv = c.create_model_version(
        name=name, source=f"runs:/{run_id}/bundle", run_id=run_id,
        tags={k: str(v) for k, v in bundle.items() if v is not None},
        description=bundle.get("note", ""))
    if set_as:
        c.set_registered_model_alias(name, set_as, mv.version)
    print(f"[register] {name} v{mv.version} 登録"
          + (f" (alias @{set_as})" if set_as else "")
          + f"  judge_rate={bundle.get('judge_rate')}")
    return mv


def promote(c, name, min_delta=0.0):
    """昇格ゲート: challenger と champion のスコア比較。勝てば champion 差替。"""
    champ = get_alias(c, name, "champion")
    chall = get_alias(c, name, "challenger")
    if not chall:
        print("[gate] challenger 不在。先に register --as challenger を。")
        return 1
    ch = float(chall.tags.get("judge_rate", "nan"))
    if champ:
        cu = float(champ.tags.get("judge_rate", "nan"))
        ok = ch >= cu + min_delta
        print(f"[gate] challenger v{chall.version}({ch}) vs champion v{champ.version}({cu})"
              f"  min_delta={min_delta} → {'PROMOTE' if ok else 'REJECT'}")
    else:
        ok = True
        print(f"[gate] champion 不在 → challenger v{chall.version}({ch}) を無条件昇格")
    if ok:
        c.set_registered_model_alias(name, "champion", chall.version)
        c.delete_registered_model_alias(name, "challenger")
        print(f"[gate] ✅ champion = v{chall.version}")
        return 0
    print("[gate] ❌ challenger は据え置き(alias維持)。改善して再挑戦を。")
    return 2


def status(c, name):
    try:
        rm = c.get_registered_model(name)
    except MlflowException as exc:
        print(f"(registered model '{name}' なし)")
        return
    aliases = {v: k for k, v in (rm.aliases or {}).items()}  # version -> alias
    print(f"== {name} ==")
    for mv in sorted(c.search_model_versions(f"name='{name}'"), key=lambda m: int(m.version)):
        a = aliases.get(mv.version, "")
        mark = f" @{a}" if a else ""
        print(f"  v{mv.version}{mark}  judge_rate={mv.tags.get('judge_rate','-')}"
              f"  gen={mv.tags.get('gen_model','-')}"
              f"  prompt={mv.tags.get('prompt','-')}  # {mv.description or ''}")


def seed_p0(c):
    """P0(MLFLOW_EXPERIMENT の実験)の結果から v1(baseline)/v2(optimized) を登録し、ゲートを1回通す。"""
    tracking.configure(mlflow)
    exp = mlflow.get_experiment_by_name(EXPERIMENT)
    assert exp, "P0 experiment が見つからない"
    runs = mlflow.search_runs([exp.experiment_id], order_by=["start_time DESC"])
    run = runs.iloc[0]
    run_id = run["run_id"]
    base = run["metrics.judge_rate_baseline"]
    opt = run["metrics.judge_rate_optimized"]
    gen = run["params.gen_model"]
    name = MODEL_NAME
    common = dict(task="qa-context", gen_model=gen,
                  judge_model=run["params.judge_model"],
                  dataset="qa_rag", source_run=run_id)

    register(c, name, dict(common, judge_rate=base, prompt="baseline-signature",
                           note="P0 baseline(未最適化Predict)"), set_as="champion")
    register(c, name, dict(common, judge_rate=opt,
                           prompt=f"runs:/{run_id}/compiled_program.json",
                           note="P0 BootstrapFewShot最適化"), set_as="challenger")
    promote(c, name)
    status(c, name)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("seed-p0")
    p = sub.add_parser("status"); p.add_argument("--name", default=MODEL_NAME)
    p = sub.add_parser("promote"); p.add_argument("--name", default=MODEL_NAME)
    p.add_argument("--min-delta", type=float, default=0.0)
    p = sub.add_parser("register")
    p.add_argument("--name", default=MODEL_NAME)
    p.add_argument("--gen-model", required=True)
    p.add_argument("--judge-model", default=None)
    p.add_argument("--prompt", default=None, help="プロンプトartifactのパス(compiled_program.json等)")
    p.add_argument("--score", type=float, required=True, help="judge_rate")
    p.add_argument("--dataset", default="qa_rag")
    p.add_argument("--retrieval", default=None, help="検索config JSON文字列(P2で使用)")
    p.add_argument("--note", default="")
    p.add_argument("--as", dest="set_as", default="challenger", choices=["challenger", "none"])
    args = ap.parse_args()

    c = get_client()
    if args.cmd == "seed-p0":
        seed_p0(c)
    elif args.cmd == "status":
        status(c, args.name)
    elif args.cmd == "promote":
        raise SystemExit(promote(c, args.name, args.min_delta))
    elif args.cmd == "register":
        bundle = dict(task=args.name, gen_model=args.gen_model, judge_model=args.judge_model,
                      judge_rate=args.score, dataset=args.dataset,
                      prompt=args.prompt or "baseline-signature",
                      retrieval=args.retrieval, note=args.note)
        register(c, args.name, bundle, prompt_path=args.prompt,
                 set_as=None if args.set_as == "none" else args.set_as)


if __name__ == "__main__":
    main()
