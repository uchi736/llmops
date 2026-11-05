# front/jobs — 最適化・評価ジョブ

## 分担(最初に読む)

- **最適化と評価は各フロントで回す。** 記録と評価セットを持つ Langfuse がフロントごとにあり、評価セットは利用部門ごとのデータだからである。
  このディレクトリは利用部門ごとのフロントに 1 式置く(front/langfuse・front/dify と同じフロント網 `FRONT_NET` に参加する)。
- **判定モデルと GPU は共通の層(backend)が提供する。** このジョブは GPU を使わない。生成・判定はゲートウェイ(LiteLLM)の
  論理名(生成 `llm-std`、判定 `sys-judge`)で呼び、埋め込み・リランカーは backend の vLLM を直接呼ぶ。台帳は backend の MLflow。
- **評価セットはパッケージに入れない。** `EVALSET_DIR` / `DATA_DIR` / `OUT_DIR` でホストのディレクトリを渡す(このディレクトリの
  `evalsets/` `data/` `out/` が既定。git には入らない)。

| サービス | いつ動くか | 何をするか | スクリプト |
|---|---|---|---|
| trigger | 常駐 | Langfuse の画面の「リモート実験」の受け口(フロント網の別名 `jobs-trigger`、80 番。ホストに公開しない)と、Dify の RAG トレースの grounding 採点(5 分ごと) | conductor.py → remote_trigger.py / langfuse_scorer.py |
| optimize | 随時(profile `jobs`) | プロンプト最適化(DSPy の bootstrap / MIPRO / GEPA)。前後の正答率を MLflow に記録し、`AUTO_REGISTER=1` で台帳に登録して昇格ゲートまで通す。ゲートの差の下限は `PROMOTE_MIN_DELTA`(既定 5。backend/ledger/README.md の「昇格とゲートウェイへの反映」の `--min-delta 5` と同じ値)で、勝てばその場で champion が替わる | p0_flywheel.py(registry.py を使う) |
| optuna | 随時(profile `jobs`) | 検索設定(チャンク戦略・検索方式・リランク有無・件数)の多目的最適化。生成は回さない | p2_rag_optuna.py |
| dify-eval | 随時(profile `jobs`) | Langfuse のデータセットを Dify アプリに流し、実験として記録する(採点は Langfuse の実験向けの評価器) | dify_experiment.py |
| registry | 随時(profile `jobs`) | MLflow の台帳の確認(champion / challenger)と昇格の判定 | registry.py |

app/ の他のスクリプト(同じイメージに入っている。`--entrypoint python` で使う): p3_check.py(法令適合チェックの最適化)、
make_evalset.py / make_checkset.py(評価セットの生成)、fetch_experiment_run.py(実験の結果を jsonl に書き出す)、
regression_check.py(2 回の実行を問い単位で比べ、回帰を判定する)。

## いつ使うか

| 場面 | 使うもの |
|---|---|
| フロントを立てた後、ずっと | trigger(Langfuse の画面からの評価起動と grounding 採点) |
| Dify アプリのプロンプトや知識を変えた後、回帰が無いかを見る | dify-eval(または Langfuse の画面のリモート実験)→ fetch_experiment_run.py → regression_check.py |
| 評価セットで正答率を上げたい(プロンプトの最適化) | optimize |
| 検索の設定(チャンク長・方式・件数)を決め直す | optuna → 勝った設定を `RETRIEVAL` に入れて optimize |
| 昇格の状態を見る・手で裁く | registry |

## どうやって

### 1. 準備(初回だけ)

```bash
# パッケージのルートで共有網を作る(冪等)
scripts/net.sh
cd front/jobs
install -m 600 .env.example .env
vi .env    # GATEWAY_API_KEY(共通の層の管理者から)、DIFY_API_KEY(Dify の画面から)、FRONT_NET を入れる
mkdir -p evalsets data out
# イメージを作る(導入時のみ外部通信: ベースイメージと Python パッケージの取得)
docker compose --env-file .env -f compose.yaml build trigger
docker run --rm --memory=1g --network none --entrypoint python llmops-jobs:1 -c "import dspy, gepa, mlflow, optuna, langfuse"
```

- Langfuse の鍵(`LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY`)は front/langfuse の初期化の鍵と同じ値。空欄のまま、起動時に
  `--env-file ../langfuse/.env --env-file .env` の順で 2 つ渡すと、Langfuse 側の `LANGFUSE_INIT_PROJECT_*_KEY` が自動で使われる(下の例はこの形)。
- `GATEWAY_API_KEY` は評価用の仮想キーを推奨(LiteLLM のキーにタグ `caller:bench` 等を付け、本番の評価器・集計から外す)。
- Dify のアプリを複数使うなら `cp dify-apps.env.example dify-apps.env` に `DIFY_API_KEY_<名前>=` で足す。

データの置き場所(コンテナ内のパス):

| ホスト(.env) | コンテナ | 中身 |
|---|---|---|
| `EVALSET_DIR`(既定 ./evalsets) | /out/evalset | `tune.jsonl`(最適化に使う)/ `dev.jsonl`(昇格の判定に使う)/ `golden.jsonl`(固定の回帰用)。1 行 = `{"question", "gold", "retrieved": [{"snippet"}]}`(retrieved は `RETRIEVAL` が空の時の文脈)。optuna 用の `q300_spans.jsonl`(`{"question", "source", "gold_span"}`) |
| `DATA_DIR`(既定 ./data、読み取り専用) | /data | `corpus.jsonl`(1 行 = `{"text"}`。検索の対象)、`ruri-tokenizer/tokenizer.json`(埋め込みモデル ruri-v3-310m のトークナイザ) |
| `OUT_DIR`(既定 ./out) | /out | 最適化したプロンプト(compiled_*.json)、Optuna の DB(optuna.db)と結果、埋め込みのキャッシュ、受け口の記録(remote_runs/)、採点の状態。法令チェック(p3_check.py)の評価セットは /out/checkset/ |

トークナイザは backend のモデルキャッシュ(`models--cl-nagoya--ruri-v3-310m/snapshots/<版>/tokenizer.json`)から写す。無ければ
文字数 / 2.0 で長さを近似する(Dify と同じトークン数でチャンクを切れなくなる)。

### 2. 起動(常駐の trigger)

```bash
cd front/jobs
# 同じ機体に backend がある時
docker compose --env-file ../langfuse/.env --env-file .env -f compose.yaml -f compose.backend-net.yaml up -d trigger
# 別の機体の backend につなぐ時(.env の GATEWAY_URL / MLFLOW_URI / EMBED_RURI / RERANK_EP を http://<backend の機体>:<公開ポート> にする)
docker compose --env-file ../langfuse/.env --env-file .env -f compose.yaml up -d trigger
```

別の機体の backend につなぐ時は、backend 側で LiteLLM(4000)・MLflow(5000)、検索の最適化を使うなら vLLM の埋め込み(8003)・
リランカー(8006)を、その機体のアドレスで公開してもらう(backend の `BIND_ADDR`)。

### 3. 確認

```bash
docker compose --env-file ../langfuse/.env --env-file .env -f compose.yaml ps trigger      # healthy
docker compose --env-file ../langfuse/.env --env-file .env -f compose.yaml logs --tail 20 trigger
#   「起動 ... STATUS=off」「[remote] 待ち受け開始 :80」が出る。鍵が無いと「[scorer] Langfuse鍵なし。スキップ」
# 受け口の死活(フロント網の中から)
docker compose --env-file ../langfuse/.env --env-file .env -f compose.yaml exec trigger \
  python -c "import urllib.request; print(urllib.request.urlopen('http://jobs-trigger/health').read().decode())"
# 台帳に届くか
docker compose --env-file ../langfuse/.env --env-file .env -f compose.yaml -f compose.backend-net.yaml run --rm registry status
```

### 4. ジョブを流す(随時)

以下、`C="docker compose --env-file ../langfuse/.env --env-file .env -f compose.yaml -f compose.backend-net.yaml"` とする
(別の機体の backend なら `-f compose.backend-net.yaml` を外す)。

```bash
# プロンプト最適化(GEPA)。登録と昇格ゲートまで(差の下限は PROMOTE_MIN_DELTA、既定 5)
$C run --rm -e AUTO_REGISTER=1 optimize --optimizer gepa --gepa-budget 250
# 今の champion のプロンプトを採点するだけ(dev と golden)
$C run --rm optimize --eval-only /out/compiled_gepa.json
# 検索設定の最適化(結果は out/p2_pareto_<study>.json と MLflow)
$C run --rm optuna --trials 60 --study rag-stage1
# Dify アプリのオフライン評価(まず --dry-run で流す先のアプリと質問を確かめる)
$C run --rm dify-eval --dataset "<データセット名>" --limit 3 --dry-run
$C run --rm dify-eval --dataset "<データセット名>"
# 実験の結果を書き出して、2 回を比べる
$C run --rm --entrypoint python dify-eval /app/fetch_experiment_run.py --dataset "<データセット名>" --run "<run 名>" --out /out/runs/<run 名>.jsonl
$C run --rm --entrypoint python dify-eval /app/regression_check.py /out/runs/<基準>.jsonl /out/runs/<候補>.jsonl
# 台帳
$C run --rm registry status
$C run --rm registry promote --min-delta 5
```

Langfuse の画面から評価を起動する時は、データセットの Run Experiment で URL `http://jobs-trigger/remote-experiment`、
Config `{"app": "<Dify アプリ名>", "limit": 0}`(`run_name`・`description` も可)。同時に走るのは 1 本だけ(実行中は 409)。
記録とログは `out/remote_runs/`。

### 5. 停止

```bash
docker compose --env-file ../langfuse/.env --env-file .env -f compose.yaml -f compose.backend-net.yaml stop trigger
docker compose --env-file ../langfuse/.env --env-file .env -f compose.yaml -f compose.backend-net.yaml down    # 出力は OUT_DIR に残る
```

## 実行時に社外へ通信しない設定

- `LITELLM_LOCAL_MODEL_COST_MAP=True`: litellm と dspy は起動時に GitHub からモデルの料金表を取りに行く(requirements.lock の版で確認)。同梱の写しを使わせる。
- `MLFLOW_DISABLE_TELEMETRY=true` / `DO_NOT_TRACK=true`: MLflow クライアントの利用統計を止める。
- `HF_HUB_OFFLINE=1`: Hugging Face Hub に問い合わせない(トークナイザはファイルから読む)。
- `LANGFUSE_BASE_URL` と `LANGFUSE_HOST` の両方を渡す: Langfuse の SDK 5.x は BASE_URL が正で HOST は旧名。両方無いとクラウドの既定値へ送ろうとする。

Dockerfile と compose.yaml の両方に入れてある。導入時のみ外部通信: ベースイメージ `python:3.12.13-slim`(digest 固定)と requirements.lock の取得。

## 注意(既知の不具合と、パッケージでの扱い)

1. **生成・判定・反射 LM の 3 役は独立に設定する。** 判定が生成のモデルに引きずられると、モデルを入れ替えた実験で判定が 404 →
   全問 0 点になる(同じモデル同士だと潜伏する)。既定は生成 `GEN_MODEL=llm-std`、判定 `JUDGE_MODEL=sys-judge`、反射 LM は判定と同じ。
2. **評価セットの変数(DATA_TRAIN 等)を compose の共通の環境変数に置かない。** 同じ名前を p3_check.py(法令チェック)も読み、
   QA のセットを読んで壊れる。評価セットは置き場所(/out/evalset、/out/checkset)で渡し、スクリプトの既定値に任せる。
3. **`RETRIEVAL` が空だと、評価セットに焼き込んだ文脈(retrieved[])を使う。** retrieved の無い評価セットでは文脈が空のまま回答・採点される。
   検索して文脈を作るなら `RETRIEVAL`(例 `{"emb":"ruri","mode":"bm25","use_rerank":false,"top_k":4,"ctx_n":4}`)と `corpus.jsonl` を用意する。
4. **判定モデルを替えたら、champion を今の判定モデルで採点し直してから比べる**(optimize が自動で行う)。ただし自動で採点し直すのは、
   champion のタグ gen_model と retrieval が今のジョブの設定(`GEN_MODEL`・`RETRIEVAL`。空なら `baked-top3`)と同じで、
   タグ prompt のファイルが `OUT_DIR` にある時だけである。素のプロンプト(baseline-signature)の champion は読み込むファイルが無いので採点し直されない。
   既存の台帳から引き継いだ champion は、この条件に当たらないことがある。例えば gen_model が実体名(`google/gemma-4-26B-A4B-it`)、
   prompt が baseline-signature、retrieval が ruri・bm25 の検索設定の版である。この時 optimize は採点し直さず、引き継ぎ元で測った
   judge_rate と、今のセットと判定モデルで測った challenger の点を比べる。最初の optimize の前に、次のどちらかを行う。
   - 今のセットと判定モデルで champion を採点し、その値を champion の版のタグに書く。採点は下の 1 行目で行う(4 節の `$C` を使う。
     `RETRIEVAL` は champion のタグ retrieval の値にする。`corpus.jsonl` と、埋め込み `EMBED_RURI` に届くことが要る)。
     `--eval-only` の引数は、タグ prompt が baseline-signature なら `baseline`、ファイルなら `/out/<そのファイル名>` にする。
     `--eval-only` は MLflow の run に `eval_only_dev` を残すだけで、版のタグは書き換えない。ログの `[eval-only] dev judge_rate = <値>` の値を
     小数 2 桁に丸め、2 行目で champion の版の `judge_rate` に、今の `JUDGE_MODEL` を `judge_model` に書く(MLflow の画面で版のタグを直してもよい)。
     `<版>` は `registry status` で `@champion` の付いた版の番号である。

     ```bash
     # 例: タグ prompt が baseline-signature、retrieval が ruri・bm25 の champion
     $C run --rm -e RETRIEVAL='{"emb":"ruri","mode":"bm25","use_rerank":false,"top_k":4,"ctx_n":4}' optimize --eval-only baseline
     $C run --rm --entrypoint python registry -c "import os; from mlflow import MlflowClient; c = MlflowClient(os.environ['MLFLOW_URI']); c.set_model_version_tag(os.environ.get('REGISTRY_MODEL', 'qa'), '<版>', 'judge_rate', '<dev の値>'); c.set_model_version_tag(os.environ.get('REGISTRY_MODEL', 'qa'), '<版>', 'judge_model', os.environ['JUDGE_MODEL'])"
     ```
   - この採点を行わず、新しいフロントで測った版を champion に付け直す(MLflow の画面か `MlflowClient.set_registered_model_alias`)。
5. **gemma は並列の要求でハングすることがある(既知の不具合)。** 受け口は同時に 1 本だけ流し、dify-eval は 1 問ずつ直列に流す(変えない)。
6. **ゲートウェイの上限(rpm / tpm)で 429 が返る。** dify-eval は 70 秒待って 3 回まで送り直す(`DIFY_RATE_LIMIT_WAIT` / `DIFY_RATE_LIMIT_RETRIES`)。
   評価用のキーは上限の緩いチームに置く。
7. **trigger は status.json を書かない。** status.json はダッシュボード用の機能で、ツールの台帳(tools.json)と GPU の台帳(services.yaml)を
   前提にする。パッケージにはどちらも無いので、compose で `STATUS_ENABLED=0` にしてある。定時の最適化は既定で止めてある(`JOBS_SCHEDULE_AT=off`)。
8. **スクリプトがモデルの実体名を前提にしている箇所。** 方針どおり論理名で呼ぶと、MLflow の台帳に残るモデル名(タグ gen_model /
   judge_model)は `llm-std` / `sys-judge` になり、実体のどのモデルで測ったかは台帳に残らない。champion の再採点は「gen_model が同じ」
   ことを条件にするため、共通の層が `llm-std` の中身を替えても同じ物として再採点が走る(採点は今の中身で行うので比較は公平)。
   実体のモデル名を台帳に残したい時は、その回だけ `-e GEN_MODEL=<実体名> -e GEN_BASE=http://vllm-chat:8000/v1` で直接呼ぶ。
9. **`registry sync-litellm` はパッケージでは使わない。** champion の gen_model(実体名)を見て LiteLLM の設定の AUTO-SYNC 区画を書き換える。
   gen_model が論理名(`llm-std`)の版では対応表 `REGISTRY_BACKENDS` に無く止まる。compose もその設定を渡さない。
   送り先の切替は backend/ledger/README.md の「昇格とゲートウェイへの反映」による。
10. **最適化の LLM 呼び出しは Langfuse に記録されない。** p0_flywheel.py / p3_check.py は litellm の `langfuse` コールバックを使うが、
    litellm 1.105.1 はこれに langfuse 4.7 以上 5 未満を要求し、5.0.2 では黙って何も送らない。最適化の記録は MLflow
    (`mlflow.dspy.autolog`)で見る。
11. **make_evalset.py は既存の問題(`LEGACY_QA`、既定 /data/qa_legacy.jsonl)を前提にしている。** 無いと止まる。
    新しい利用部門の評価セットは、先に既存の問題を用意するか、別の手段で作って tune / dev / golden に分ける。
12. **MLflow の実験名と台帳のモデル名は環境変数で決める**(`MLFLOW_EXPERIMENT` 既定 `llmops-p0-qa`、`REGISTRY_MODEL` 既定 `qa`、`REGISTRY_CHECK_MODEL` 既定 `check`)。既存の台帳を引き継いだ時は、引き継ぎ元の名前を `.env` に書く。
    MLflow は共通の層に 1 つなので、複数のフロントが optimize を回すと同じ台帳のモデル(champion)を取り合う。複数のフロントで使う前に
    名前を環境変数にする改修が要る(未対応)。

## 複数フロント

- フロントごとに `FRONT_NET` を変える(compose のプロジェクト名 `<FRONT_NET>-jobs` もこれで分かれる)。受け口の別名 `jobs-trigger` は
  フロント網の中だけなので、フロント同士でぶつからない。
- 同じ機体の複数フロントで、ジョブと Langfuse の両方が backend 網の重ね合わせを使うと、backend 網の上で `langfuse-web` が複数になり、
  ジョブが別のフロントの Langfuse に届くことがある(front/langfuse の README「複数フロント」)。その時は `LANGFUSE_HOST` を
  `http://langfuse-web.<FRONT_NET>:3000`(網の名前で限定する形。起動試験で確認してから)にするか、Langfuse 側の重ね合わせを 1 フロントに限る。

## よくある失敗

| 症状 | 原因 | 対処 |
|---|---|---|
| `run` で `pull access denied for llmops-jobs` | イメージを作っていない | `docker compose ... build trigger`(同じイメージを全サービスで使う) |
| ジョブのログに `401` / `Authentication Error` | `GATEWAY_API_KEY` が空(EMPTY が送られている)か、論理名を使う権限が無いキー | 共通の層の管理者から仮想キーを受け取り `.env` に入れる |
| `404` / `model not found`(llm-std / sys-judge) | ゲートウェイにその論理名が無い | backend/gateway の論理名の表を確認。`GEN_MODEL` / `JUDGE_MODEL` を合わせる |
| `Name or service not known: litellm` / `mlflow` | 重ね合わせ(compose.backend-net.yaml)を付けていない、または backend が別の機体 | 同じ機体なら `-f compose.backend-net.yaml` を付ける。別の機体なら `.env` の URL を機体のアドレスにする |
| `Name or service not known: langfuse-web` / `dify-api` | フロント網の名前が層ごとに違う | 3 つの層の `.env` の `FRONT_NET` をそろえる |
| リモート実験が 503「回答モデルが応答しない」 | `GEN_HEALTH_URL`(既定はゲートウェイの /health/readiness)に届かない | ゲートウェイの死活を確認。同じ機体なら `GEN_HEALTH_URL=http://vllm-chat:8000/v1/models` でもよい |
| リモート実験が 503「Dify に到達できない、または API キーが無い」 | `DIFY_API_KEY` が空・違う、または Dify の api がフロント網にいない | Dify のアプリの API キーを確認。`DIFY_BASE=http://dify-api:5001/v1` に届くか確認 |
| リモート実験が 409 | 前の実験が実行中 | 終わるまで待つ(`out/remote_runs/state.json`) |
| grounding のスコアが付かない | Langfuse の鍵が空、または Dify の記録に検索の観測(dataset_retrieval)が無い | trigger のログの「[scorer]」を見る。鍵を入れて `up -d trigger` |
| optimize の正答率が極端に低い | 文脈が空(注意 3)、または判定の要求が 429 で落ちている | `RETRIEVAL` を設定する。判定のキーの上限を確認 |
| optuna が `[tok] tokenizer unavailable` | `RURI_TOKENIZER` のファイルが無い | DATA_DIR に tokenizer.json を置く(無ければ近似で続く) |
| optimize が「別のflywheelが実行中」で即終了 | `out/flywheel.lock` が残っている(3 時間以内) | 実行中のジョブが無いことを確かめて消す |
