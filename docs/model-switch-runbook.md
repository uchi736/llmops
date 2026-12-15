# 共通LLMの評価・切替・復旧手順

[基本仕様書](model-evaluation-spec.md) ｜ [実行計画](model-evaluation-implementation-plan.html) ｜ [架空データによる復旧演習](model-evaluation-demo.html)

## 1. まず端末内で試す

リポジトリ直下で Python 3.12 以上と OpenSSL を使う。テストは一時 DB、模擬応答、ループバックの HTTPS を使用する。実際の Dify、Langfuse、GPU、台帳の鍵は不要。

```bash
python3 -m unittest discover -s tests
python3 docs/llmops-eval-01/check_current.py
work=$(mktemp -d)
python3 tests/demo_evaluation.py "$work/drill"
printf '%s\n' "$work/drill/index.html"
```

出力した `index.html` をブラウザで開く。`plan.json` は入力例、`design.job` は領域への依頼、`design.dataset` は固定入力、`history.json` は承認と復旧の証跡。演習では公開問題と3領域で条件を満たした後、切替後に遅延を検出して旧版へ戻す。データ、担当者、閾値は架空。実環境には流用しない。

## 2. 初期設定と運用の境界

| 場所 | 準備するもの |
|---|---|
| 領域 | フロントごとに独立した Langfuse、データディレクトリ、評価用ゲートウェイ鍵、領域トークン、信頼する本社 CA |
| 本社 | HTTPS 証明書、トークン一覧、評価用 SQLite、役割を分けた OS アカウント。公開問題と計画はアクセスが制限されたディレクトリに置く |
| 配信 | 現行・候補・判定器の配備記録、固定した重み、ゲートウェイの実効設定、負荷枠、旧環境へ戻せる設定と配信先 |

本社機で `scripts/gen-env.sh evaluation` を実行し、`backend/evaluation/.env` の UID・GID と待受アドレスを設定する。`state/` と `secrets/` は同ディレクトリに作り、サービスの実行ユーザーだけが必要なファイルを読み書きできるようにする。既定は `127.0.0.1:8443`。領域からの接続には、社内の許可した経路で証明書のホスト名と一致する HTTPS 宛先を用意する。API をインターネットに公開しない。

- `secrets/server.crt`、`server.key`、`tokens.json` を配置する。トークン一覧は領域 ID をキーとする JSON オブジェクト。値は領域ごとに別の乱数。`openssl rand -hex 32` 相当を保護された経路で配る。`public`、`unknown` は予約済み。更新時は API を再起動する。
- 管理者が `secrets/roles.json` に OS ログイン名と役割を設定する。例は `{"planning":"planner","review":"approver","ops":"operator","audit":"reader"}`。CLI は実行ユーザーを取得する。役割変更や DB の直接編集を防ぐため、管理用ファイル、実行コード、SQLite への直接アクセスを制限する。CLI の役割判定だけでは DB 管理者による改変は防げない。
- `scripts/stack.sh config evaluation` と `scripts/stack.sh up evaluation` で明示起動する。通常の `up backend` では起動しない。検証環境で TLS、権限、バックアップ復元、リソース上限を点検する。
- 本社の管理コマンドはリポジトリ直下で以下の準備をして使う。`admin.py` はローカル専用。`reader` は照会、`planner` は発行・公開評価・失効、`approver` は承認・差し戻し、`operator` は配信先の確認を担当する。

```bash
umask 077
export PYTHONPATH="$PWD/front/jobs/app:$PWD/backend/evaluation"
export EVAL_DB="$PWD/backend/evaluation/state/ledger.sqlite"
hq() { python3 backend/evaluation/admin.py "$@"; }
hq runner
hq catalog
```

`front/jobs` では `.env` の `FRONT_NAME`、`APP_ID`、`NODE_ID` と出力先を領域ごとに固定する。`EVAL_HQ` には本社の HTTPS URL、`EVAL_UID` と `EVAL_GID` には領域側のファイル所有者を指定する。`secrets/evaluation/token` と `secrets/evaluation/ca.crt` に自領域の鍵と CA を置く。`out/evaluation` を作成する。`OUT_DIR` を変更した場合は出力先を読み替える。

```bash
cd front/jobs
job=(docker compose --env-file .env -f compose.yaml -f compose.backend-net.yaml)
# ゲートウェイが別ホストなら上の -f compose.backend-net.yaml を外す
"${job[@]}" build evaluate
evaluate() { "${job[@]}" run --rm -T evaluate "$@"; }
```

### 既存環境の移行

旧 MLflow と採点状態を退避し、領域外からの旧台帳への接続を遮断する。既存の DB や成果物の自動移行・削除は行わない。旧版は保管期限と閲覧権限を確認する。領域の実験は `OUT_DIR/apps/<領域>/<アプリ>/<ノード>` に保存する。`AUTO_REGISTER=0` でも保存先は同じ。`@champion` はアプリ内だけに適用する。共通 MLflow は本社のループバックと専用網で使う。

採点は `SCORER_WRITEBACK=0` で試行し、`scorer.sqlite3` の状態と Langfuse を照合する。既定では初回に過去1時間、以後は15分重ねて全ページを取得する。1巡の処理上限は200件。未処理分は次回に続ける。送信を有効にすると採点版が切り替わる。過去の採点と対象期間を確認し、判定器や条件を変更した時は `SCORER_VERSION` を更新する。障害時は書き戻しを止め、送信待ちと既存スコア ID を照合する。

## 3. 領域で入力を確定する

1. 実行経路ごとに生成直前の入力が取れるか、既知の文書、検索なし、検索0件、記録欠損の4例で確認する。Dify 標準トレースで足りない場合は領域内の観測を補う。回収した文書と実際に提示した文書を照合する。
2. 領域内のエクスポートは1行1トレース。トレースまたは観測の `metadata.evaluation_input` に `tests/scenario.py` の `trace()` と同形の入力を記録する。`request.messages` は展開済みの指示・履歴と質問、`generation` は生成時の値。文書は `documents` に提示順の `text` と `version` を残す。ツール履歴は完結した組だけを使う。元回答・採点理由・認証ヘッダーを入力欄に入れない。
3. 以下でレビュー用の下書きを作る。マスキング、分類、会話・類似群の対応、業務推論の許可を点検する。確認した行だけ `approved` と `allow_inference` を true にする。未確認行も取得率の分母に残す。分割用の `purpose=optimize` 行を同じ一覧に含める。`category` は通常 `normal`、難例 `hard`、重大 `critical` を分ける。重大例と本社の `public` には確認済み `gold` が必要。
4. 凍結は新しいファイル名で行う。下の ID、期限、抽出数は例。実行前に社内で決めた値に置き換える。`--limit` で層別抽出する場合は `stratum` を指定する。重大例は抽出上限を設けない。

```bash
evaluate /app/capture_input.py /out/evaluation/traces.jsonl /out/evaluation/drafts.jsonl
# 領域責任者が確認した reviewed.jsonl を配置する
evaluate /app/build_evalset.py /out/evaluation/reviewed.jsonl /out/evaluation/qa-v1.json \
  --domain design --set-id qa --version v1 --category normal --rule review-v1 \
  --expires "$EXPIRY" --seed 42 > out/evaluation/manifest.json
evaluate /app/eval_client.py register /out/evaluation/manifest.json
```

本社登録は `manifest.json` のみ。保存された内容の照合値、件数、期限を含む。レビュー用の行が欠けていれば取得率は過大になるので、分岐不明や観測漏れの残るアプリは必須評価を保留する。削除依頼時は `{"domain":"design","set_id":"qa","version":"v1","status":"stopped"}` を `eval_client.py suspend` で送信し、実行中のジョブを停止する。元データ、出力、退避分を領域の規則に従って削除し、新版を再評価する。`retired` は廃止を表す。

## 4. 実体照合と計画発行

- `backend/serve` の `staging` プロファイルは候補専用。GPU 枠の確保後に `VLLM_STG_MODEL`、`VLLM_STG_REVISION`、イメージ、引数を設定する。`scripts/fetch-models.sh stg` が報告するコミットと照合する。通常の配信環境と別に起動・停止する。
- 本社の照合プロセスにゲートウェイと同じ `SERVE_CHAT_*`、`SERVE_STG_*`、`SERVE_JUDGE_*` の URL・MODEL を明示する。インベントリのキーは `llm-std`、`llm-std-stg`、`sys-judge`。各値は `url, model, revision, quantization, image, template, options` を文字列で記録したオブジェクト。重みは固定コミット、イメージは SHA-256 ダイジェストを指定する。
- `python3 backend/evaluation/preflight.py inventory.json > routes.next` が成功した時だけ `mv routes.next routes.json` で更新する。実効設定と各上流の `/models` を確認する。重みやテンプレートは配備記録との手作業の照合も必要。配信先の情報を含むインベントリは本社に保持し、照合値だけを領域に渡す。比較中も更新・監視する。静的ファイルだけでは途中の実体変更を検知できない。変更や照合不能時はジョブを止めて `hq invalidate "$EID" drift` を実行する。
- `hq catalog` と演習の `plan.json` を基に計画を確定する。`runner` に `hq runner`、`routes` に上記の照合値を使う。`deadline` と各期限はタイムゾーン付き。得点、改善目標、許容幅はポイント、取得率、有効対率、失敗率、信頼水準は0〜1、遅延はミリ秒。`max_requests` は依頼ごとの上限。`confidence`、`resamples`、`seed` で層ごとに類似群を再抽出するブートストラップ区間を固定する。
- `items` に全必須領域、対象の版・指標、最低件数、各閾値を設定する。初期の公開評価だけの計画では業務領域の未評価を明示する。業務領域を必須化した後は省略できない。判定器が生成側と共通なら独立確認後にだけ `independent=true`、負荷と機器が同等の場合だけ `comparable=true` にする。計画を変更する場合は旧評価を失効させ別 ID で発行する。

## 5. 比較、提出、再送

公開問題は出典、版、ライセンス、採点法を確認して本社で凍結する。`build_evalset.py` で `--domain public --category public` を指定する。入力には `origin=public` を使う。初期値は最初の公開評価の `base` と実体の記録。以降も候補ごとに現行を測定し直す。公開評価には `exact` または `gold` を使う。

```bash
# 本社。$EID は plan.json の evaluation_id
hq register-public public-manifest.json
hq issue plan.json
hq jobs "$EID" > public-jobs.json
# 対象を1つ取り出す。複数なら全件について別ファイルで繰り返す
python3 -c 'import json; print(json.dumps(json.load(open("public-jobs.json"))[0]))' > public.job
# 実行環境に GEN_BASE（/v1 まで）と評価専用 GATEWAY_API_KEY を設定
hq benchmark public.dataset public.job routes.json public-result.json
hq receive-public public-result.json
```

```bash
# 領域。取得した .job のパスを JOB に指定する
evaluate /app/eval_client.py jobs "$EID"
evaluate /app/compare_models.py /out/evaluation/qa-v1.json "$JOB" \
  /out/evaluation/routes.json /out/evaluation/result.json
evaluate /app/eval_client.py results /out/evaluation/result.json
# 通信復旧時だけ、保存済みの同一内容を再送
evaluate /app/eval_client.py retry
```

領域は `eval_client.py progress 進捗.json` で進捗を通知できる。形式は `{"evaluation_id":"trial-01","domain":"design","state":"running","processed":4,"retries":0,"reason":"ok"}`。429 では負荷が下がるまで実行を延期する。配信版や判定条件が変わった時は `state=cancelled` と `reason=invalidated` を報告し、同じ ID を再利用しない。通信断では `pending/` を保持する。競合が発生した結果は上書きせず、原因を確認して再評価する。

`hq report "$EID"` が判定値を返す。`hq html "$EID" > review.html` で本社内で閲覧する。指標別の適用外・文書0件を除く母数と有効対を確認し、重大例は領域責任者が個別に点検する。低下・重大回帰・運用違反、証拠不足、目標未達、承認待ちの順で判定する。`hq audit "$EID"` で操作履歴を照合する。承認待ちの集計値を MLflow に転記する時だけ、本社の MLflow クライアント環境に `HQ_MLFLOW_URI=http://127.0.0.1:5000` を設定し、`hq project "$EID"` を実行する。転記先は `common-evaluation`。転記の成否は採否に使わない。

## 6. 承認・切替・復旧

1. 本社承認者は実際の計画・結果・実体・独立確認・復旧条件を照合し、根拠の管理番号で `hq approve "$EID" "$TICKET"` または `hq reject "$EID" "$TICKET"` を実行する。判断は同じ ID に対して一度だけ記録する。
2. 運用者は旧設定、旧配信先、実効イメージと復旧手順を退避する。`{"backup_id":"backup-01","recovery_ready":true}` 形式の確認票で `hq prepare "$EID" "$TICKET" inventory.json backup.json` を実行する。終了コードが0の時だけ変更できる。停止・競合・期限切れ・実体変更・結果差異があれば中止する。
3. 切替には別途承認した作業時間と作業指示を使う。`SERVE_JUDGE_*` と `SERVE_STG_*` を固定し、`SERVE_CHAT_*` だけを候補に向ける。運用者が [ゲートウェイの手順](../backend/gateway/README.md) 第5.6節で反映する。CLI は配信設定を書き換えない。
4. 更新後の実効設定とインベントリを照合し、試験応答、失敗率、遅延、領域別異常を記録する。確認票の形式は `{"response":true,"failure_rate":true,"latency":true,"domains":true}`。異常項目は false とする。`hq switched "$EID" "$TICKET" current.json checks.json` を実行する。`restore_required`、想定外の実体、確認不能、領域異常があれば復旧に移る。
5. 旧設定を戻してゲートウェイに反映し、旧実体、判定器、試験応答、失敗率、遅延、領域状況を再確認する。全確認が済んでから `hq restored "$EID" "$INCIDENT" restored.json checks.json` を実行する。候補が停止している時は復旧確認のインベントリから候補を省略できる。旧配信先と判定器は再照合する。判定が失効していても復旧の記録は可能。復旧未確認の間は再切替を凍結する。
6. 切替・復旧後は履歴と HTML を再取得し、証跡を本社内に保管する。台帳バックアップは受領を止めて SQLite のバックアップ機能で取得し、隔離環境で計画・結果・履歴を照合する。

## 7. 本番導入前の確認

- T01〜03 は `test_scorer.py`、`test_evalset.py` で確認する。実機での取得率、遅着時間、異なるアプリの入力形式、マスキングを別途確認する。
- T04〜06 は `test_exchange.py`、`test_decision.py`、`test_release.py` で確認する。正常時・例外時の架空文字列を共通ログ、監視、MLflow、ゲートウェイ DB で検索し、本文が残れば導入を止める。
- T07〜11 は `test_decision.py`、`test_release.py` と演習で確認する。実際の GPU・負荷をそろえ、切替と復旧を検証環境で演習する。
- 本番用の公開問題、標本数、抽出率、閾値、保持・削除期間、最小集計単位、必須領域、承認権限、停止と復旧の基準は未確定。これらと機器の確認が終わるまで、演習結果を本番移行の根拠にはしない。
