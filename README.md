# LLMOps スタック

LLM を使う業務アプリの基盤(配信・ゲートウェイ・台帳・監視・記録と評価・最適化・アプリ)を、docker compose の層ごとにまとめたパッケージである。オンプレミスで、共通の層を 1 か所に置き、利用部門ごとのフロントを増やしていく使い方を想定する。

## 1. 目的と前提

- **目的**: 機体固有の値(IP・絶対パス・コンテナ名)と秘密情報を持たない形で、同じ構成をどの環境にも立てられるようにする。
- **層の分け方**: 共通の層(backend)は基盤の運用者が 1 か所で運用し、フロント(front)は利用部門ごとに 1 式立てる。実運用の記録(Langfuse)がフロントごとにあるため、最適化と評価のジョブもフロント側に置く。
- **オンプレミス**: 実行時に社外へ通信しない設定を各層に入れてある。社外に出るのは、導入時のイメージ・モデル・プラグイン・Dify の上流のファイルの取得だけである。
- **秘密情報**: リポジトリには入れない。各層の `.env`(権限 600、git の対象外)にだけ置き、`scripts/gen-env.sh` が乱数で作る。

## 2. 構成

構成図(部品・網・ポート・流れ)は `docs/architecture.html`、死活監視の手順と障害の型ごとの応答コードの読み方は `docs/probe-guide.html` にある。

共通モデルの評価・承認・切替の目標仕様は「共通LLMの品質評価・切替 基本仕様書」初版案 v0.1（[PDF版](docs/model-evaluation-spec.pdf)・[Markdown版](docs/model-evaluation-spec.md)）にまとめた。着手時点の実装との差は第8章に示す。

[コード修正実行計画書（HTML）](docs/model-evaluation-implementation-plan.html) では、工程表から各PR案の変更対象、完了条件、受入試験、切り戻し手順を確認できる。

[評価と切替の運用手順](docs/model-switch-runbook.md) に、架空データによる試験、初期設定、承認と復旧をまとめた。[本社画面の演習例](docs/model-evaluation-demo.html) も参照。

| 区分 | 層(ディレクトリ) | 中身 | GPU | 既定のポート |
|---|---|---|---|---|
| 共通の層 | `backend/serve` | vLLM: 標準モデル(`vllm-chat`)、埋め込み(`vllm-embed`)、リランカー(`vllm-rerank`)、判定モデル(`vllm-judge`、任意) | 使う | 8000 / 8003 / 8006 / 8013 |
| 共通の層 | `backend/gateway` | LiteLLM、上限の計数用 Redis、LiteLLM 専用の postgres | 使わない | 4000 |
| 共通の層 | `backend/ledger` | MLflow(本社内の集計閲覧) | 使わない | 5000 |
| 共通の層 | `backend/evaluation` | 領域からの集計受領と評価台帳。明示起動 | 使わない | 8443 |
| 共通の層 | `backend/monitoring` | Prometheus、Grafana、死活監視(blackbox exporter) | 使わない | 9090 / 3001 |
| フロント | `front/langfuse` | Langfuse 一式(web・worker・postgres・clickhouse・redis・minio) | 使わない | 3000 |
| フロント | `front/jobs` | 最適化(DSPy・GEPA、Optuna)、オフライン評価、grounding 採点、Langfuse からの評価起動の受け口 | 使わない | 公開なし |
| フロント | `front/dify` | Dify 1.17.1。上流は導入時に公式から取得し、改造は重ね合わせに集める | 使わない | 80 |
| 道具 | `migrate` | 既存の環境からのデータの引き継ぎ(LiteLLM の DB、MLflow の台帳、Langfuse、Dify) | 使わない | なし |

- **ゲートウェイ**: アプリと最適化のジョブは、モデルを論理名(`llm-std`・`sys-judge`・`sys-embed-ruri`・`sys-rerank`)と仮想キーで呼ぶ。論理名の上流は `backend/gateway/.env` の `SERVE_*` で決める。
- **記録**: 要求と応答の本文はフロントの Langfuse に残し、共通の層の DB にはトークン数・所要時間・部署のタグだけを残す(既定)。共通ゲートウェイから中央へのトレース転送は無効。
- **網**: 層どうしは、共通の層の網(`BACKEND_NET`、既定 `llmops-backend`)と、フロントごとの網(`FRONT_NET`、既定 `llmops-front-a`)でつなぎ、ネットワークの別名(`litellm`・`mlflow`・`langfuse-web`・`dify-api` など)で名前を引く。
- **公開範囲**: ホストへの公開は既定で `127.0.0.1` に限る。別の機体から使う層だけ、その層の `.env` の `BIND_ADDR` を変える。
- **メモリ上限**: すべてのサービスに上限(`*_MEM_LIMIT`)を付けてある。統合メモリの機体では、CPU だけのコンテナでも上限が無いと機体全体を巻き込むためである。
- **イメージ**: `latest` は使わず、版の名前か digest で固定してある。

## 3. 前提

- Docker Engine と Docker Compose v2.24.4 以上。GPU を使う機体は NVIDIA Container Toolkit。
- ホストに python3(3.10 以上)・openssl・curl。
- 導入時に取得する物(導入時のみ外部通信): 各層のイメージ、配信のモデルの重み(`backend/serve/README.md`)、Dify の上流のファイル(`front/dify/fetch-upstream.sh`)、Dify のプラグイン(`front/dify/README.md`)。

## 4. 立て方

パッケージのルートで実行する。

```bash
# 0. Dify の上流(公式の docker フォルダ)を取得する
front/dify/fetch-upstream.sh

# 1. 各層の .env を作り(秘密は乱数)、共有網を作る
scripts/stack.sh init
#    ポート・網の名前・上流の URL はここで各層の .env を直す。Dify だけは front/dify/env.local を直して
#    front/dify/make-env.sh --update を実行する(Dify の .env は make-env.sh が作る物で、直接直しても戻る)

# 2. 配信(GPU)。重みを取得してから、1 つずつ起動する
#    x86_64 の独立 GPU の機体では、先に機体別の設定一式を書き込む(H200 1 枚なら h200-1gpu。backend/serve/README.md)
#    backend/serve/scripts/use-preset.sh h200-1gpu
backend/serve/scripts/fetch-models.sh
backend/serve/scripts/up-serial.sh

# 3. 共通の層を起動する
scripts/stack.sh up backend

# 4. フロント 1 つ分のチームと仮想キーを作る(ジョブのキーは front/jobs/.env に入る)
scripts/stack.sh keys front-a
#    死活監視用のキーも作る(期限なし)
KEYS=probe KEY_DURATION=none backend/gateway/scripts/bootstrap-keys.sh monitoring

# 5. フロントを起動する(Langfuse、ジョブ、Dify の順)
scripts/stack.sh up front

# 6. 死活を確かめる
scripts/stack.sh check
```

起動後に画面で行う作業は次のとおりである。共通の層が別の機体にある時は、`http://litellm:4000/v1` を `http://<共通の層の機体>:4000/v1` に読み替える。

1. **Dify の初期設定**: 画面の `/install` で初期管理者を作る(`front/dify/.env` の `INIT_PASSWORD` を使う)。
2. **モデル提供元**: OpenAI 互換のモデル提供元のプラグイン(`langgenius/openai_api_compatible`)を導入し、接続先 `http://litellm:4000/v1` と、`backend/gateway/secrets/<フロント名>.keys.env` の `GATEWAY_API_KEY_DIFY` で論理名を登録する。
3. **トレース**: Dify のアプリのトレース連携に、Langfuse(`http://langfuse-web:3000` と `front/langfuse/.env` の初期化の鍵)を設定する。
4. **評価器の判定モデル**: Langfuse の Settings の LLM Connections に、Base URL `http://litellm:4000/v1`、キー `GATEWAY_API_KEY_JOBS`、モデル `sys-judge` を登録し、Evaluators の Default model に選ぶ。Default model が無いと、評価ルールは無効のまま作られる。
5. **ジョブ**: 評価に流す Dify のアプリの API キーを `front/jobs/.env` の `DIFY_API_KEY` に入れ、`scripts/stack.sh up jobs` で作り直す。

既存の環境からデータを引き継ぐ時は、`migrate/README.md` の順番に従う。LiteLLM の DB は、手順 3 の前に LiteLLM の DB だけを起動して取り込む。LiteLLM 本体を先に起動すると表ができてしまい、取り込みの時に作り直しが要る。

## 5. よくある操作

| 操作 | いつ | どうやって |
|---|---|---|
| 設定の検証 | `.env` を直した後 | `scripts/stack.sh config` |
| 状態の一覧と死活 | 毎日・障害の時 | `scripts/stack.sh ps`、`scripts/stack.sh check` |
| 停止 | 保守の時 | `scripts/stack.sh stop <層>`。データは残る。`down -v` はデータが消えるので使わない |
| Dify の設定の変更 | ポート・網・SSRF の許可を変える時 | `front/dify/env.local` を直し、`front/dify/make-env.sh --update` の後に `scripts/stack.sh up dify` |
| 最適化を 1 周回す | 劣化を検知した時・定期 | `front/jobs/README.md` |
| 共通モデルの切替 | 本社の承認後 | [切替と復旧](docs/model-switch-runbook.md) |
| 可用性を見る | 定期 | Grafana のダッシュボード「死活監視(可用性)」(`backend/monitoring/README.md`) |

## 6. フロントを増やす

- **別の機体に立てる(標準)**: その機体にパッケージを写し、フロントの 3 層だけを立てる。共通の層の機体では、ゲートウェイの `BIND_ADDR` を開き(到達元はファイアウォールで限る)、`scripts/stack.sh keys <フロント名>` でキーを作る。フロントの機体では、`front/langfuse/.env` に `BACKEND_SAME_HOST=0` を書き、`front/jobs/.env` の `GATEWAY_URL` などを共通の層の機体のアドレスにし、作ったキーを写す。Dify は `front/dify/env.local` の `COMPOSE_FILE` から `compose.backend-net.yaml` を外す。
- **同じ機体に 2 つ目を立てる(試験用)**: パッケージのディレクトリを複製し、網の名前・公開ポート・Dify のプロジェクト名を変える。手順は `front/dify/README.md` の「2 つ目のフロントを同じ機体に立てる」にある。

## 7. 既知の制約と未確認のこと

評価機能の追加前に、配信層を除く 6 層は、起動して通しで確かめてある。ゲートウェイ経由の生成・判定・埋め込み・リランク、キーの権限と上限、台帳、監視と死活監視、Langfuse、Dify、オフライン評価、最適化の 1 周、データの引き継ぎがその範囲である。

- **配信層の起動**: 設定の検証だけで、起動は確かめていない。
- **x86_64 の機体**: 固定したイメージはすべて x86_64 版を含み、ジョブの依存も x86_64 用がそろうことを確かめた。H200 1 枚向けの設定一式(`backend/serve/presets/h200-1gpu.preset`)もある。x86_64 の機体での起動は確かめていない。
- **Dify のトレースの中身**: Dify 1.17.1 では、Langfuse に届く会話のトレースに検索・LLM の観測が入らない。観測を使う grounding 採点はこのため動かない。
- **Docker のアドレス帯**: 機体の Docker の既定のアドレス帯が尽きていると、Dify の網を作れない。`front/dify/compose.subnets.yaml` を重ねると避けられる。
- **未実行のジョブ**: 検索設定の最適化(Optuna)と、ナレッジの埋め込み直しを伴う引き継ぎは、実行していない。
- **通知**: 死活監視は失敗の状態を判定するだけで、通知の宛先は設定していない。

## 8. ライセンス

Dify の上流のファイル(導入時に取得)と、それを手直しした `front/dify/local/ssrf_proxy/` の 3 ファイルは、Dify のライセンスに従う(`front/dify/README.md`)。
