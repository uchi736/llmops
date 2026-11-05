# migrate: 既存の環境(移行元)から新しい環境(移行先)へのデータの引き継ぎ

## 目的

既存の環境で使ってきた設定と資産(評価データセット・評価ルール・登録済みの束・アプリ・仮想キー)を、
このパッケージで立てた新しい環境(backend と、利用部門ごとの front)へ移す。
新しい環境を空のまま始めると、評価の基準線・昇格の履歴・利用者に配った鍵を作り直すことになるためである。

本書では、移行元を「読み取り元」、移行先を「取り込み先」とも呼ぶ。鍵ファイルの引数もこの対応で、`--src-env` が読み取り元、`--dst-env` が取り込み先である。
移行元のコンテナ名・DB 名・URL は環境ごとに異なるので、すべて引数か鍵ファイルの変数で指定する(下の「移行元の指定」)。

方針は次の 3 点である。

- **読み取り元は変更しない。** 書き出しは読み取りだけで行う(API の GET、読み取り専用の DB 接続、pg_dump)。
- **取り込みは既定で下見(--dry-run)とする。** `--apply` を付けたときだけ書き込む。同じ名前の物が取り込み先にあれば作らない(何度流してもよい)。
- **鍵は引数にも画面にも出さない。** 鍵は env ファイル(`--src-env` / `--dst-env`)から読む。

## 対象と方式の一覧

| 対象 | 移す物 | 方式 | 書き出し | 取り込み | 移らない物(手作業) |
|---|---|---|---|---|---|
| LiteLLM(backend/gateway) | 仮想キー・チーム・ユーザー・予算・利用額・利用ログ | DB ごと(pg_dump / pg_restore) | `litellm_db_export.sh` | `litellm_db_import.sh` | なし。ただし LITELLM_SALT_KEY を元と同じ値にする |
| MLflow(backend/ledger) | 登録モデル(説明・タグ・別名)、各版(タグ・説明・stage)、版の元の run(params・metrics 全履歴・tags・成果物)、版のタグが参照する run、LoggedModel | REST API | `mlflow_export.py` | `mlflow_import.py` | 版から参照されない run(実験の履歴)・トレース |
| Langfuse(front/langfuse) | プロンプト全版・データセットと全項目・スコア設定・評価器(プロジェクト所有)・評価ルール・LLM 接続(鍵以外)・料金用モデル定義・ダッシュボード・アノテーションキュー | 公開 API(/api/public/...) | `langfuse_export.py` | `langfuse_import.py` | 書き出し先の `MANUAL.md` に一覧が出る |
| Dify(front/dify) | アプリ DSL(全アプリ、ワークフロー型は下書きと公開版)・カスタムツール定義・外部ナレッジ・ナレッジの原本と処理ルールとチャンク | 書き出し: dify-api の中で Dify 自身の DSL 書き出し処理、取り込み: コンソール API とナレッジ API | `dify_export.sh` | `dify_import.py` | 書き出し先の `MANUAL.md` に一覧が出る |

公開 API で作れない物(手作業で再設定する物)は、書き出しのたびに `migrate/export/<対象>/MANUAL.md` へ出る。主な物は次のとおり。

- Langfuse: 評価ルールが使う「既定の評価モデル」(プロジェクト設定 → Evaluators の Default model)、LLM 接続の鍵、データセットの「リモート実験」の通知先、旧形式(view=traces)のダッシュボードのタイル、トレース・スコアの履歴、メンバーと API キー
- Dify: モデルプロバイダ(プラグイン)と資格情報、アプリの観測(トレース連携)の設定、アプリの API キー(app-...)とナレッジの API キー(dataset-...)、ワークフローのツール公開、MCP ツール、ナレッジパイプライン型のナレッジ、メンバー・会話履歴・注釈

## 全体の流れ

| 段 | いつ | なぜ | どうやって |
|---|---|---|---|
| 0. 鍵ファイルを作る | 最初に 1 回 | 鍵を引数に書かないため | `.env.example` を読み取り元用・取り込み先用に写して値を入れる(下記) |
| 1. 書き出す | 移す直前(移行元の更新を止めてから) | 書き出した後の変更は移らないため | 4 対象を書き出す。読み取りだけなので移行元は止めなくてよい |
| 2. 取り込み先を立てる | 1 の後 | 取り込みは稼働中の取り込み先へ API で行うため | backend(gateway は **litellm-db だけ先に**)→ ledger → front(langfuse・dify)の順 |
| 3. 下見する | 取り込みの直前 | 何を作り何を飛ばすかを先に確かめるため | 各取り込みを `--apply` なしで流す |
| 4. 取り込む | 3 で問題が無ければ | | LiteLLM → MLflow → Langfuse → Dify の順に `--apply` で流す |
| 5. 手作業で再設定する | 4 の後 | API で作れない物があるため | `migrate/export/*/MANUAL.md` を上から片付ける |
| 6. 確かめる | 5 の後 | | 下の「確認」の項 |

書き出しは `migrate/export/<対象>` に置く(下の例はすべてパッケージのルートで実行する形である)。
業務の文書・鍵のハッシュ・DB の dump を含むため、スクリプトは本人だけが読める権限(umask 077)で書く。git に入れない。
git の除外は `migrate/.gitignore`(`migrate/` の下の `export/` ほか)と、ルートの `.gitignore`(ルート直下の `export/` ほか)にある。
これ以外の場所(例: `backend/export/`)に書くと除外されないので、`--out` / `--in` は例のとおり `migrate/export/...` にする。
パッケージの外に置く時は、その場所に移ってから `<パッケージ>/migrate/run.sh` 等を呼び、env ファイルと書き出し先をその場所からの相対パスで渡す。
移行が済んだら `rm -rf migrate/export/` で消す。

### 0. 鍵ファイル

```sh
cp migrate/.env.example migrate/source.env     # 読み取り元(移行元)
cp migrate/.env.example migrate/front-a.env    # 取り込み先(移行先のフロント a)
chmod 600 migrate/*.env
# エディタで値を入れる。使わない項目は空でよい
```

- 移行元の Langfuse の鍵(LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY)は、移行元のプロジェクトの設定 → API Keys で発行するか、移行元のジョブが使っている env ファイルから写す。
  写した LANGFUSE_HOST がコンテナ網の名前であれば、**書き出し時はホストから届く URL に読み替える**(例: `--host http://127.0.0.1:3000`)。
- 取り込み先の Langfuse の鍵は、front/langfuse の `.env` の LANGFUSE_INIT_PROJECT_PUBLIC_KEY / LANGFUSE_INIT_PROJECT_SECRET_KEY を写す
  (初期化で作られたプロジェクトに取り込まれる)。別のプロジェクトに入れるなら、画面でプロジェクトを作って API キーを発行する。
- 公開 API の鍵はプロジェクト単位である。移行元の Langfuse にプロジェクトが複数あるときは、**プロジェクトごとに鍵ファイルを分けて書き出す。**

## 実行のしかた

python のスクリプト(`*_export.py` / `*_import.py`)は標準ライブラリだけで書いてある。python 3.10 以上があればホストで直接動かせる。

```sh
python3 migrate/langfuse_export.py --help
```

ホストの python を使いたくない、または python が無い機体では `run.sh` で一時コンテナ(メモリ上限 1g、終了後に消える)で動かす。
env ファイルと書き出し先は**いまいるディレクトリからの相対パス**で渡す(コンテナからはいまいるディレクトリしか見えない)。

```sh
migrate/run.sh langfuse_export.py --src-env migrate/source.env --host http://127.0.0.1:3000 --out migrate/export/langfuse
```

- `run.sh` は既定で `--network host`(ホストの 127.0.0.1:<port> に届くようにする)。`MIGRATE_NETWORK` で変えられる。
- **導入時のみ外部通信:** `run.sh` が使う python イメージ(`python:3.12.13-slim`、digest 固定)の初回取得。
  スクリプト自体は、指定した Langfuse / MLflow / Dify / postgres 以外へは通信しない。
- シェルのスクリプト(`dify_export.sh`・`litellm_db_*.sh`)は docker を使うのでホストで直接動かす。

## 1. 書き出し(読み取り元)

### 移行元の指定

移行元の所在は次の引数・変数で指定する。表の「例」は、Langfuse の postgres に LiteLLM の DB を同居させ、Dify を公式の compose で立てた環境の値である。
移行元で `docker ps` と各サービスの設定を見て読み替える。

| 指定する物 | 引数・変数 | 例 |
|---|---|---|
| LiteLLM の DB を持つ postgres のコンテナと DB 名 | `litellm_db_export.sh` の `--container` / `--db` / `--db-user` | `langfuse-postgres` / `litellm` / 省略時はコンテナの POSTGRES_USER |
| MLflow の URL | 鍵ファイルの `MLFLOW_TRACKING_URI`、または `mlflow_export.py --tracking-uri` | `http://127.0.0.1:5000` |
| Langfuse の URL と鍵 | 鍵ファイルの `LANGFUSE_HOST` / `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY`、URL は `--host` でも可 | `http://127.0.0.1:3000` |
| Dify の API サーバのコンテナ | `dify_export.sh` の `--container` | `dify-api-1` |

### 実行例

```sh
# LiteLLM の DB(例: Langfuse の postgres の中の DB litellm)
migrate/litellm_db_export.sh --container langfuse-postgres --db litellm --out migrate/export/litellm
# MLflow
python3 migrate/mlflow_export.py --src-env migrate/source.env --out migrate/export/mlflow
# Langfuse(プロジェクトごとに鍵ファイルを分ける)
python3 migrate/langfuse_export.py --src-env migrate/source.env --host http://127.0.0.1:3000 --out migrate/export/langfuse
# Dify(稼働中の dify-api コンテナの中で書き出す)
migrate/dify_export.sh --container dify-api-1 --out migrate/export/dify
```

各書き出しは最後に件数を表示し、`manifest.json` に件数と元の版を残す。

## 2〜4. 取り込み(取り込み先)

### LiteLLM(最初に、LiteLLM 本体を起動する前に)

- いつ: backend/gateway を立てるとき。全体の手順(パッケージの README)で `scripts/stack.sh up backend` と `scripts/stack.sh keys` を流す**前に**、
  `litellm-db` だけを先に起動して行う。LiteLLM 本体(`litellm`)はまだ起動しない。
- なぜ: LiteLLM は起動時に DB の表を作る。表ができた後に入れると重なる。その場合は `--clean` で置き換えるが、
  取り込み先で作ったキー・チームは消える(下の「よくある失敗」)。
- どうやって:

```sh
# backend/gateway/.env の LITELLM_SALT_KEY を移行元と同じ値にしておく(下の注意)
docker compose -f backend/gateway/compose.yaml --env-file backend/gateway/.env up -d litellm-db
migrate/litellm_db_import.sh --in migrate/export/litellm \
  --compose-file backend/gateway/compose.yaml --env-file backend/gateway/.env            # 下見
migrate/litellm_db_import.sh --in migrate/export/litellm \
  --compose-file backend/gateway/compose.yaml --env-file backend/gateway/.env --apply    # 実行
docker compose -f backend/gateway/compose.yaml --env-file backend/gateway/.env up -d     # 本体を起動
```

- 取り込み後に、表ごとの行数を元と照合して表示する(合わなければ終了コード 4)。
- コンテナ名で指定するなら `--container <名前>`。DB 名・ユーザーは既定でコンテナの POSTGRES_DB / POSTGRES_USER を使う。
- チームと仮想キーの「使えるモデル」は論理名(例: llm-std)で保存されている。書き出しの manifest.json の `model_names_in_teams_and_keys` と、backend/gateway の設定の論理名を突き合わせる。取り込み先に無い名前は使えず、取り込み先で増えた論理名(例: リランク)は一覧に足すまで使えない(管理画面のチーム・鍵で直す)。

### MLflow

- いつ: backend/ledger を起動した後。
- なぜ: 昇格の判定(registry.py の promote)は別名 @champion / @challenger と版のタグ(judge_rate 等)を読む。束の中身も版のタグと成果物(bundle.json)にある。
- どうやって:

```sh
python3 migrate/mlflow_import.py --dst-env migrate/front-a.env --in migrate/export/mlflow           # 下見
python3 migrate/mlflow_import.py --dst-env migrate/front-a.env --in migrate/export/mlflow --apply   # 実行
```

- 元の run は、取り込み先に**元と同じ名前の実験を新しく作り**、その中に作り直す(`--experiment-name` で 1 つにまとめることも可)。
  作り直した run には tag `migrate.source_run_id` に元の run id を残す。版のタグや source に書かれた元の run id は新しい id に書き換える。
- 版番号は元と同じにする。元に欠番(削除した版)があれば、仮の版を作ってすぐ消して番号を合わせる(MLflow は削除した版の番号を再利用しないため)。
- 元の run id と新しい run id の対応表は `migrate/export/mlflow/import_result_mlflow.json` に出る。

- 引き継いだ champion の版のタグ(judge_rate 等)は、移行元の評価セットと検索で測った値のままである。移行先の front/jobs が最初の optimize で比べる相手はこの値になる。
  最初の optimize の前に、移行先の評価セットと検索で champion を測り直すか、移行先で測った版に champion を付け直す。手順は front/jobs/README.md の注意の項にある。

### Langfuse

- いつ: front/langfuse を起動し、取り込み先のプロジェクトの鍵を鍵ファイルに入れた後。
- なぜ: 評価データセット(項目 id ごと)・評価ルール・ダッシュボードを同じ形で使い続けるため。項目の id は元と同じにする(実験の結果を項目で突き合わせられる)。
- どうやって:

```sh
python3 migrate/langfuse_import.py --dst-env migrate/front-a.env --in migrate/export/langfuse           # 下見
python3 migrate/langfuse_import.py --dst-env migrate/front-a.env --in migrate/export/langfuse --apply   # 実行
```

- 評価ルールは、元が有効なら有効で作る。取り込み先に「既定の評価モデル」が無く Langfuse が拒否したときは**無効で作る**。
  既定の評価モデルを画面で設定してから、評価ルールを画面で有効にする。
- LLM 接続は鍵(`LANGFUSE_LLM_CONNECTION_SECRET`)を鍵ファイルに入れたときだけ作る。鍵は `backend/gateway/secrets/<フロント名>.keys.env` の
  `GATEWAY_API_KEY_JOBS`(`sys-judge` を使えるキー)を写す。接続先とモデル名は
  `LANGFUSE_LLM_CONNECTION_BASE_URL` / `LANGFUSE_LLM_CONNECTION_MODELS` で取り込み先の物(ゲートウェイの /v1 と論理名)に置き換える。
- データセット項目の sourceTraceId / sourceObservationId は既定で外す(トレースは移らないため)。残すなら `--keep-source-refs`。
- dst-env の LANGFUSE_HOST がコンテナ網の名前(langfuse-web 等)でホストから届かないときは `--host http://127.0.0.1:<port>` で上書きする。

### Dify

- いつ: front/dify を起動し、初期設定(管理者の作成)を済ませ、**モデルプロバイダのプラグインとモデル(ゲートウェイの論理名)を登録した後**。
- なぜ: DSL はモデルを「プラグイン名 + モデル名」で参照する。取り込み先に無いと、アプリは取り込めても動かない。
- どうやって:

```sh
python3 migrate/dify_import.py --dst-env migrate/front-a.env --in migrate/export/dify --what tools,external,datasets,apps   # 下見
python3 migrate/dify_import.py --dst-env migrate/front-a.env --in migrate/export/dify --what tools,external          --apply
python3 migrate/dify_import.py --dst-env migrate/front-a.env --in migrate/export/dify --what datasets                --apply
#   ↑ ナレッジは非同期で埋め込み直す。画面で全文書が「利用可能」になったのを確かめてから次へ
python3 migrate/dify_import.py --dst-env migrate/front-a.env --in migrate/export/dify --what apps --publish           --apply
```

- 取り込み順は tools → external → datasets → apps(アプリが参照する先を先に作る)。
- アプリの DSL の中の、ナレッジ id とカスタムツールの id は、取り込み先で**同じ名前**の物の id に置き換えてから取り込む。
  取り込み先に無い物は下見で「取り込み先に無い」と表示する。その場合は取り込み後に画面で付け直す。
- ホスト名や URL が移行先で変わる場合は、`--replace 旧=新` で DSL・ツール定義・外部ナレッジの接続先を置き換える(何度でも指定可)。
  例: `--replace http://old-host:8080=http://new-host:8080`
- 鍵が要るカスタムツール・外部ナレッジ API は、下見が表示する変数名(例 `DIFY_TOOL_API_KEY__MY_TOOL`)で鍵ファイルに鍵を入れたときだけ作る。
- ナレッジ(general 型)は、ナレッジ API キー(`DIFY_DATASET_API_KEY`)で作り、原本ファイルを元の処理ルール(分割の規則)で流し直す。
  **ベクトルは移さないので埋め込み直しになる。** 埋め込みモデルを取り込み先の名前に変えるときは `DIFY_EMBEDDING_MODEL` / `DIFY_EMBEDDING_PROVIDER`。
  ナレッジパイプライン型は対象外(書き出しの `rag_pipeline.yml` を画面で取り込み、原本を流し直す)。
- ワークフロー型は既定で公開版の DSL を取り込む(無ければ下書き)。`--publish` で、元で公開済みだった物を取り込み後に公開する。
- 対応表(元のアプリ id → 新しい id 等)は `migrate/export/dify/import_result_dify.json` に出る。

### 参考: Dify の書き出しの中身と、ナレッジの原本の在りか

- アプリ: `tenants/<元の tenant id>/apps/<アプリ id>.{draft,published,app}.yml`(画面の「DSL をエクスポート」と同じ処理。秘密の型の環境変数は空になる)。
  `apps/index.json` に、アプリごとに参照しているナレッジとカスタムツール(元の id と名前)を載せる。取り込みはこの対応で id を置き換える。
- ナレッジの原本: Dify は文書ごとに `documents.data_source_info` に原本の id を持つ
  (画面から上げた文書は `upload_file_id`、ナレッジパイプラインの文書は `related_id`)。その id の `upload_files.key` が
  ファイルの保存先(storage。既定の opendal fs では api コンテナの作業ディレクトリ直下の `storage/`、S3 等ならそのバケット)の中の位置である。
  書き出しは Dify 自身の storage 部品で `key` を読み、`datasets/<ナレッジ id>/files/<文書 id>/<元のファイル名>` に置く。
- `datasets/<ナレッジ id>/dataset.json`: ナレッジの設定(埋め込みモデル・検索設定・処理ルール・メタデータ項目)と文書の一覧(処理ルール・有効/無効・原本の場所)。
- `datasets/<ナレッジ id>/segments.jsonl`: 元のチャンク(本文・キーワード・位置)。取り込みには使わない。埋め込み直した後の分割が元と同じかを照合するための控え。
- `tools/api_tools.json`: カスタムツールの OpenAPI 定義と認証の型(鍵の値は書き出さない)。`external_knowledge_apis.json`: 外部ナレッジ API の接続先(鍵は書き出さない)。

## 6. 確認

| 対象 | 確認 | コマンド・画面 |
|---|---|---|
| LiteLLM | 行数が元と一致(取り込みが表示)。移行元で配っていた仮想キーで呼べる | `curl -s http://127.0.0.1:4000/v1/models -H "Authorization: Bearer <配った仮想キー>"` / 管理画面 /ui の Keys・Teams |
| MLflow | 別名と版番号が元と同じ | `curl -s 'http://127.0.0.1:5000/api/2.0/mlflow/registered-models/get?name=<モデル名>'` の aliases、画面の Models |
| Langfuse | データセットの項目数・評価ルールの数と有効/無効 | 下見を取り込み後にもう一度流し、すべて「飛ばす(同名あり)」になること |
| Dify | アプリが開けて動く、ナレッジが「利用可能」 | 画面でアプリを開いて試す。ジョブ(front/jobs)の DIFY_API_KEY を新しいアプリの API キーに差し替える |

## 注意

- **LITELLM_SALT_KEY は元と同じ値にする。** DB に暗号化して保存した値(画面で登録したモデルの API キー・資格情報など)はこの鍵で復号する。
  違う値で起動すると、それらが読めなくなる。仮想キーはハッシュで保存されているので影響を受けない。マスターキーは新しい値でよい。
- **LiteLLM は移行元と同じ版で最初に起動する。** dump には LiteLLM の表の移行記録(_prisma_migrations)が入っている。版を上げるのは引き継いだ後にする。
  backend/gateway の既定のイメージは 1.92.0 である。移行元の版が異なるときは、`LITELLM_IMAGE` で移行元の版を指定して最初に起動する。
- **移行元の LANGFUSE_HOST がコンテナ網の名前(例: langfuse-web)のことがある。** ホストから書き出すときは、ホストから届く URL を `--host` で渡す。
- **Dify の DSL のナレッジ id はワークスペースごとの暗号で書き出される。** そのまま別の環境に取り込むと黙って外れる。
  `dify_export.sh` が書き出し時に平文に戻し、`dify_import.py` が取り込み先の id に置き換える。
- **Dify の書き出しで `Error extracting node dependency` と出ることがある。** 元のアプリが、元の環境に入っていないプラグインを参照しているときの Dify 自身の警告で、書き出しは続く(画面の書き出しと同じ)。
- **Dify の取り込みはコンソール API の `/console/api/version` を呼ばない。** この API は取り込み先から更新確認のため社外へ通信するため。
- **Dify のカスタムツールが私設網の宛先(内部のホスト名・プライベート IP)に届くには、取り込み先の SSRF プロキシの許可が要る。**
  許可が無いと、その宛先へのカスタムツールの呼び出しはすべて失敗する。front/dify の README を参照。
- **Langfuse の評価ルールの発火条件。** 観測向け(target=observation)のルールは OTel 経由で取り込んだ観測にだけ発火し、
  実験向け(target=experiment)は SDK の実験(run_experiment)の観測にだけ発火する。取り込んだルールも同じ条件で動く。
- **データの書き出しは業務の文書を含む。** 置き場は `migrate/export/` の下(git から除外済み)かパッケージの外にし、移行後に消す。
- **dify_export.sh は稼働中の dify-api コンテナの中で python を 1 本動かす**(数秒〜数分、数百 MB)。DB は読み取り専用で開き、commit しない。
  コンテナの中には何も書かない(結果は標準出力へ tar で流す)。

## よくある失敗(症状 → 原因 → 対処)

| 症状 | 原因 | 対処 |
|---|---|---|
| `Langfuse に届かない/認証できない: HTTP 401` | 鍵ファイルの鍵が別のプロジェクトの物、または公開鍵と秘密鍵の取り違え | プロジェクトの設定 → API Keys で確かめて入れ直す |
| Langfuse の書き出しで `に届かない` | LANGFUSE_HOST がコンテナ網の名前のまま | `--host http://127.0.0.1:<port>` を付ける |
| 評価ルールが「作成(無効。既定の評価モデルを…)」 | 取り込み先のプロジェクトに既定の評価モデルが無い | 画面で LLM 接続と既定の評価モデルを設定し、ルールを有効にする |
| `取り込み先の成果物の置き場が mlflow-artifacts:/ でない` | 取り込み先の MLflow が成果物の中継なしで起動している | `--artifacts-destination` を付けて起動する(backend/ledger の既定どおり) |
| MLflow で「飛ばす(同名で版のある登録モデルが既にある)」 | 取り込み先に同名の登録モデルが既にある | 意図した物なら問題なし。作り直すなら取り込み先の登録モデルを消してから流す |
| `Dify にログインできない` | 管理者のメールかパスワードの誤り、または初期設定(/install)が未完了 | 画面でログインできることを確かめる |
| `ログイン応答に csrf_token の cookie が無い` | 取り込み先の CONSOLE_API_URL / COOKIE_DOMAIN が DIFY_CONSOLE_URL と合っていない | front/dify の .env の URL を、実際に開く URL に合わせる |
| アプリの取り込みが `失敗 400` | DSL の版が新しすぎる、または必要なプラグインが無い | 取り込み先を同じ Dify の版(1.17 系)にする。プラグインを入れてから流し直す |
| アプリは作成されたが「未導入のプラグイン N 件」 | DSL の dependencies にあるプラグインが取り込み先に無い | 画面のプラグインから入れる(導入時のみ外部通信。閉域なら .difypkg を持ち込む) |
| ナレッジの文書が `失敗 400 provider_not_initialize` | 取り込み先に埋め込みモデルが登録されていない | モデルプロバイダに埋め込みモデルを登録する。名前が違うなら DIFY_EMBEDDING_MODEL / _PROVIDER |
| litellm_db_import で `取り込み先に表が既にある` | LiteLLM 本体を先に起動した(全体の手順の `scripts/stack.sh up backend`・`keys` を先に流した等) | LiteLLM を止め、`--clean` を付けて流す。**`--clean` は取り込み先の LiteLLM の表を消して元の内容に置き換えるので、取り込み先で作ったキー・チームは消える。** 取り込み後に LiteLLM を起動し、`scripts/stack.sh keys <フロント名>` を再実行する(手元の鍵ファイルの値で登録し直されるので、利用側の差し替えは要らない) |
| litellm_db_import で `取り込み先に他の接続がある` | LiteLLM 本体が動いている | `docker compose ... stop litellm` で止めてから流す |
| `行数が合わない表` | 書き出し後に元が更新された、または取り込み先に別の行がある | 書き出しからやり直す |

## ファイル

| ファイル | 役割 |
|---|---|
| `_common.py` | 共通の小道具(env ファイルの読み込み、HTTP、下見と実行の記録) |
| `langfuse_export.py` / `langfuse_import.py` | Langfuse の書き出し・取り込み |
| `mlflow_export.py` / `mlflow_import.py` | MLflow の書き出し・取り込み |
| `dify_export.sh` / `dify_export_inner.py` | Dify の書き出し(後者は dify-api コンテナの中で動く) |
| `dify_import.py` | Dify の取り込み |
| `litellm_db_export.sh` / `litellm_db_import.sh` / `sql/litellm_inventory.sql` | LiteLLM の DB の書き出し・取り込み・行数の控え |
| `run.sh` | python のスクリプトを一時コンテナで動かす |
| `.env.example` | 鍵ファイルの見本 |
