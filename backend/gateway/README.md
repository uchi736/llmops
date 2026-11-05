# backend/gateway — LiteLLM ゲートウェイ

## 1. 目的と位置づけ

この層は、生成 AI 基盤の共通の層(backend)のうち「ゲートウェイ」を担う。基盤の運用者が 1 式だけ運用し、利用部門ごとに立てる複数のフロント(Dify・Langfuse・最適化ジョブ)が共同で使う。

- **論理名による切り離し**: 利用側は `llm-std` などの論理名だけを知り、上流の vLLM の所在・モデル名は知らない。上流を替えても利用側は変更不要である。
- **仮想キーとチーム**: フロント(部署)ごとにチームを作り、用途別の仮想キーで「使える論理名」「上限(rpm/tpm)」「利用記録の属性(caller / dept)」を分ける。フロントにマスターキーは渡さない。
- **利用記録**: 既定の「本文をフロントに残す方式」では、本文(入力・出力)はフロントの Langfuse に残し、この層にはトークン数・所要時間・キー・チーム・タグ(部署の属性)だけを LiteLLM 自身の DB に残す。

LiteLLM の DB は、この層専用の postgres(`litellm-db`)に置く。Langfuse はフロント側にあるため、Langfuse の postgres とは共用しない。

## 2. 索引(いつ・何をするか)

| いつ | 作業 | 節 |
|---|---|---|
| 初めて導入する時 | .env を作る → 起動 → 確認 → キーを発行 | 5.1〜5.4 |
| フロントを 1 つ増やす時 | キーを発行(フロント名を変えて実行) | 5.4 |
| フロントをつなぐ時 | 同じ機体/別の機体の接続方法を選ぶ | 5.5 |
| 上流のモデル・URL を替える時(champion の切替を含む) | .env の `SERVE_*` を変えて作り直す | 5.6 |
| 記録の方針を「中央の Langfuse に送る方式」に替える時 | `LITELLM_CONFIG` を切り替える | 5.7 |
| 停止・再開する時 | stop / up | 5.8 |
| バックアップを取る時 | DB を pg_dump | 5.9 |
| キーが漏れた・期限が近い・値を失くした時 | キーの作り直し | 5.10 |
| 動かない時 | 症状 → 原因 → 対処 | 7 |

## 3. 構成

### 3.1 サービス

| サービス | 役割 | イメージ(既定) | 網 | ホスト公開 | mem_limit(既定) |
|---|---|---|---|---|---|
| litellm | 論理名の振り分け・仮想キー・上限・利用記録・管理画面 | LiteLLM proxy 1.92.0(digest 固定) | backend(別名 `litellm`)+ 層の内部網 | `${BIND_ADDR:-127.0.0.1}:${LITELLM_PORT:-4000}` | `LITELLM_MEM_LIMIT=2g` |
| litellm-redis | 上限(rpm/tpm)の計数専用。応答キャッシュには使わない。永続化しない | redis 7.4.8 | 層の内部網のみ | なし | `LITELLM_REDIS_MEM_LIMIT=512m` |
| litellm-db | 仮想キー・チーム・利用記録 | postgres 16.13 | 層の内部網のみ | なし | `LITELLM_DB_MEM_LIMIT=1g` |

データは名前付きボリューム `<GATEWAY_PROJECT_NAME>_gateway-db`(既定 `llmops-gateway_gateway-db`)に置く。Redis は保存しない(再起動で計数が 0 に戻るだけで、害はない)。

### 3.2 網

```
 [フロント a の網 llmops-front-a]          [backend の網 llmops-backend(外部網・scripts/net.sh が作る)]
   dify-plugin-daemon ──(a)同じ機体: compose.backend-net.yaml で backend 網にも参加────────────┐
   jobs / langfuse-web / langfuse-worker                                                       │
                                                                                               ▼
   (b)別の機体: http://<backend の機体>:4000 ─────────────────────────────▶ litellm(別名 litellm:4000)
                                                                              │        │
                                                     vllm-chat / vllm-embed / vllm-rerank / vllm-judge :8000
                                                                              │
                                   [層の内部網 gateway-internal(internal: true)]
                                        litellm-db:5432   litellm-redis:6379
```

- フロントからの宛先は、同じ機体なら `GATEWAY_URL=http://litellm:4000`、別の機体なら `GATEWAY_URL=http://<backend の機体>:<LITELLM_PORT>`(この時だけ `BIND_ADDR` を開く。5.5)。
- OpenAI 互換の基底 URL は `<GATEWAY_URL>/v1` である。

### 3.3 ファイル

| ファイル | 中身 |
|---|---|
| `compose.yaml` | 3 サービスの定義 |
| `compose.trace-net.yaml` | 中央の Langfuse に送る方式で、その Langfuse が同じ機体のフロント網にある時だけ重ねる |
| `.env.example` | 環境変数のひな形(秘密は `CHANGE_ME`) |
| `config/models.yaml` | 論理名 → 上流の対応表(正本。下の 2 つが include で読む) |
| `config/litellm.yaml` | 本文をフロントに残す方式(既定)の設定。Langfuse へ送らない |
| `config/litellm.trace.yaml` | 中央の Langfuse に送る方式の設定。`langfuse_otel` で中央の Langfuse へ送る |
| `config/custom_callbacks.py` | 論理名を trace_name に記名するフック |
| `scripts/bootstrap-keys.sh` | フロント 1 つ分のチームと仮想キーを作る(冪等) |

### 3.4 論理名

| 論理名 | 用途 | 既定の上流 | 差し替える変数(.env) | tags |
|---|---|---|---|---|
| `llm-std` | 汎用・標準の枠(本番の利用者トラフィック) | `http://vllm-chat:8000/v1`・`google/gemma-4-26B-A4B-it` | `SERVE_CHAT_URL` / `SERVE_CHAT_MODEL` | prod |
| `llm-std-stg` | 検証用。評価用アプリの経路。候補モデルを試す時に向け先を替える | 空なら `llm-std` と同じ | `SERVE_STG_URL` / `SERVE_STG_MODEL` | stg |
| `sys-judge` | 判定役(LLM による採点) | 空なら `llm-std` と同じ | `SERVE_JUDGE_URL` / `SERVE_JUDGE_MODEL` | sys |
| `sys-embed-ruri` | 埋め込み(ruri-v3) | `http://vllm-embed:8000/v1`・`cl-nagoya/ruri-v3-310m` | `SERVE_EMBED_URL` / `SERVE_EMBED_MODEL` | sys |
| `sys-rerank` | リランカー(ruri-v3-reranker)。呼び方は `POST /v1/rerank` | `http://vllm-rerank:8000/v1`・`cl-nagoya/ruri-v3-reranker-310m` | `SERVE_RERANK_URL` / `SERVE_RERANK_MODEL` | sys |

- 命名規則: 論理名 = モデルカタログの「提供枠」。部署・アプリ共通で少数に固定し、モデル名・版番号は入れない。ステージ接尾辞は `-stg` のみ。ユースケースの分類はゲートウェイでは持たず、フロントの Langfuse のプロジェクト分割が担う。
- リランカーも論理名 `sys-rerank` としてゲートウェイ経由で提供する。利用側は vLLM を直接呼ばずに済む。
- モデル名は vLLM の served model name(`/v1/models` の id)と一致させる。接頭辞(`openai/`、リランクは `hosted_vllm/`)は compose が付ける。

### 3.5 外部通信

**導入時のみ外部通信**: イメージの取得(`ghcr.io` の LiteLLM、Docker Hub の redis・postgres)。オフラインの機体へは、取得済みのイメージを `docker save` / `docker load` で運ぶ。

**実行時は社外へ通信しない**ように、compose で次を設定している。外さないこと。

| 設定 | 止めるもの |
|---|---|
| `LITELLM_LOCAL_MODEL_COST_MAP=True` | 起動時に GitHub から料金表を取りに行く処理(同梱版を使う) |
| `LITELLM_LOCAL_ANTHROPIC_BETA_HEADERS=True` / `LITELLM_LOCAL_BLOG_POSTS=True` / `LITELLM_LOCAL_POLICY_TEMPLATES=True` | 同梱の表・管理画面のお知らせ・ガードレールのひな形の取得 |
| `CHECKPOINT_DISABLE=1` / `PRISMA_HIDE_UPDATE_MESSAGE=1` | DB 移行ツール(Prisma)の起動時の利用統計送信と更新確認 |
| `OPENAI_BASE_URL=http://127.0.0.1:9/v1` | 安全網。`api_base` が空の経路が既定の社外 URL(OpenAI)へ出ないよう、到達不能な宛先にしておく |
| `LANGFUSE_HOST` に社内の既定値 | 中央の Langfuse に送る方式で宛先が空の時に社外の Langfuse Cloud を向くのを防ぐ |

LiteLLM 1.92.0 の `--telemetry` は値を受け取るだけで送信処理が無い(ソースで確認済み)ため、指定していない。

## 4. 前提

- backend の共有網が作られていること(`scripts/net.sh`。この層は網を作らない)。
- 上流の vLLM(backend/serve)が backend 網で別名 `vllm-chat` / `vllm-embed` / `vllm-rerank`(判定役を別に立てるなら `vllm-judge`)を持つこと。上流が止まっていても、ゲートウェイ自体は起動する(その論理名の呼び出しだけが失敗する)。
- 動作確認済みの組み合わせは arm64(統合メモリの機体)である。x86_64(独立 GPU の機体)向けにも、固定した digest が x86_64 版を含むことは確かめてある(起動は未確認)。版を替えた時は導入時に確かめる(6.6)。

## 5. 手順

以下はすべてパッケージのルートで実行する。compose の指定は毎回同じなので、次の別名を作っておくと誤りが減る。

```bash
GW="docker compose --env-file backend/gateway/.env -f backend/gateway/compose.yaml"
```

### 5.1 .env を作る(初回だけ)

- **いつ**: 初めて導入する時。
- **守るもの**: 秘密の値を画面・チャット・資料に出さない。`LITELLM_SALT_KEY` は一度決めたら変えない。
- **どうやって**:

```bash
cp backend/gateway/.env.example backend/gateway/.env
chmod 600 backend/gateway/.env
scripts/gen-env.sh gateway    # この層の .env だけを対象に、CHANGE_ME を乱数に置き換える
grep -v '^[[:space:]]*#' backend/gateway/.env | grep -c CHANGE_ME   # 0 になっていること(コメント行は数えない)
grep -q '^LITELLM_MASTER_KEY=sk-' backend/gateway/.env && echo "マスターキーの形式 OK"
$GW config -q && echo "compose の記述 OK"
```

既存の環境のデータを引き継ぐ時は、`LITELLM_SALT_KEY` を引き継ぎ元と同じ値にする(migrate の手順に従う)。マスターキーは新しくしてよい(仮想キーの照合はマスターキーに依存しない)。

### 5.2 起動

- **いつ**: 導入時、停止後の再開時、設定を変えた後。
- **守るもの**: litellm-db・litellm-redis が healthy になってから litellm が立つ(depends_on で待つ)。初回は DB の移行で 1〜2 分かかる。
- **どうやって**:

```bash
$GW pull          # 導入時のみ外部通信
$GW up -d
$GW ps            # 3 つとも healthy になるまで待つ(litellm は最大 3 分)
```

### 5.3 確認

```bash
# 生きているか(認証不要)
curl -sS http://127.0.0.1:4000/health/liveliness          # → "I'm alive!"
# DB につながっているか(認証不要)
curl -sS http://127.0.0.1:4000/health/readiness           # → {"status":"healthy","db":"connected"}

# 以降はマスターキーを画面に出さずにヘッダで渡す(bash のプロセス置換)
gw_master() { printf 'Authorization: Bearer %s\n' "$(sed -n 's/^LITELLM_MASTER_KEY=//p' backend/gateway/.env)"; }
# 計数用 Redis につながっているか
curl -sS -H @<(gw_master) http://127.0.0.1:4000/cache/ping   # → "status":"healthy" と redis の記載
# 論理名が 5 つあるか
curl -sS -H @<(gw_master) http://127.0.0.1:4000/v1/models | python3 -m json.tool | grep '"id"'
# 社外への取得を試みていないか(何も出なければよい)
$GW logs litellm | grep -iE 'Failed to fetch remote|raw.githubusercontent|checkpoint.prisma'
```

### 5.4 キーの発行(フロント 1 つ分)

- **いつ**: 起動を確かめた直後。フロントを増やす時はフロント名を変えて実行する。
- **なぜ**: フロントにマスターキーを渡さず、用途別のキーで権限と記録の属性を分けるため。
- **守るもの**: キーの値は出力ファイル(権限 600)にだけ書かれ、画面には出ない。何度実行しても同じ結果になる(既にあるものは作らない)。
- **どうやって**:

```bash
backend/gateway/scripts/bootstrap-keys.sh front-a
# → backend/gateway/secrets/front-a.keys.env(git には入らない)
```

作られるもの(既定):

| 名前 | 使い道 | 使える論理名 | tags(metadata) | 上限 |
|---|---|---|---|---|
| チーム `front-a` | フロント単位のまとまり | 下の和集合 | metadata に front / dept | なし(`TEAM_RPM_LIMIT` 等で指定可) |
| キー `front-a-jobs` → `GATEWAY_API_KEY_JOBS` | 最適化ジョブ・オフライン評価・grounding 採点 | llm-std, llm-std-stg, sys-judge, sys-embed-ruri, sys-rerank | caller:bench, dept:front-a | なし |
| キー `front-a-dify` → `GATEWAY_API_KEY_DIFY` | Dify の本番アプリ(モデルプロバイダの資格情報) | llm-std, sys-embed-ruri, sys-rerank | caller:dify, dept:front-a | rpm 120 / tpm 200000 |
| キー `front-a-dify-eval` → `GATEWAY_API_KEY_DIFY_EVAL` | Dify の評価用アプリ | llm-std-stg, sys-embed-ruri, sys-rerank | caller:bench, dept:front-a | なし |

- キーの有効期間は既定 90 日(`KEY_DURATION`、`none` で無期限)。期限が来ると 401 になるので、5.10 の手順で事前に作り直す。
- キーは `allowed_routes=["openai_routes"]` 付きで作る(会話・埋め込み・リランク・`/models` だけを通し、`/vllm/` などの素通し経路を閉じる)。
- 部署の属性を変える時は `DEPT=xx`、種類を絞る時は `KEYS="jobs dify"`。その他は `--help` を参照。
- 出力ファイルの値を、フロントの `.env`(ジョブ)・Dify の画面(モデルプロバイダの資格情報)へ写す。写す時も画面に出さない(`sed -n` で取り出してファイル間で渡す)。

キーが効くかの確認:

```bash
gw_key() { printf 'Authorization: Bearer %s\n' "$(sed -n "s/^$1=//p" backend/gateway/secrets/front-a.keys.env)"; }
curl -sS -H @<(gw_key GATEWAY_API_KEY_JOBS) http://127.0.0.1:4000/v1/models | grep -o '"id":"[^"]*"'   # 5 つ
curl -sS -H @<(gw_key GATEWAY_API_KEY_DIFY) http://127.0.0.1:4000/v1/models | grep -o '"id":"[^"]*"'   # 3 つ
# 会話・埋め込み・リランク(上流の vLLM が動いている時)
curl -sS -H @<(gw_key GATEWAY_API_KEY_JOBS) -H 'Content-Type: application/json' http://127.0.0.1:4000/v1/chat/completions \
  -d '{"model":"llm-std","messages":[{"role":"user","content":"1+1は?"}],"max_tokens":16}'
curl -sS -H @<(gw_key GATEWAY_API_KEY_JOBS) -H 'Content-Type: application/json' http://127.0.0.1:4000/v1/embeddings \
  -d '{"model":"sys-embed-ruri","input":["検索クエリ: 設備の点検周期"]}' | head -c 200; echo
curl -sS -H @<(gw_key GATEWAY_API_KEY_JOBS) -H 'Content-Type: application/json' http://127.0.0.1:4000/v1/rerank \
  -d '{"model":"sys-rerank","query":"点検周期","documents":["設備は年1回点検する","昼食は12時"]}'
# 権限の外は拒否される(Dify のキーで sys-judge → 401 か 403)
curl -sS -o /dev/null -w '%{http_code}\n' -H @<(gw_key GATEWAY_API_KEY_DIFY) -H 'Content-Type: application/json' \
  http://127.0.0.1:4000/v1/chat/completions -d '{"model":"sys-judge","messages":[{"role":"user","content":"x"}]}'
```

### 5.5 フロントからの接続

| 置き方 | フロント側の設定 | この層の設定 |
|---|---|---|
| (a) 同じ機体 | フロントの `compose.backend-net.yaml` を重ね、該当サービスを backend 網に参加させる。`GATEWAY_URL=http://litellm:4000` | 変更なし(`BIND_ADDR=127.0.0.1` のまま) |
| (b) 別の機体 | 重ね合わせは使わない。`GATEWAY_URL=http://<backend の機体>:<LITELLM_PORT>` | `.env` の `BIND_ADDR` をフロントから届くアドレスにして作り直す(5.6 と同じ手順) |

- (b) では管理画面(`/ui`)と管理 API も同じポートで LAN に出る。管理画面を LAN に出したくない時は `LITELLM_DISABLE_ADMIN_UI=True`(管理 API はマスターキーで引き続き使える)。到達元はファイアウォールで限る。
- Dify の「OpenAI 互換」プロバイダに登録する時の基底 URL は `<GATEWAY_URL>/v1`、資格情報は `GATEWAY_API_KEY_DIFY`。

### 5.6 上流の切替(champion の切替を含む)

- **いつ**: 上流のモデル・URL を替える時、候補モデルを `llm-std-stg` で試す時、試験で同じ機体の別の vLLM を使う時。
- **守るもの**: 利用側(フロント)は変更しない。切替中は数秒〜数十秒、ゲートウェイが応答しない。
- **どうやって**: `.env` の `SERVE_*` を書き換えて litellm だけ作り直す(`restart` では環境変数が変わらない)。

```bash
# 例: 候補モデルを llm-std-stg で試す
#   SERVE_STG_URL=http://vllm-judge:8000/v1
#   SERVE_STG_MODEL=<候補の served model name>
# 例: 試験で同じ機体の別の vLLM を上流にする
#   SERVE_CHAT_URL=http://host.docker.internal:8000/v1
$GW up -d litellm           # 変わった環境変数で作り直す
$GW exec litellm sh -c 'env | grep ^ROUTE_ | grep -v KEY'   # 反映の確認(鍵は表示しない)
```

台帳(backend/ledger)の `registry.py sync-litellm`(champion から config の AUTO-SYNC ブロックを書き換える機能)は、この層では使わない。config は環境変数を読む形にしてあるため、書き換えると環境変数での差し替えが効かなくなる。champion の切替は上の手順で `SERVE_CHAT_*` を変える。

### 5.7 記録の方針の切替

| | 本文をフロントに残す方式(既定) | 中央の Langfuse に送る方式 |
|---|---|---|
| 設定 | `LITELLM_CONFIG=litellm.yaml` | `LITELLM_CONFIG=litellm.trace.yaml` |
| 本文(入力・出力) | この層には残さない(フロントの Langfuse) | 中央の Langfuse に全通信を送る |
| この層の DB | トークン数・所要時間・キー・チーム・タグ | 同左(本文は入れない) |
| 必要な変数 | なし | `LANGFUSE_HOST` / `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` |

中央の Langfuse に送る方式への切替:

```bash
# .env を編集: LITELLM_CONFIG=litellm.trace.yaml、LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY(Langfuse の画面で発行)
# 中央の Langfuse が同じ機体のフロント網にある時(LANGFUSE_HOST=http://langfuse-web:3000 のまま):
$GW -f backend/gateway/compose.trace-net.yaml up -d litellm
# 別の機体にある時(LANGFUSE_HOST=http://<機体>:<ポート> に変更):
$GW up -d litellm
```

`scripts/stack.sh` で起動する時は、中央の Langfuse が同じ機体のフロント網にあるなら `.env` に `GATEWAY_TRACE_NET=1` を書き、`scripts/stack.sh up gateway` で作り直す(重ね合わせを `scripts/stack.sh` が付ける)。

- `success_callback` と `failure_callback` の両方に `langfuse_otel` を入れてある(上限超過などで止めた要求も残す)。
- 中央の Langfuse の別名 `langfuse-web` が複数のフロント網・backend 網に重なって存在すると、名前の解決先が一意にならない。その場合は `LANGFUSE_HOST` を一意な宛先(機体名とポート)にする。

### 5.8 停止・再開

```bash
$GW stop           # 止める(データは残る)
$GW up -d          # 再開
$GW down           # コンテナと内部網を消す(ボリュームは残る)。-v は付けない(DB が消える)
```

### 5.9 バックアップと戻し

- **いつ**: 定期(毎日など)と、版上げ・移行の前。
- **守るもの**: 仮想キー・チーム・利用記録。`LITELLM_SALT_KEY` と対で保管する(片方だけでは戻せない)。
- **なぜパッケージの外に置くか**: 退避ファイルには仮想キーのハッシュ・暗号化された資格情報・利用記録が入る。パッケージの中に置くと git の管理対象に紛れ込むおそれがあり、既定の umask では他の利用者も読める。
- **どうやって**: `BACKUP_DIR` にパッケージの外の退避先を指定してから実行する。退避先は権限 700 で作り、ファイルは umask 077(権限 600)で書く。

```bash
B="${BACKUP_DIR:?退避先を BACKUP_DIR に指定する(パッケージの外)}"
install -d -m 700 "$B"
(umask 077; $GW exec -T litellm-db sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$B/gateway-db-$(date +%Y%m%d).dump")
# 戻す(litellm を止めてから)
$GW stop litellm
$GW exec -T litellm-db sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists' < "$B/gateway-db-YYYYMMDD.dump"
$GW up -d litellm
```

### 5.10 キーの作り直し(ローテーション・紛失)

- **いつ**: 値が漏れた時、期限(既定 90 日)が近い時、出力ファイルを失くした時。
- **守るもの**: このゲートウェイの OSS 版では `/key/regenerate` が使えない。作り直すとキーの値が変わるため、利用側の差し替えが要る。
- **どうやって**:

```bash
# 出力ファイルに値が無い(または一致しない)キーだけを消して作り直す
RECREATE=1 backend/gateway/scripts/bootstrap-keys.sh front-a
# → 新しい値を利用側(フロントの .env・Dify の資格情報)へ写す
```

無停止で替えたい時は、別名で新しいキーを発行 → 利用側を差し替え → 利用記録で旧キーの呼び出しが 0 件になったのを確かめてから旧キーを `/key/delete`(または一時的に `/key/block`)する。

## 6. 注意

### 6.1 Redis なしだと tpm の上限が「毎分」でなく約 10 分の累積として効く

LiteLLM 1.92.0〜1.105.1 の `InMemoryCache.async_increment_pipeline` が計数の有効期間(60 秒)を落とすため、Redis を使わない構成ではトークンの計数が既定の 600 秒で作られる。検証では、上限の 28% の流量で 20 分間に 200 件中 84 件が拒否された。cache の `type: redis` にすると Lua で有効期間を正しく付ける経路に乗り、同じ試験で拒否 0 件になった。

- LiteLLM は cache の `type: redis` を指定した時だけ計数に Redis を使う。そのため config に `cache: true` を書く。
- 応答のキャッシュは使わない。`mode: default_off`(要求側が明示した時だけ有効)と `supported_call_types: []`(どの呼び出しも対象外)を併記して無効にしている。外さないこと。
- 確認: 呼び出しを流した後、計数キーの有効期間が 60 秒以下であること。

```bash
$GW exec litellm-redis sh -c 'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli --scan --pattern "*tokens*" | head -3 | while read k; do echo "$k $(REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli ttl "$k")"; done'
```

### 6.2 `LITELLM_SALT_KEY` は一度決めたら変えない

DB に保存する資格情報(画面から登録したモデルの鍵など)の暗号化に使う。変えると保存済みのデータが復号できなくなる。未設定だとマスターキーが代わりに使われ、マスターキーを替えた時に同じ障害が起きるため、必ず別に設定する。バックアップと対で保管する。

### 6.3 config の `metadata` は router が捨てる。焼き込めるのは `tags` だけ

`litellm_params.metadata` に書いた値はログ・利用記録に渡らない。config で焼き込めるのは `litellm_params.tags` だけ(router が要求に合流させる)。trace_name は `custom_callbacks.py` の pre-call フックで論理名を入れている(要求の metadata で名乗ればそちらを優先)。キーの tags(caller / dept)は、トップレベルの `tags` が有償機能のため `metadata.tags` に入れている。

### 6.4 ガードレールの mode などの変更は再起動まで効かない

DB に登録したガードレールの mode 変更は、PUT/PATCH が成功しても LiteLLM を作り直すまで反映されない(語句の変更は即時に効く)。config の変更も同じで、`$GW up -d litellm` で作り直すまで効かない。変更後は必ず作り直し、効いたことを要求を流して確かめる。

### 6.5 管理画面は既定で localhost 限定

管理画面(`/ui`)と管理 API は利用側と同じポート(4000)に出る。既定の `BIND_ADDR=127.0.0.1` では機体の外から届かない。別の機体から開く時は SSH のポート転送を使う。LAN に出すのは、別の機体のフロントから使うために `BIND_ADDR` を明示的に変えた時だけとし、その時は `LITELLM_DISABLE_ADMIN_UI=True` も検討する。

### 6.6 その他(ソースで確かめた挙動)

- **`os.environ/` が効く範囲**: `litellm_params` 直下の文字列(`model`・`api_base`・`api_key` など)と、`cache_params` のような辞書の中の文字列。リストの中の要素(`tags: ["os.environ/X"]` など)には効かない。tags を環境ごとに変える時は `models.yaml` を書き換える。
- **変数が空だと社外を向く**: `api_base` が空の `openai/` 経路は OpenAI の既定 URL を、中央の Langfuse に送る方式で `LANGFUSE_HOST` が空なら Langfuse Cloud を向く。`os.environ/` で参照した変数が無い時も空と同じになる。compose はどちらにも社内の既定値を入れ(`.env` で `SERVE_*_URL` を空にすると backend 網の別名に戻る。`SERVE_STG_*`・`SERVE_JUDGE_*` は空なら `llm-std` と同じ実体)、さらに `OPENAI_BASE_URL` を到達不能な宛先にしてある。
- **リランク**: `openai/` 接頭辞はリランクを扱えないため、`sys-rerank` だけ `hosted_vllm/` にしている。上流は `<api_base>/rerank`(`.../v1` なら `/v1/rerank`)。
- **マスターキーは `sk-` で始める**: LiteLLM の文書上の制約である。仮想キーの照合は `sk-` で始まる値だけを対象にしており、マスターキーも同じ形式にそろえる。`bootstrap-keys.sh` は形式が違うと警告を出す。
- **DB のパスワードは英数字のみ**: `DATABASE_URL` に埋め込むため、記号を含むと接続に失敗する。
- **イメージの固定**: LiteLLM は動作を確かめた版(1.92.0)の digest で固定している。上流のタグ名はイメージのラベル・中身から特定できなかった。redis・postgres は版のタグ + digest で固定している。digest は複数アーキテクチャの一覧(manifest list)を指す想定だが、x86_64 の機体では導入時に `docker buildx imagetools inspect <イメージ>` で `linux/amd64` を含むことを確かめる。含まない時は `.env` の `LITELLM_IMAGE` 等で版のタグを指定する。

## 7. よくある失敗(症状 → 原因 → 対処)

| 症状 | 原因 | 対処 |
|---|---|---|
| `up` で「network llmops-backend declared as external, but could not be found」 | backend の共有網が無い | `scripts/net.sh` を先に実行する |
| `config` / `up` で「LITELLM_MASTER_KEY を .env に設定する」等 | `.env` が無い・`--env-file` の指定漏れ | 5.1 で `.env` を作り、`--env-file backend/gateway/.env` を付ける |
| litellm が unhealthy のまま、ログに DB 接続エラー | `LITELLM_DB_PASSWORD` に記号がある / DB を作った後でパスワードを変えた | 英数字にする。既存ボリュームのパスワードは初回作成時の値のまま変わらないので、DB 側で `ALTER USER` するか、引き継ぐデータが無ければボリュームを作り直す |
| 管理 API で 401 | `.env` のマスターキーを替えたのに litellm を作り直していない / 値の写し間違い | `$GW up -d litellm` で作り直す。マスターキーは `sk-` 始まりにする(6.6) |
| ゲートウェイ経由の呼び出しが 500/502、ログに接続拒否 `127.0.0.1:9` | その論理名の `api_base` が空になり安全網に当たった(`models.yaml` の `os.environ/` の変数名の誤り、compose の `ROUTE_*` の削除など) | `$GW exec litellm sh -c 'env \| grep ^ROUTE_ \| grep -v KEY'` で変数を確かめ、`models.yaml` と compose の名前をそろえる |
| 呼び出しが 500、ログに `vllm-chat` などの名前解決失敗 | 上流の vLLM が止まっている / backend 網に別名が無い | backend/serve の状態を確かめる。試験なら `SERVE_CHAT_URL=http://host.docker.internal:<port>/v1` |
| 呼び出しが 404「model not found」(上流から) | `SERVE_*_MODEL` が vLLM の served model name と違う | 上流の `/v1/models` の id に合わせる |
| 長く流すと 429(tokens)が出続け、1 分待っても戻らない | Redis に計数が乗っていない(6.1) | `/cache/ping` で redis を確かめる。config の `cache_params` を消していないか確かめる |
| ガードレール・config を変えたのに効かない | 再起動まで反映されない(6.4) | `$GW up -d litellm` で作り直す |
| `bootstrap-keys.sh` が「LiteLLM に既にあるが、出力ファイルの値が無い」 | 出力ファイルを失くした・別の場所に出した | 正しい出力ファイルを第 2 引数で指定する。失くしたなら `RECREATE=1`(5.10) |
| `bootstrap-keys.sh` が「litellm が起動していない」 | 起動前 / 別の `.env` で起動した | 5.2 で起動。別の `.env` なら `ENV_FILE=` で同じものを指定する |
| フロントから 401(キーは正しいはず) | キーの期限切れ(既定 90 日)/ 遮断中 | `bootstrap-keys.sh` を再実行すると状態(期限・遮断)を表示する。期限切れなら 5.10 |
| 中央の Langfuse に送る方式で Langfuse に何も届かない | 鍵が空(送信先が決まらず標準出力に出るだけ)/ `LANGFUSE_HOST` に届かない | `.env` の `LANGFUSE_*` と網(5.7)を確かめる |
| 社内プロキシの環境で上流に届かない | Docker のクライアント設定がコンテナに `HTTP_PROXY` を入れている | `NO_PROXY` に `vllm-chat,vllm-embed,vllm-rerank,vllm-judge,litellm-db,litellm-redis,langfuse-web,localhost,127.0.0.1` を入れる |
