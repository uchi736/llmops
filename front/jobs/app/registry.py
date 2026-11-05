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
import json
import os
import tempfile

import mlflow
from mlflow import MlflowClient
from mlflow.exceptions import RestException

MLFLOW_URI = os.getenv("MLFLOW_URI", "http://mlflow-server:5000")
# 台帳(登録モデル)と実験の名前。既存の台帳を引き継ぐ時は、引き継ぎ元の名前を環境変数で渡す
MODEL_NAME = os.getenv("REGISTRY_MODEL", "qa")
EXPERIMENT = os.getenv("MLFLOW_EXPERIMENT", "llmops-p0-qa")
REGISTRY_EXP = "llmops-bench-registry"


def get_client():
    mlflow.set_tracking_uri(MLFLOW_URI)
    return MlflowClient()


def ensure_model(c, name):
    try:
        c.create_registered_model(
            name, description="LLMOpsベンチ: (model×prompt×retrieval)バンドル。aliasで昇格管理")
    except RestException:
        pass  # 既存


def get_alias(c, name, alias):
    try:
        return c.get_model_version_by_alias(name, alias)
    except RestException:
        return None


def register(c, name, bundle, prompt_path=None, set_as=None):
    """bundle情報をartifactに焼いてModel Versionを作成。set_as='challenger'等でalias付与。"""
    mlflow.set_experiment(REGISTRY_EXP)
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
    except RestException:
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
    mlflow.set_tracking_uri(MLFLOW_URI)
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


# gen_model名 → ゲートウェイから見た物理backend(sync-litellm だけが使う。パッケージでは使わない)
# 環境変数 REGISTRY_BACKENDS(JSON の対応表)があればそれを使う。下の既定値はコンテナ名の例。例: {"google/gemma-4-26B-A4B-it": "http://vllm-chat:8000/v1"}
BACKENDS = json.loads(os.getenv("REGISTRY_BACKENDS", "") or "null") or {
    "google/gemma-4-31B-it": "http://gemma4-31b:8000/v1",
    "google/gemma-4-26B-A4B-it": "http://gemma4:8000/v1",
}
# 書き換え先のゲートウェイ設定(コンテナ内のパス)。環境変数 GATEWAY_CONFIG_PATH で変えられる(パッケージでは sync-litellm を使わない)
GATEWAY_CONFIG = os.getenv("GATEWAY_CONFIG_PATH", "/gateway/config.yaml")


# MLflow登録モデル → ゲートウェイ論理名(論理名=カタログの提供枠、llm-std等)。
# ゲートウェイはモデル版のみ管理し、ユースケース分類はDify側Langfuseプロジェクトが担当。
# 点検用(check)の champion も現状は llm-std を共用するためルート無し(特化型の導入時に llm-spc-<分野> を追加)。
# deprecated_alias は旧名の併存ルート(削除予定日はconfigコメント参照)。
ROUTES = {
    MODEL_NAME: {"route": "llm-std", "tags": '["prod"]',
                 "deprecated_alias": None},
}


def sync_litellm(c, name=MODEL_NAME, cfg_path=GATEWAY_CONFIG):
    """championのgen_modelをユースケース論理名(ROUTES)として LiteLLM config に書き込む。
    論理名にはLangfuse記名(trace_name/tags)を焼き込む。実行後にゲートウェイ(LiteLLM)のコンテナを再起動して反映する
    (末尾の案内文のコンテナ名は例。実際の手順は backend/ledger/README.md)。"""
    champ = get_alias(c, name, "champion")
    assert champ, "champion 不在"
    gen = champ.tags.get("gen_model")
    base = BACKENDS.get(gen)
    assert base, f"BACKENDS に {gen} のroutingが未定義"
    r = ROUTES.get(name)
    assert r, f"ROUTES に {name} の論理名が未定義"
    # 送り先が今生きていて、そのモデルを配信しているかを書き込む前に確かめる。
    # 配信を止めたモデルの版を champion にして sync すると、本番の枠が止まった送り先を指して止まるため。
    import urllib.request
    try:
        with urllib.request.urlopen(f"{base}/models", timeout=5) as resp:
            served = [m.get("id") for m in json.load(resp).get("data", [])]
    except Exception as e:
        raise SystemExit(f"[sync-litellm] 中止: 送り先 {base} に届かない({type(e).__name__})。"
                         f"champion v{champ.version} の実体 {gen} は起動していない。configは書き換えていない")
    if gen not in served:
        raise SystemExit(f"[sync-litellm] 中止: {base} は {gen} を配信していない(配信中: {served})。configは書き換えていない")

    # trace_nameは custom_callbacks.py が論理名を自動注入。tagsのみconfig焼き込み(routerが公式マージ)。
    def entry(model_name, tags, comment=""):
        return (f"  - model_name: {model_name}{comment}\n"
                f"    litellm_params:\n"
                f"      model: openai/{gen}\n"
                f"      api_base: {base}\n"
                f"      api_key: EMPTY\n"
                f"      tags: {tags}\n")

    block = f"  # champion: {name} v{champ.version} (judge_rate={champ.tags.get('judge_rate')})\n"
    block += entry(r["route"], r["tags"])
    if r["deprecated_alias"]:
        block += entry(r["deprecated_alias"],
                       r["tags"][:-1] + ', "via-deprecated-name"]',
                       "   # deprecated alias(旧名。削除予定日は設定ファイルの注釈を見る)")
    s = open(cfg_path).read()
    b0, b1 = "  # ==== AUTO-SYNC BEGIN (registry.py sync-litellm が管理) ====\n", "  # ==== AUTO-SYNC END ===="
    i, j = s.index(b0) + len(b0), s.index(b1)
    with open(cfg_path, "w") as f:
        f.write(s[:i] + block + s[j:])
    print(f"[sync-litellm] {r['route']} -> v{champ.version} ({gen} @ {base})")
    print("反映: docker restart llmops-litellm")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("seed-p0")
    p = sub.add_parser("sync-litellm"); p.add_argument("--name", default=MODEL_NAME)
    p.add_argument("--config", default=GATEWAY_CONFIG)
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
    elif args.cmd == "sync-litellm":
        sync_litellm(c, args.name, args.config)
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
