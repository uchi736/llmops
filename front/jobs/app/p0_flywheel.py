#!/usr/bin/env python3
"""フライホイールを1周回す(文脈に基づく QA のプロンプト最適化)。

生成 = GEN_BASE / GEN_MODEL、判定(judge)= JUDGE_URL / JUDGE_MODEL、記録 = MLflow(MLFLOW_URI)。
パッケージでは compose がゲートウェイ(LiteLLM)の論理名を渡す。

流れ: 評価セットに焼き込んだ retrieved[](RETRIEVAL を指定した時は検索した文脈)を context に使い、
  (question, context) -> answer を DSPy で最適化する。最適化の前後の judge 正答率を MLflow に記録する。
"""
import argparse
import json
import os
import random
import re
import time
import urllib.request

import dspy
from dspy.evaluate import Evaluate
from dspy.teleprompt import BootstrapFewShot

# ---- エンドポイント: 環境変数で指定する(compose が渡す)。既定値は vLLM を直接呼ぶ時のコンテナ名の例 ----
# vLLM はコンテナ内のポート 8000(ホストに公開したポートではない)。
GEN_BASE    = os.getenv("GEN_BASE",   "http://gemma4:8000/v1")
GEN_MODEL   = os.getenv("GEN_MODEL",  "google/gemma-4-26B-A4B-it")
JUDGE_URL   = os.getenv("JUDGE_URL",  "http://gemma4:8000/v1/chat/completions")
# 注意: JUDGE_MODELをGEN_MODELにフォールバックさせてはいけない。
# 生成のモデルを入れ替える実験(GEN_MODEL=<別のモデル>)で judge の要求が 404 になり、全問 0 点になる。
JUDGE_MODEL = os.getenv("JUDGE_MODEL", "google/gemma-4-26B-A4B-it")
JUDGE_BASE  = JUDGE_URL.rsplit("/chat/completions", 1)[0]   # 例: http://gemma4:8000/v1
# GEPAの書き換え用モデル(reflection LM。指示文の書き換え案を作る)は、評価対象のモデルでなく judge 側の強いモデルを既定にする
REFL_BASE   = os.getenv("REFLECTION_BASE", JUDGE_BASE)
REFL_MODEL  = os.getenv("REFLECTION_MODEL", JUDGE_MODEL)
MLFLOW_URI  = os.getenv("MLFLOW_URI", "http://mlflow-server:5000")
DATA        = os.getenv("DATA",       "/data/qa_rag.jsonl")   # 単一ファイルの評価セット(分割済みセットが無い時だけ使い、内部で分割する)
# 評価セット = tune/dev/golden の 3 分割。既定値はコード側に置く(compose の共通の環境変数に置くと
# 同じ変数名を読む p3_check.py(法令チェック)まで QA のセットを読んで壊れるため)
DATA_TRAIN  = os.getenv("DATA_TRAIN", "/out/evalset/tune.jsonl")
DATA_DEV    = os.getenv("DATA_DEV",   "/out/evalset/dev.jsonl")
DATA_GOLDEN = os.getenv("DATA_GOLDEN", "/out/evalset/golden.jsonl")
OUT_DIR     = os.getenv("OUT_DIR",    "/out")

# ---- judge(正解との意味の一致を yes / no で判定する) ----
JUDGE_PROMPT = """あなたは技術文書QAの採点者です。予測解答が正解と意味的に一致するか判定します。

質問: {q}
正解: {gold}
予測: {pred}

判定基準: 予測が正解の「中心概念・目的」をカバーしていれば一致(yes)。
表現の違い・具体度の差・冗長さは許容する。中心概念が違う、または空欄なら no。
1文で理由を述べ、最後の行に必ず「判定: yes」か「判定: no」だけを書く。"""


def _http_post_json(url, body):
    # ゲートウェイ経由では仮想キーが要る(直接 vLLM でも Authorization は無視されるだけ)
    req = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {os.getenv('GATEWAY_API_KEY', 'EMPTY')}"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)


def gemma_judge(q, gold, pred):
    """正解と意味が一致すれば (True, 理由) を返す。"""
    if not pred or not pred.strip():
        return False, "(空欄)"
    body = {"model": JUDGE_MODEL,
            "messages": [{"role": "user",
                          "content": JUDGE_PROMPT.format(q=q, gold=gold, pred=pred)}],
            "temperature": 0, "max_tokens": 200}
    d = _http_post_json(JUDGE_URL, body)
    text = d["choices"][0]["message"]["content"]
    m = re.search(r"判定[:：]\s*(yes|no)", text, re.I)
    if m:
        return m.group(1).lower() == "yes", text.strip().replace("\n", " ")[:120]
    toks = re.findall(r"\b(yes|no)\b", text, re.I)
    return (toks[-1].lower() == "yes" if toks else False), text.strip().replace("\n", " ")[:120]


# ---- データ ----
# RETRIEVAL 環境変数(p2_rag_optuna.py で選んだ検索設定の JSON)があれば、検索して文脈を作る。
# 無ければデータセットに焼き込まれた retrieved[] を使う。
RETRIEVAL = os.getenv("RETRIEVAL", "")


def load_examples(path, n_ctx=3):
    rows = [json.loads(l) for l in open(path) if l.strip()]
    if RETRIEVAL:
        from p2_rag_optuna import retrieve_ctx
        cfg = json.loads(RETRIEVAL)
        print(f"[data] live retrieval: {cfg}")
        ctxs = retrieve_ctx(cfg, [d["question"] for d in rows])
        contexts = ["\n---\n".join(docs) for docs in ctxs]
    else:
        contexts = ["\n---\n".join(r["snippet"] for r in d.get("retrieved", [])[:n_ctx])
                    for d in rows]
    return [dspy.Example(question=d["question"], context=c, gold=d["gold"])
            .with_inputs("question", "context") for d, c in zip(rows, contexts)]


# ---- RAFT 形式のモデル用アダプタ(ADAPTER=plain) ----
# RAFT 形式で学習したモデルは「推論+##begin_quote##引用##end_quote##+答え」の形で答え、
# dspy既定の [[ ## answer ## ]] マーカーを無視する(ChatAdapter/JSONAdapter双方parse失敗)。
# → 素の日本語で組み立て、RAFT形式から答えを抽出する。parseは例外を投げない。
class PlainJPAdapter(dspy.Adapter):
    def format(self, signature, demos, inputs):
        instr = signature.instructions
        msgs = []
        for d in demos:
            msgs.append({"role": "user", "content": self._fmt(instr, d)})
            msgs.append({"role": "assistant", "content": str(d.get("answer", ""))})
        msgs.append({"role": "user", "content": self._fmt(instr, inputs)})
        return msgs

    def _fmt(self, instr, kv):
        return (f"{instr}\n\n参考資料:\n{kv.get('context', '')}\n\n"
                f"質問: {kv.get('question', '')}")

    def parse(self, signature, completion):
        txt = (completion or "").strip()
        if "##end_quote##" in txt:                      # RAFT形式: 引用後の本文が答え
            tail = txt.split("##end_quote##")[-1].strip()
            if tail:
                txt = tail
        return {"answer": txt}


# ---- DSPy program ----
class ContextQA(dspy.Signature):
    """技術文書(専門ドメイン)について、与えられた文脈に基づき質問に日本語で簡潔に答える。"""
    context: str = dspy.InputField(desc="検索で得た関連文書スニペット")
    question: str = dspy.InputField()
    answer: str = dspy.OutputField(desc="中心概念・目的を押さえた簡潔な日本語の解答")


def safe_judge(q, gold, pred):
    """metricは絶対に例外を投げない(1件の失敗で評価全体を殺さない)。"""
    try:
        return gemma_judge(q, gold, pred)
    except Exception as e:
        return False, f"(judge error: {type(e).__name__})"


def judge_metric(example, pred, trace=None):
    ok, _ = safe_judge(example.question, example.gold, getattr(pred, "answer", ""))
    return ok  # bool -> DSPy が 0/1 集計


def gepa_metric(gold, pred, trace=None, pred_name=None, pred_trace=None):
    """GEPA用: judgeの「1文の理由」をフィードバックの文章として返す(指示文を書き換える手がかりになる)。"""
    ok, reason = safe_judge(gold.question, gold.gold, getattr(pred, "answer", ""))
    fb = f"{reason}\n正解の要点: {gold.gold}"
    return dspy.Prediction(score=1.0 if ok else 0.0, feedback=fb)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--optimizer", choices=["bootstrap", "mipro", "gepa"], default="bootstrap")
    ap.add_argument("--gepa-budget", type=int, default=250, help="GEPAのmetric呼び出し上限")
    ap.add_argument("--eval-only", metavar="PROMPT_JSON", default=None,
                    help="最適化せず、指定プロンプトをdev(+GOLDEN指定時はgolden)で採点して終了")
    ap.add_argument("--demos", type=int, default=4)
    ap.add_argument("--seed", type=int, default=0)
    args = ap.parse_args()

    # 二重実行ガード(GPU/judgeの取り合いと二重challenger登録を防ぐ)。3h超の残骸は無視。
    lock = os.path.join(OUT_DIR, "flywheel.lock")
    if os.path.exists(lock) and time.time() - os.path.getmtime(lock) < 3 * 3600:
        print("[lock] 別のflywheelが実行中(flywheel.lock)。二重実行を回避して終了。")
        return
    with open(lock, "w") as f:
        f.write(str(os.getpid()))
    import atexit
    atexit.register(lambda: os.path.exists(lock) and os.remove(lock))

    max_toks = int(os.getenv("MAX_TOKENS", "600"))   # RAFT系は長考形式なので1000推奨
    lm = dspy.LM(f"openai/{GEN_MODEL}", api_base=GEN_BASE, api_key=os.getenv("GATEWAY_API_KEY", "EMPTY"),
                 temperature=0.0, max_tokens=max_toks)
    if os.getenv("ADAPTER") == "plain":              # RAFT系モデル用(上記参照)
        dspy.configure(lm=lm, adapter=PlainJPAdapter())
        print("[adapter] PlainJPAdapter(RAFT形式)")
    else:
        dspy.configure(lm=lm)

    # Langfuse鍵があれば、dspy配下のlitellm呼び出しを全部トレース送信
    if os.getenv("LANGFUSE_PUBLIC_KEY"):
        import litellm
        litellm.success_callback = ["langfuse"]
        print("[trace] Langfuse callback 有効")

    # 分割済み評価セット(evalset/)があればそれを使う。無ければ単一ファイル(DATA)+内部分割
    if os.path.exists(DATA_TRAIN) and os.path.exists(DATA_DEV):
        train = load_examples(DATA_TRAIN)
        dev = load_examples(DATA_DEV)
        dataset_tag = f"{os.path.basename(os.path.dirname(DATA_DEV))} {os.path.splitext(os.path.basename(DATA_DEV))[0]}{len(dev)}"
        print(f"[data] train={len(train)} dev={len(dev)} (分割済みevalset使用: {dataset_tag})")
    else:
        data = load_examples(DATA)
        random.Random(args.seed).shuffle(data)
        n_dev = max(8, len(data) // 3)
        dev, train = data[:n_dev], data[n_dev:]
        dataset_tag = os.path.splitext(os.path.basename(DATA))[0]
        print(f"[data] total={len(data)} train={len(train)} dev={len(dev)}")

    program = dspy.Predict(ContextQA)
    # failure_score: 個別例の失敗を0点として吸収。display_progress=False は
    # dspy 3.2.1 の進捗バーがNone結果でTypeErrorになる不具合の回避。
    evaluate = Evaluate(devset=dev, metric=judge_metric, num_threads=1,
                        display_progress=False, display_table=0, failure_score=0.0)

    # ---- MLflow ----
    import mlflow
    mlflow.set_tracking_uri(MLFLOW_URI)
    mlflow.set_experiment(os.getenv("MLFLOW_EXPERIMENT", "llmops-p0-qa"))
    try:
        mlflow.dspy.autolog()
    except Exception as e:
        print(f"[mlflow] autolog 不可(続行): {e}")

    with mlflow.start_run(run_name=f"p0-{args.optimizer}"):
        mlflow.log_params({"gen_model": GEN_MODEL, "judge_model": JUDGE_MODEL,
                           "optimizer": args.optimizer, "demos": args.demos,
                           "n_train": len(train), "n_dev": len(dev), "seed": args.seed})

        # --eval-only: 指定プロンプトを採点するだけ(最適化・登録なし)。golden回帰チェックもここ
        if args.eval_only:
            prog = dspy.Predict(ContextQA)
            if args.eval_only != "baseline":
                prog.load(args.eval_only)
            s = evaluate(prog)
            dv = float(s.score if hasattr(s, "score") else s)
            mlflow.log_metric("eval_only_dev", dv)
            print(f"[eval-only] dev judge_rate = {dv}")
            gpath = DATA_GOLDEN
            if os.path.exists(gpath):
                golden = load_examples(gpath)
                ev_g = Evaluate(devset=golden, metric=judge_metric, num_threads=1,
                                display_progress=False, display_table=0, failure_score=0.0)
                gs = ev_g(prog)
                gv = float(gs.score if hasattr(gs, "score") else gs)
                mlflow.log_metric("eval_only_golden", gv)
                print(f"[eval-only] golden judge_rate = {gv}(回帰基準線)")
            return

        print("\n=== baseline(未最適化)===")
        base_score = evaluate(program)
        base = float(base_score.score if hasattr(base_score, "score") else base_score)
        mlflow.log_metric("judge_rate_baseline", base)
        print(f"[baseline] judge_rate = {base}")

        # 現championの把握(judge入替時の再採点と、ゲート整合のため)
        champ_rescore, champ_mv, reg_client = None, None, None
        try:
            import registry as reg
            reg_client = reg.get_client()
            champ_mv = reg.get_alias(reg_client, reg.MODEL_NAME, "champion")
        except Exception as e:
            print(f"[registry] champion取得不可(続行): {e}")
        # judge入替対策: championと同一gen_model かつ 同一検索configの時だけ、
        # championプロンプトを「今のjudge」で再採点する(別judge同士のスコア比較を防ぐ)。
        # モデルswap/検索config違いの実験では各バンドル自身のスコアで比較するので再採点しない。
        retr_str = RETRIEVAL if RETRIEVAL else "baked-top3"
        if (champ_mv and champ_mv.tags.get("gen_model") == GEN_MODEL
                and champ_mv.tags.get("retrieval", "baked-top3") == retr_str):
            pf = os.path.basename(champ_mv.tags.get("prompt", "compiled_program.json"))
            champ_path = os.path.join(OUT_DIR, pf)
            if os.path.exists(champ_path):
                print(f"\n=== champion 再採点(現judge基準, {pf})===")
                champ_prog = dspy.Predict(ContextQA)
                champ_prog.load(champ_path)
                cs = evaluate(champ_prog)
                champ_rescore = float(cs.score if hasattr(cs, "score") else cs)
                mlflow.log_metric("judge_rate_champion_rescored", champ_rescore)
                print(f"[champion rescore] judge_rate = {champ_rescore}")

        print(f"\n=== 最適化({args.optimizer})===")
        if args.optimizer == "mipro":
            from dspy.teleprompt import MIPROv2
            tp = MIPROv2(metric=judge_metric, auto="light")
            compiled = tp.compile(program, trainset=train,
                                  requires_permission_to_run=False)
        elif args.optimizer == "gepa":
            # 書き換え用モデル(reflection LM): 既定は judge と同じモデル。書き換え案に幅を持たせるため temperature を高くする
            reflection_lm = dspy.LM(f"openai/{REFL_MODEL}", api_base=REFL_BASE,
                                    api_key=os.getenv("GATEWAY_API_KEY", "EMPTY"), temperature=1.0, max_tokens=5000)
            # trainをGEPA内部のtrain/valに分割(devは最終評価専用に温存=リーク防止)
            n_val = max(6, len(train) // 3)
            tp = dspy.GEPA(metric=gepa_metric, reflection_lm=reflection_lm,
                           max_metric_calls=args.gepa_budget, num_threads=4)
            compiled = tp.compile(program, trainset=train[n_val:], valset=train[:n_val])
        else:
            tp = BootstrapFewShot(metric=judge_metric,
                                  max_bootstrapped_demos=args.demos,
                                  max_labeled_demos=args.demos)
            compiled = tp.compile(program, trainset=train)

        print("\n=== optimized 評価 ===")
        opt_score = evaluate(compiled)
        opt = float(opt_score.score if hasattr(opt_score, "score") else opt_score)
        mlflow.log_metric("judge_rate_optimized", opt)
        mlflow.log_metric("judge_rate_delta", opt - base)
        print(f"[optimized] judge_rate = {opt}")

        # 最適化済みプログラム(プロンプト+demo)を artifact 保存(optimizer別ファイル)
        out_json = os.path.join(OUT_DIR, f"compiled_{args.optimizer}.json")
        compiled.save(out_json)
        mlflow.log_artifact(out_json)

        print("\n" + "=" * 48)
        print(f"フライホイール1周: baseline {base:.1f} -> optimized {opt:.1f}  (Δ {opt - base:+.1f})")
        print("=" * 48)

        # AUTO_REGISTER=1: challenger登録→昇格ゲートまで自動(Conductorから叩く単位)
        if os.getenv("AUTO_REGISTER") == "1":
            import registry as reg
            c = reg_client or reg.get_client()
            if champ_mv and champ_rescore is not None:
                # championスコアを現judge基準に更新してからゲート比較(judge違い比較の防止)
                c.set_model_version_tag(reg.MODEL_NAME, champ_mv.version, "judge_rate", f"{champ_rescore:.2f}")
                c.set_model_version_tag(reg.MODEL_NAME, champ_mv.version, "judge_model", JUDGE_MODEL)
                print(f"[registry] champion v{champ_mv.version} を現judgeで再採点更新: {champ_rescore:.2f}")
            bundle = dict(task="qa-context", gen_model=GEN_MODEL, judge_model=JUDGE_MODEL,
                          judge_rate=round(opt, 2), dataset=dataset_tag,   # 実際に測ったセット名
                          prompt=f"compiled_{args.optimizer}.json",
                          retrieval=retr_str,   # champion=(モデル×プロンプト×検索config)の3点目
                          note=f"{args.optimizer} 自動登録(flywheel)")
            reg.register(c, reg.MODEL_NAME, bundle, prompt_path=out_json, set_as="challenger")
            # 昇格ゲートの差の下限。既定は backend/ledger の手順(promote --min-delta 5)と同じ 5 にする
            # (0 だと champion と同点の版でも昇格し、手順のゲートを通らずに champion が替わるため)
            reg.promote(c, reg.MODEL_NAME, float(os.getenv("PROMOTE_MIN_DELTA", "5")))


if __name__ == "__main__":
    main()
