# front/dify — Dify 1.17.1(利用部門ごとのフロント)

## 1. この層の役割

- 利用部門ごとに 1 式立てるフロントのうち、アプリの作成・実行を担う Dify 1.17.1 である。
- モデルは backend のゲートウェイ(LiteLLM)を OpenAI 互換のモデル提供元として登録して使う。
  Dify 自身は GPU を使わない。
- 同じフロントの Langfuse(トレースの送り先)と jobs(オフライン評価・最適化。Dify の API を呼ぶ)とは、
  フロント網 `${FRONT_NET}` で名前解決する。

## 2. 構成の方針と、ファイルの役割

リポジトリには自作のファイルだけを置き、上流(Dify 公式の `docker/` 一式)は `./fetch-upstream.sh` で公式から取得する。改造は重ね合わせのファイルと `local/` に集め、上流のファイルは変更しない。
上流の版を上げる時に、取得する版を替えて差分を見直すだけで済むようにするためである。取得した上流のファイルは `.gitignore` で git の対象外になる。

| ファイル | 由来 | 役割 |
|---|---|---|
| `docker-compose.yaml`・`.env.example`・`envs/`・`nginx/`・`ssrf_proxy/`・`volumes/`(雛形)ほか | 上流 1.17.1(`fetch-upstream.sh` で取得) | 変更しない。`README.upstream.md` は上流の README を改名した物 |
| `fetch-upstream.sh` | この層 | 公式から上流を取得する。版を固定し、`docker-compose.yaml` と `.env.example` の sha256 で取り違えを検出する |
| `compose.override.yaml` | この層 | 常に重ねる。mem_limit、像の固定、公開先の限定、名前付きボリューム、内部網、フロント網 |
| `compose.backend-net.yaml` | この層 | backend が同じ機体の時だけ重ねる。plugin_daemon を backend 網に参加させる |
| `compose.plugin-debug.yaml` | この層 | 自作プラグインを試す時だけ重ねる。リモートデバッグ口を開ける |
| `local/ssrf_proxy/*.conf.template` | この層 | squid の設定の改造版(時間切れの延長、ssrf_proxy と agent_ssrf_proxy の社外宛ての遮断) |
| `env.local.example` | この層 | 機体・フロントごとに決める値の雛形と、既定から変えた設定の理由 |
| `make-env.sh` | この層 | `.env.example` + `env.local` から `.env` を作り、既知の既定値の秘密を乱数に置き換える |

`compose.override.yaml` で変えていること:

1. すべてのサービスに `mem_limit`(`DIFY_MEM_*` で変更可)。統合メモリの機体では CPU だけのコンテナでも上限なしは機体ごと落ちる事故の元になる。
2. 上流が `latest`・タグなしにしている像(busybox・ubuntu/squid・nginx)と、浮動タグの postgres・redis を、動作を確かめた版 + digest で固定する。
3. ホストへの公開を `${BIND_ADDR:-127.0.0.1}` に限る。plugin_daemon のリモートデバッグ口(5003)は既定で閉じる。
4. データを名前付きボリューム `dify_app_storage`・`dify_db_data`・`dify_redis_data`・`dify_plugin_storage`・`dify_weaviate_data` に置く。実際の名前は `<COMPOSE_PROJECT_NAME>_dify_db_data` のようになり、フロントごとに分かれる。
5. PostgreSQL・Redis・Weaviate を内部網 `dify_data`(internal: true)だけに置く。他の層からも社外からも届かない。
6. フロント網に次の別名で参加させる。

| サービス | フロント網での別名 | 使う者 |
|---|---|---|
| api | `dify-api` | jobs(`http://dify-api:5001/v1` のアプリ API、`/console/api`) |
| worker | `dify-worker` | (Langfuse へのトレース送信元) |
| worker_beat | `dify-worker-beat` | — |
| plugin_daemon | `dify-plugin-daemon` | — |
| nginx | `dify-nginx` | 画面・API を nginx 経由で呼ぶ時(`http://dify-nginx/v1`) |
| ssrf_proxy | (別名なし) | フロント網に置いたカスタムツールをプロキシ経由で呼ぶため |

7. squid の設定 3 つを `local/ssrf_proxy/` の改造版に差し替える。ssrf_proxy と agent_ssrf_proxy は社外宛てを拒否する(「3. 前提」の「実行時の外向き通信」)。
8. すべてのサービスにログの回転を付ける(json-file、`LOG_MAX_SIZE`・`LOG_MAX_FILE`、既定 50m × 5。backend/gateway と同じ)。
   Docker の既定は上限なしで増え、常駐するとディスクを埋めるためである。

## 3. 前提

- Docker Engine と Docker Compose v2.24.4 以上(重ね合わせで `!override`・`!reset` を使う)。
- 共有網がある。無ければパッケージの `scripts/net.sh` で作る(`FRONT_NET=llmops-front-b scripts/net.sh` のようにフロントごと)。
- 対応する機体: arm64(統合メモリの機体)、x86_64(独立 GPU の機体)。像はどちらもマルチアーキで、digest は複数アーキの索引を指す。

### 導入時のみ外部通信

実行時は社外へ通信しない構成にしてある(更新確認・マーケットプレイス・テレメトリを切り、SSRF プロキシで社外宛てを拒否している)。
ただし、プロキシを通らない通信もあるので、遮断の保証には機体のファイアウォールが要る(下の「実行時の外向き通信」)。
次の物は導入時だけ社外から取得する。閉じた環境では、接続できる機体で取得して `docker save`/`docker load` で持ち込む。

- コンテナの像: `langgenius/dify-api:1.17.1`・`langgenius/dify-web:1.17.1`・`langgenius/dify-sandbox:0.2.15`・`langgenius/dify-plugin-daemon:0.6.10-local`・`langgenius/dify-agent-backend:1.17.1`・`langgenius/dify-agent-local-sandbox:1.17.1`・`cr.weaviate.io/semitechnologies/weaviate:1.39.2`、および `compose.override.yaml` で固定した busybox・ubuntu/squid・nginx・postgres・redis。
  一覧は `docker compose config --images` で出る。
- プラグインの `.difypkg` と、その Python 依存(「6. プラグイン」)。

### 実行時の外向き通信

- HTTP リクエストのノード、コードノード(sandbox)、カスタムツール、外部ナレッジ、URL からのファイル取得は、SSRF プロキシ(ssrf_proxy)を通る。
  新 Agent のサンドボックスは agent_ssrf_proxy を通る。
- 上流の ssrf_proxy は、社外の公開アドレスと `marketplace.dify.ai` への通信を通す設定である。この層では
  `local/ssrf_proxy/squid.conf.template` に差し替え、社外宛てを拒否している(agent_ssrf_proxy は `squid-agent.conf.template` で同じく拒否)。
- 社内の宛先は `env.local` の `SSRF_PROXY_ALLOW_PRIVATE_DOMAINS`(ホスト名)で許可する。社外のアドレスにある社内の宛先も同じ変数で許可する。
- **プロキシの遮断は、プロキシを通る通信にしか効かない。** api・worker・worker_beat・plugin_daemon は internal でない網(default とフロント網)にいるので、
  プロキシを通さずに直接外へも出られる(plugin_daemon の中で動くプラグインの通信もこれに当たる)。
  社外への遮断を保証するには、機体の外向き通信をファイアウォールで止める(社内の宛先と、導入時の取得先だけを許す)。

## 4. 初回の起動

いつ: 新しいフロントを立てる時。なぜ: `.env` の秘密を上流の既定値のまま使わないため、必ず make-env.sh を通す。

```bash
cd front/dify
./fetch-upstream.sh         # 上流を取得する(導入時のみ外部通信。持ち込んだ tar.gz なら --from <パス>)
install -m 600 env.local.example env.local
vi env.local                 # COMPOSE_PROJECT_NAME・FRONT_NET・EXPOSE_NGINX_PORT・COMPOSE_FILE 等を決める
./make-env.sh                # .env を作る(権限 600。秘密の値は画面に出さない)
FRONT_NET=llmops-front-a ../../scripts/net.sh    # 共有網が無ければ作る
docker compose config -q     # 重ね合わせが通るか(COMPOSE_FILE は .env から読まれる)
docker compose pull          # 導入時のみ外部通信
docker compose up -d
```

`COMPOSE_FILE` を `.env` に入れているので、`docker compose` だけで正しい重ね合わせになる。
明示する場合は次と同じである。

```bash
# backend が同じ機体
docker compose -f docker-compose.yaml -f compose.override.yaml -f compose.backend-net.yaml up -d
# backend が別の機体
docker compose -f docker-compose.yaml -f compose.override.yaml up -d
```

起動後の確認:

```bash
docker compose ps -a                                       # 15 個が Up。init_permissions は Exited (0) で正常
docker compose exec api curl -fsS http://localhost:5001/health
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:${EXPOSE_NGINX_PORT:-80}/install   # 200
docker compose exec api getent hosts langfuse-web          # フロント網で Langfuse が引ける(Langfuse を立てた後)
docker compose exec plugin_daemon curl -fsS "$(grep '^GATEWAY_URL=' .env | cut -d= -f2)/health/liveliness"   # LiteLLM に届く
docker compose exec api curl -s -o /dev/null -w '%{http_code}\n' -x http://ssrf_proxy:3128 http://example.com/   # 403(SSRF プロキシが社外宛てを拒否する)
```

管理者の登録: ブラウザで `http://<機体>:<EXPOSE_NGINX_PORT>/install` を開く。
最初に初期化パスワード(`.env` の `INIT_PASSWORD`。自分の端末で `.env` を開いて見る)を求められ、その後に管理者を作る。

## 5. backend への届け方とモデル提供元の登録

### 届け方

Dify 1.x では、モデルの呼び出し(チャット・埋め込み・リランク・資格情報の確認)はすべて plugin_daemon の中のプラグインが行う。
api・worker は LiteLLM を直接呼ばない。したがって backend に届く必要があるのは plugin_daemon だけである。

| 置き方 | 重ね合わせ | 登録する URL |
|---|---|---|
| (a) backend が同じ機体 | `compose.backend-net.yaml` を重ねる(plugin_daemon が backend 網に参加) | `http://litellm:4000/v1` |
| (b) backend が別の機体 | 重ねない(plugin_daemon は default 網から機体の外へ出られる) | `http://<backend の機体>:4000/v1` |

注意: api・worker は backend 網に参加させない。compose は参加させた網すべてにサービス名(`api`・`plugin_daemon` 等)を登録するため、
同じ機体の複数のフロントが backend 網を共有すると、Dify の内部の呼び出し(`http://plugin_daemon:5002`、`http://api:5001`)が
別のフロントへ届くおそれがある。

### LiteLLM を OpenAI 互換のモデル提供元として登録する

いつ: 管理者を作った直後と、ゲートウェイに論理名を足した時。

1. プラグイン `langgenius/openai_api_compatible` を入れる(「6. プラグイン」)。
2. backend/gateway でこのフロント用の仮想キーを発行してもらう(フロントごとのチーム。マスターキーは使わない)。
3. 右上のアカウント → 設定 → モデルプロバイダー → OpenAI-API-compatible → 「モデルを追加」。

| 項目 | 値 |
|---|---|
| モデルの種類 | LLM / Text Embedding / Rerank のいずれか |
| モデル名 | LiteLLM の論理名(backend/gateway の config の `model_name`。例 `llm-std`) |
| API キー | 2. の仮想キー |
| API エンドポイント URL | 上の表の URL(末尾は `/v1`) |
| 補完モード | チャット |
| コンテキスト長・最大トークン | ゲートウェイの先のモデルに合わせる |
| Function calling / Vision | 先のモデルが対応している時だけ有効にする |

4. 保存すると plugin_daemon から LiteLLM へ確認の要求が出る。失敗したら「8. よくある失敗」の「モデルを追加できない」。
5. 設定 → モデルプロバイダー → システムモデル設定で、既定の推論・埋め込み・リランクのモデルを選ぶ。

埋め込み・リランクもゲートウェイの論理名で登録するのが基本である。ゲートウェイに無い場合は、(a) の置き方なら
`http://vllm-embed:<port>/v1`・`http://vllm-rerank:<port>/v1` に直接登録できる(port は backend/serve の README)。

### Langfuse へのトレース

アプリ → 監視 → トレースの設定 → Langfuse。ホストは `http://langfuse-web:3000`、公開鍵・秘密鍵は同じフロントの Langfuse で作ったプロジェクトの物。

## 6. プラグイン

### 必要なプラグイン

| プラグイン | 用途 | 要否 |
|---|---|---|
| langgenius/openai_api_compatible | OpenAI 互換のモデル提供元。LiteLLM の論理名の登録に使う | 必須 |
| langgenius/dify_extractor・langgenius/general_chunker など公式の文書処理 | ナレッジの文書の抽出・分割 | 用途に応じて |

Web の取り込み・Web 検索のプラグイン(firecrawl・tavily など)は社外のサービスを呼ぶので、オンプレミスでは入れない。第三者製のプラグインは、導入前に「プラグインの権限」の節の審査を行う。

### オフラインでの導入(導入時のみ外部通信)

なぜ: 実行時に社外へ出ないので、マーケットプレイスから直接は入れられない(`MARKETPLACE_ENABLED=false`)。
またプラグインは導入時に Python の依存を PyPI から取るので、依存も一緒に持ち込む必要がある。

1. 接続できる機体で `.difypkg` を取得する(マーケットプレイスの各プラグインのページ、または
   `https://marketplace.dify.ai/api/v1/plugins/<作者>/<名前>/<版>/download`)。
2. 依存を同梱して再梱包する。上流の道具 `langgenius/dify-plugin-repackaging` を使い、
   **導入先の機体のアーキに合わせて** プラットフォームを指定する(arm64 は `manylinux2014_aarch64`、x86_64 は `manylinux2014_x86_64`)。
   できる物は `<名前>-offline.difypkg`。手順の詳細は道具の README に従う。
   社内に PyPI のミラーがあれば、再梱包せずに `env.local` の `PIP_MIRROR_URL` を指定してもよい。
3. 画面のプラグイン → プラグインをインストール → ローカルパッケージファイル で `.difypkg` を選ぶ。
4. 大きな `.difypkg` のため `PLUGIN_MAX_PACKAGE_SIZE`(500MB)と `NGINX_CLIENT_MAX_BODY_SIZE`(500M)を広げてある。

### 署名の検証

再梱包した `.difypkg` は公式の署名が外れるので、既定では `FORCE_VERIFYING_SIGNATURE=false`・`ENFORCE_LANGGENIUS_PLUGIN_SIGNATURES=false` にしてある。
厳しくする時は、自前の鍵で署名して検証させる(上流の文書「サードパーティ署名の検証」)。
鍵の組を作って `.difypkg` に署名し、公開鍵を plugin_daemon のボリューム(`/app/storage` の下)に置いて、
`env.local` に `THIRD_PARTY_SIGNATURE_VERIFICATION_ENABLED=true`・`THIRD_PARTY_SIGNATURE_VERIFICATION_PUBLIC_KEYS=<コンテナ内のパス>`・
`FORCE_VERIFYING_SIGNATURE=true` を書き、`./make-env.sh --update` の後に plugin_daemon を作り直す。

### プラグインの権限(導入前の審査)

プラグインは plugin_daemon の中で root として動き、daemon の環境変数(Dify 本体の DB パスワード・Redis のパスワード・
`SECRET_KEY`・Weaviate の鍵 等)をそのまま受け取る。隔離はなく、網の上で届く所へはどこへでも届く。
第三者製(上の表の「第三者」)を入れる前に中身を審査する。導入・デバッグの権限は、プラグインの画面の権限設定で管理者だけに絞る(上流の既定は全員)。

## 7. 日常の操作

| いつ | なぜ | どうやって |
|---|---|---|
| 止める | 保守・機体の停止 | `docker compose stop`(データは名前付きボリュームに残る) |
| 消して作り直す | 設定の大きな変更 | `docker compose down` → `docker compose up -d`。**`down -v` はデータを消す** |
| env.local を直した | 設定の反映 | `./make-env.sh --update`(秘密は引き継ぐ)→ `docker compose up -d`(変わったサービスだけ作り直される)→ api を作り直したら `docker compose restart nginx` |
| カスタムツールを足した | SSRF プロキシの許可 | `env.local` の `SSRF_PROXY_ALLOW_PRIVATE_DOMAINS` に名前を足す → `./make-env.sh --update` → `docker compose up -d --no-deps --force-recreate ssrf_proxy agent_ssrf_proxy` |
| 退避 | 更新・移行の前 | `B=<パッケージの外の退避先>; (umask 077; docker compose exec -T db_postgres pg_dump -U postgres -Fc dify > "$B/dify-$(date +%Y%m%d).dump")`(`dify_plugin` も同様)と、ボリュームの tar |
| ログを見る | 不具合の調査 | `docker compose logs -f --tail=200 api worker plugin_daemon`。SSRF プロキシの通過記録は `docker compose logs ssrf_proxy` |

**`./make-env.sh --force` は初回の起動前だけに使う。** 起動後に使うと `DB_PASSWORD` が変わり、DB に保存済みのパスワードと合わなくなる。

### DB のパスワードを `.env` に合わせる

- いつ: api・worker が `password authentication failed` で起動しない時(`--force` で `.env` を作り直した、別の環境の DB ボリュームを持ち込んだ)。
- なぜ: PostgreSQL のパスワードは、ボリュームを初めて初期化した時だけ `POSTGRES_PASSWORD`(`.env` の `DB_PASSWORD`)から設定される。
  その後に `.env` を変えても DB の側は変わらない。値を手で打つと、シェルの履歴と `docker exec` の引数(ホストの `ps` から見える)に残る。
  そのため、値はコンテナの環境変数から psql の `\getenv`(PostgreSQL 15 以上)で読み、SQL は標準入力で渡す。
- どうやって:

```bash
docker compose up -d db_postgres     # 今の .env の DB_PASSWORD をコンテナの POSTGRES_PASSWORD にする(変わっていれば作り直される)
docker compose exec -T db_postgres sh -c 'exec psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d postgres' <<'SQL'
\getenv u POSTGRES_USER
\getenv pw POSTGRES_PASSWORD
ALTER USER :"u" PASSWORD :'pw';
SQL
docker compose up -d                 # api・worker・plugin_daemon が新しいパスワードで接続し直す
```

`ALTER ROLE` と出れば済んでいる。`dify` と `dify_plugin` の DB は同じ利用者なので、1 回で両方に効く。

## 8. よくある失敗

| 症状 | 原因 | 対処 |
|---|---|---|
| `network llmops-front-a declared as external, but could not be found` | 共有網が無い | `FRONT_NET=<名前> scripts/net.sh`(backend 網も同じ) |
| `!override` / `!reset` を読めないという compose のエラー | Compose が古い | Docker Compose v2.24.4 以上にする |
| HTTP リクエストのノード・カスタムツールで社外の URL が 403 | SSRF プロキシが社外宛てを拒否する(この層の改造。「3.」の「実行時の外向き通信」) | 社外へは出さない。社内の宛先なら `SSRF_PROXY_ALLOW_PRIVATE_DOMAINS` に足し、プロキシ 2 つを作り直す(「7.」) |
| カスタムツール・外部ナレッジが 403、`blocked by SSRF protection` | SSRF プロキシが社内宛てを既定で拒否する | `SSRF_PROXY_ALLOW_PRIVATE_DOMAINS` に呼び先のホスト名を足し、プロキシ 2 つを作り直す(「7.」)。呼び先がフロント網にいること |
| 外部ナレッジの検索結果が黙って空になる(エラーなし) | 読み取りの時間切れ(上流の既定 5 秒)で打ち切られ、空として扱われる | `SSRF_DEFAULT_READ_TIME_OUT=60`(設定済み)。`docker compose logs ssrf_proxy` に `TCP_MISS_ABORTED` と所要時間が出る |
| 時間のかかるツールが約 2 分で切れる | squid の read_timeout(上流 2 分) | `local/ssrf_proxy/squid-common.conf.template`(10 分)と `API_TOOL_DEFAULT_READ_TIMEOUT=600`(設定済み) |
| Extractor 等でファイルの取得に失敗する | `/files/...` の相対パスが渡る | `INTERNAL_FILES_URL=http://api:5001`(設定済み) |
| api を作り直した後に画面が 502 | nginx が古い api のアドレスを掴んだまま | `docker compose restart nginx` |
| `all predefined address pools have been fully subnetted` で網を作れない | 機体の Docker の既定のアドレス帯(約 30 個)を他のプロジェクトが使い切っている | `env.local` の `COMPOSE_FILE` の末尾に `:compose.subnets.yaml` を足して `./make-env.sh --update`。帯は `DIFY_SUBNET_BASE`(既定 10.250)で、機体の LAN・VPN と重ならないものを選ぶ。根本の対処は機体の管理者による daemon.json の default-address-pools の拡張 |
| モデルを追加できない(接続エラー) | plugin_daemon から LiteLLM に届かない、または鍵・論理名の誤り | 「4.」の確認の最後の行で届くか見る。(a) なら `COMPOSE_FILE` に `compose.backend-net.yaml` があるか。LiteLLM 側のログで 401/404 を見る |
| リランクの結果が常に 0 件 | 登録したモデル名・URL が配信側と合わず 404 になっている(閾値とは関係ない) | 登録名・URL を配信側(ゲートウェイの論理名、または vLLM の served model name)と一致させる |
| プラグインの導入が依存の取得で止まる | 社外の PyPI に届かない | 依存を同梱した `.difypkg` を使うか、`PIP_MIRROR_URL` に社内ミラーを書く |
| プラグインのアップロードが失敗する(大きすぎる) | 受け入れ上限 | `PLUGIN_MAX_PACKAGE_SIZE`・`NGINX_CLIENT_MAX_BODY_SIZE`(設定済み)。超える時はさらに広げる |
| プラグインの導入で署名の検証に失敗する | 再梱包で公式の署名が外れた | `FORCE_VERIFYING_SIGNATURE=false`(設定済み)か、自前の署名(「6.」) |
| api・worker が `password authentication failed` で起動しない | `.env` の `DB_PASSWORD` と DB に保存されたパスワードが違う(`--force` で作り直した、別の環境のボリュームを持ち込んだ) | 元の `.env` に戻すか、「7.」の「DB のパスワードを `.env` に合わせる」の手順で DB の側を合わせる |
| 日本語の全文検索・ハイブリッド検索が当たらない | `WEAVIATE_TOKENIZATION=word` の時に作ったナレッジ | 設定は作成時だけ効く。trigram の状態でナレッジを作り直す |
| Langfuse にトレースが届かない | api・worker から `langfuse-web` が引けない、または設定の誤り | `docker compose exec worker getent hosts langfuse-web`。Langfuse と同じ `FRONT_NET` か確かめる |
| ホストのポートが使用中で nginx が起動しない | 80/443 を別の物が使っている | `EXPOSE_NGINX_PORT`・`EXPOSE_NGINX_SSL_PORT` を変える |

## 9. 2 つ目のフロントを同じ機体に立てる

上流の compose はコンテナに渡す環境変数を `./.env` から直接読む(`env_file: ./.env`)。
そのため 1 つのディレクトリでは 1 つのフロントしか立てられない。**フロントごとにパッケージを別のディレクトリに複製する。**

```bash
git clone <このパッケージ> llmops-front-b && cd llmops-front-b/front/dify
install -m 600 env.local.example env.local
# COMPOSE_PROJECT_NAME=dify-b / FRONT_NET=llmops-front-b / EXPOSE_NGINX_PORT=8082 / EXPOSE_NGINX_SSL_PORT=8443 等
./make-env.sh && FRONT_NET=llmops-front-b ../../scripts/net.sh && docker compose up -d
```

ボリューム・内部網は `COMPOSE_PROJECT_NAME` で分かれる。backend 網だけは全フロントで共有する(参加するのは plugin_daemon だけ)。

## 10. 既存の Dify からの移行

データの引き継ぎは migrate の手順に従う。この層に関わる要点は次のとおり。

- 引き継ぐデータ: DB(`dify` と `dify_plugin`)、アプリの保存領域(`dify_app_storage`。ワークスペースごとの暗号鍵があり、
  モデル提供元の資格情報はこの鍵で暗号化されている)、プラグインの保存領域(`dify_plugin_storage`)、Weaviate(`dify_weaviate_data`。同じ版 1.39.2)。
- `SECRET_KEY` は引き継ぐ(署名付き URL・ツールの OAuth 設定の暗号化に使われる)。`env.local` に書いてから make-env.sh を通す。
- DB のパスワードは make-env.sh が新しく作る。DB のボリュームを生で持ち込んだ場合は、持ち込んだ後に「7.」の「DB のパスワードを `.env` に合わせる」の手順で新しい値に合わせる。
  `pg_dump` から戻す場合は、新しいパスワードで初期化した DB に戻すので合わせる必要はない。

## 11. 上流の版を上げる

1. 退避(「7.」)。
2. `DIFY_VERSION=<新しい版> ./fetch-upstream.sh` で新しい上流を取得する(導入時のみ外部通信)。この層のファイル(2. の表の「この層」)は上書きされない。
   1.17.1 以外の版では sha256 の照合をせず注意を出すので、確かめた後に `fetch-upstream.sh` の版と sha256 を書き換える。
3. `local/ssrf_proxy/` の 3 つを新しい上流の同名ファイルと diff し、上流の変更を取り込み直す(ローカルの変更は各ファイルの冒頭に書いてある)。
4. `compose.override.yaml` を見直す: 像の固定(busybox・squid・nginx・postgres・redis)、新しいサービスへの `mem_limit`、
   Redis・DB・Weaviate を使う新しいサービスの `dify_data` への参加。
5. 新しい `.env.example` に既定値の入った秘密が増えていたら、make-env.sh の `SECRETS` と `KNOWN_DEFAULTS` に足す。
6. `./make-env.sh --update` → `docker compose config -q` → `docker compose up -d`(DB の移行は api の起動時に自動で走る)。
7. Weaviate の版を跨ぐ時はマイナー版を飛ばせない(1 段ずつ上げる)。止める時は `docker compose stop -t -1 weaviate`。強制終了は索引を壊す。

## 12. 注意

- カスタムツールの OpenAPI は 3.0.3 で書く。3.1 のままだとファイル型の引数が認識されない。
- カスタムツールの引数が null の時、型ごとに別の値に変わって届く(文字列は空文字、配列は `[None]`、真偽値は False)。ツール側で受ける。
- api を作り直したら nginx も再起動する(502 になる)。
- Dify のモデレーション(入力・出力の審査)の設定はワークフロー型のアプリに効かない。ガードレールはゲートウェイ側で掛ける。
- 新 Agent(サンドボックス型)はモデルのネイティブな tool calling が要る。OpenAI 互換の提供元経由では「Incompatible」になる報告がある。
  Agent のサンドボックスは任意のコマンドを実行できるので、`local/ssrf_proxy/squid-agent.conf.template` で社外への通信を止めてある。
  ssrf_proxy も `local/ssrf_proxy/squid.conf.template` で社外宛てを止めてある(上流は社外の公開アドレスを通す)。
- Weaviate の分割方法(`WEAVIATE_TOKENIZATION`)はナレッジを作る時だけ効く。
- サービス API で文書を消しても、Weaviate にベクトルが残ることがある。残ると検索に混ざる。
- 1.17.1 では、Langfuse に届く会話のトレースに検索・LLM の観測が入らない事象が見つかっている(原因は未調査)。
  観測に依る採点(grounding 採点)を使う時は、トレースの中身を先に確かめる。
- 上流の `docker-compose.yaml` には、使わないベクトル DB 等(profiles で無効)の像に `latest` が残っている。使う時は版を固定してから。

## 13. ライセンス

- `fetch-upstream.sh` で取得する上流のファイルと、`local/ssrf_proxy/` の 3 ファイル(上流 1.17.1 の設定を写して手直しした物。変更点は各ファイルの冒頭に書いてある)は、Dify のライセンス(Dify Open Source License)に従う。上流のリポジトリ: https://github.com/langgenius/dify

## 共通モデル評価用の観測

アプリ・ノードごとに、展開後の生成入力と実際に提示した文書を領域内で照合する。検索が不要な分岐は `metadata.retrieval_required=false`、提示文書は `metadata.presented_documents`、観測単位で採点する生成ノードは `metadata.evaluation_node=true` を使う。正式比較用の `metadata.evaluation_input` は[運用手順](../../docs/model-switch-runbook.md)の第3節を参照。標準トレースから取得できない入力はアプリ側で補う。利用者の発話内のタグから推定しない。
