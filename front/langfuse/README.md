# front/langfuse — 記録・評価(Langfuse 3.225.9)

## なぜ

利用部門ごとのフロントに 1 式置く記録と評価の場所。Dify のアプリの呼び出しの記録(トレース)、評価用のデータセット、
実験(データセットを流した結果)と自動採点(評価器)をここに集める。フロントごとに分けるのは、記録と評価セットが
利用部門ごとのデータだからである(他のフロントから見えないようにする)。

| 役割 | サービス | 網 |
|---|---|---|
| 画面・API(ホストに公開: `${BIND_ADDR}:${LANGFUSE_PORT}` → 3000) | langfuse-web | フロント網(別名 `langfuse-web`)+内部網 |
| 取り込み・評価器・一括出力の非同期処理 | langfuse-worker | フロント網(別名 `langfuse-worker`)+内部網 |
| 設定・利用者・プロジェクト | langfuse-postgres(postgres 16.13) | 内部網だけ |
| トレース・観測・スコア | langfuse-clickhouse(24.8.14.39) | 内部網だけ |
| 待ち行列・キャッシュ | langfuse-redis(7.4.8) | 内部網だけ |
| イベントの原本・メディア・一括出力 | langfuse-minio(S3 互換)、langfuse-minio-setup(バケット作成、使い捨て) | 内部網だけ |

データはすべて名前付きボリューム(`<フロント網の名前>-langfuse_langfuse-*`)に置く。既存の Langfuse のデータの引き継ぎは `migrate/` の手順で行う。

## いつ使うか

- フロントを新しく立てる時(Dify と front/jobs より先に立てる。jobs が Langfuse の鍵を使うため)
- Dify の記録先を設定する時(Dify のアプリの「監視」→ Langfuse に、このフロントの公開鍵・秘密鍵・Host を入れる)
- 画面からオフライン評価(リモート実験)を起動する時、評価器(LLM-as-a-judge)を登録する時

## どうやって

### 1. 準備(初回だけ)

```bash
# パッケージのルートで: 共有網を作る(冪等)。2 つ目のフロントは FRONT_NET=llmops-front-b scripts/net.sh
scripts/net.sh
cd front/langfuse
install -m 600 .env.example .env && ../../scripts/gen-env.sh langfuse   # CHANGE_ME を乱数にする
vi .env                       # FRONT_NET、LANGFUSE_PUBLIC_URL、BIND_ADDR、管理者のメールを確認
```

- 秘密の値は 16 進の乱数にする(`openssl rand -hex 32`)。`ENCRYPTION_KEY` は必ず 64 桁の 16 進。
  記号(`@ : / % # ? & = +`)は DB の接続文字列・ClickHouse の移行用 URL を壊す。
- API キーは `pk-lf-` / `sk-lf-` で始める(`.env.example` の形のまま CHANGE_ME の部分だけ乱数にする)。
  同じ値を front/jobs の `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` にも使う。
- `SALT` を後から変えると発行済みの API キーが全部使えなくなる。`ENCRYPTION_KEY` を変えると登録済みの LLM 接続のキーが読めなくなる。

### 2. 起動

```bash
cd front/langfuse
# 同じ機体に backend(LiteLLM)がある時(評価器が http://litellm:4000 を呼べる)
docker compose --env-file .env -f compose.yaml -f compose.backend-net.yaml up -d
# backend が別の機体の時
docker compose --env-file .env -f compose.yaml up -d
```

初回は DB と ClickHouse の移行(migration)に数分かかる。web の healthcheck は 180 秒待つ。

### 3. 確認

`.env` の値はシェルの変数にならない(`--env-file` は compose だけが読む)。そのため、下の確認では関数 `lf` で `.env` から値を読む。
鍵は `curl -K`(設定をファイル記述子から読む)で渡し、コマンド行に載せない。コマンド行の値はプロセスの一覧から見えるためである。
`BIND_ADDR` を機体のアドレスにした時は、`127.0.0.1` をそのアドレスに読み替える。

```bash
# front/langfuse で実行する(.env を相対パスで読む)
docker compose --env-file .env -f compose.yaml ps            # 全部 healthy、langfuse-minio-setup は exited (0)
docker compose --env-file .env -f compose.yaml logs --tail 30 langfuse-web
lf() { sed -n "s/^$1=//p" .env | tail -n 1; }                # .env の値を読む(画面には出さない)
curl -s "http://127.0.0.1:$(lf LANGFUSE_PORT)/api/public/health"    # {"status":"OK",...}
# プロジェクトの鍵が効くか(公開鍵:秘密鍵 の Basic 認証)。プロジェクトの一覧が JSON で返れば効いている。401 なら鍵の誤り
curl -s -K <(printf 'user = "%s:%s"\n' "$(lf LANGFUSE_INIT_PROJECT_PUBLIC_KEY)" "$(lf LANGFUSE_INIT_PROJECT_SECRET_KEY)") \
  "http://127.0.0.1:$(lf LANGFUSE_PORT)/api/public/projects"
```

ブラウザで `LANGFUSE_PUBLIC_URL` を開き、`LANGFUSE_INIT_USER_EMAIL` / `LANGFUSE_INIT_USER_PASSWORD` でログインする。

### 4. 停止

```bash
docker compose --env-file .env -f compose.yaml -f compose.backend-net.yaml stop    # データは残る
docker compose --env-file .env -f compose.yaml -f compose.backend-net.yaml down    # コンテナを消す。データ(ボリューム)は残る
# down -v はボリュームごと消える(記録が全部消える)。使わない
```

### 5. 画面で行う設定

| やること | 場所 | 入れる値 |
|---|---|---|
| 評価器の判定モデル(LLM 接続) | Settings → LLM Connections | Adapter: openai / Base URL: `http://litellm:4000/v1`(別の機体なら `http://<backend の機体>:4000/v1`)/ API Key: `backend/gateway/secrets/<フロント名>.keys.env` の `GATEWAY_API_KEY_JOBS`(`sys-judge` を使えるキー。Dify 用の `GATEWAY_API_KEY_DIFY` では 403 になる)/ Custom model: `sys-judge` |
| 画面からオフライン評価を起動(リモート実験) | Datasets → 対象のデータセット → Run Experiment →「Run custom evaluation logic in your service」 | URL: `http://jobs-trigger/remote-experiment`、Config(JSON): `{"app": "<Dify アプリ名>", "limit": 0}` |
| Dify の記録先 | Dify のアプリ → 監視 → Langfuse | Public Key / Secret Key: このプロジェクトの鍵、Host: `http://langfuse-web:3000`(Dify の api・worker がフロント網にいる時) |

リモート実験の受け口は front/jobs の `trigger`(フロント網の別名 `jobs-trigger`、80 番)。Langfuse は通知先を 80 / 443 番に限り、
許可するホスト名を `LANGFUSE_WEBHOOK_WHITELISTED_HOST` で決める(既定 `jobs-trigger`)。

## 導入時のみ外部通信

- イメージの取得: `langfuse/langfuse:3.225.9`、`langfuse/langfuse-worker:3.225.9`、`postgres:16.13`、`clickhouse/clickhouse-server:24.8.14.39`、
  `redis:7.4.8`、MinIO(下記)。すべて版の名前+digest(postgres・redis は版の名前)で固定している。
- 実行時は社外へ出ない: `TELEMETRY_ENABLED=false`。DB 群は内部網(`internal: true`)にあり外へ出られない。

### MinIO のイメージ

Docker Hub の `minio/minio` と `minio/mc` は公開が終わり、取得できない。
既定は Chainguard 版 `cgr.dev/chainguard/minio`(arm64 / x86_64 の両方、`sh` と `mc` を同梱、非 root の uid 65532 で動く)を digest で固定している。
版は RELEASE.2026-10-23T20-06-51Z である。

公式版(RELEASE.2025-09-07T16-13-09Z 等)にそろえる手順は次のとおり。

- いつ: 公式版の MinIO のデータを引き継ぎ、像の版を変えたくない時。
- なぜ: 公式版は Docker Hub から取得できず、取得済みの像を機体の間で移すしかないため。
- どうやって: 下の手順で書き出して移す。digest は arm64 の像の値である。書き出した像は、元の機体と同じアーキテクチャの機体でしか動かない。

```bash
# 取得済みの像がある機体で: 像の ID を digest で確かめてから、版の名前を付けて書き出す
docker image ls --digests minio/minio     # digest sha256:14cea493... の行の IMAGE ID
docker image ls --digests minio/mc        # digest sha256:a7fe349e... の行の IMAGE ID
docker tag <minio の IMAGE ID> minio/minio:RELEASE.2025-09-07T16-13-09Z
docker tag <mc の IMAGE ID>    minio/mc:RELEASE.2025-08-13T08-35-41Z
docker save -o minio-images.tar minio/minio:RELEASE.2025-09-07T16-13-09Z minio/mc:RELEASE.2025-08-13T08-35-41Z
# 移す先で
docker load -i minio-images.tar
# .env の LANGFUSE_MINIO_IMAGE / LANGFUSE_MC_IMAGE を上の 2 つの名前にする
```

## 注意(既知の不具合と仕様の限界)

1. **純正の評価器(event 型)は OTel 経由の取り込みでしか発火しない。** 旧来の取り込み API(ingestion)で送った記録には
   評価器が一切走らない。Dify の Langfuse 連携は旧来の取り込みなので、Dify の記録は純正の評価器では採点されない
   (その穴を front/jobs の grounding 採点が埋める)。LiteLLM から送るなら `langfuse_otel` を使う。
2. **実験(target=experiment)の評価器も OTel ルートの観測だけを採点する。** Dify の記録をデータセットに紐付けても採点されない。
   そのため front/jobs の dify-eval は SDK(OTel)で実験の記録を別に作り、Dify の記録への参照を子の観測に残す。
3. **公開 API で作れる評価器は observation / experiment 向けだけ。** それ以外(トレース向け等)は画面で作る。
4. **無償版にはプロンプトのラベル保護が無い。** production 等のラベルを誰でも付け替えられる。本番のプロンプトの版は
   MLflow の台帳(champion)を正とし、Langfuse のラベルは参考にとどめる。
5. **社内の推論サーバを評価器に使うと「Blocked IP address」で断られる。** SSRF の防御のため。
   `UNSAFE_TRUSTED_PRIVATE_IPS` では解除できず、`LANGFUSE_LLM_CONNECTION_WHITELISTED_IP_SEGMENTS` で解除できる。
   3.225.9 ではホスト名で許す `LANGFUSE_LLM_CONNECTION_WHITELISTED_HOST`(既定 `litellm`)も効く(イメージ内のソースで確認)。
6. **web と worker は `HOSTNAME=0.0.0.0` が要る。** このイメージは環境変数 HOSTNAME のアドレスで待ち受ける。Docker は HOSTNAME に
   コンテナ ID を入れるため、複数の網に参加させると 1 つの網のアドレスでしか待ち受けず、他の網から接続できない。compose.yaml で設定済み。
7. **時刻帯(TZ)を設定しない。** Langfuse は全コンテナが UTC で動く前提。
8. **Redis は noeviction で動かす**(Langfuse の推奨。待ち行列のジョブを追い出さない)。
   メモリが一杯になると書き込みが失敗するので、`LANGFUSE_REDIS_MAXMEMORY` と mem_limit を合わせて上げる。
9. **初期化(LANGFUSE_INIT_*)は起動のたびに upsert される。** 既にある組織・プロジェクト・利用者は変えない。
   `LANGFUSE_INIT_ORG_ID` が空だと他の LANGFUSE_INIT_* は全部無視される。API キーは公開鍵と秘密鍵の両方と `LANGFUSE_INIT_PROJECT_ID` が要る。

## 複数フロント

- フロントごとに `FRONT_NET` を変える(`llmops-front-a`、`llmops-front-b` …)。compose のプロジェクト名・ボリューム名もこの名前から
  作るので、同じ機体に並べてもぶつからない。`LANGFUSE_PORT` もフロントごとに変える。
- **同じ機体の複数フロントが、どちらも compose.backend-net.yaml を使うと、backend 網の上で `langfuse-web` が 2 つになる。**
  compose はサービス名を参加する全網の別名に登録するため。両方の網にいるコンテナ(front/jobs、トレースを送る LiteLLM)が
  `langfuse-web` を引くと、別のフロントの Langfuse に届くことがある。対処はどちらか:
  (a) backend 網への参加を 1 フロントだけにし、他のフロントの評価器は `http://<この機体>:4000/v1` で LiteLLM を呼ぶ
  (LiteLLM のポートを `BIND_ADDR` で機体のアドレスに公開し、`LANGFUSE_LLM_CONNECTION_WHITELISTED_HOST` にその名前を足す)。
  (b) 呼ぶ側の `LANGFUSE_HOST` を網の名前で限定する `http://langfuse-web.<FRONT_NET>:3000` にする(Docker の DNS の機能。起動試験で確認してから使う)。

## よくある失敗

| 症状 | 原因 | 対処 |
|---|---|---|
| 評価ルールの作成が `Latest evaluator version not found` の 404 になる | worker が web の DB 移行より先に起動し、既定の評価テンプレートの書き込みに失敗した(再試行されない) | `docker compose ... restart langfuse-worker` で書き込み直す。compose は worker を web の正常化の後に起動する形にしてある |
| `docker compose config` が「required variable ... is missing a value」 | `.env` が無い・秘密が空 | `install -m 600 .env.example .env` して CHANGE_ME を埋める |
| web が再起動を繰り返し、ログに `P1013` / 移行失敗 | DB のパスワードに記号がある | 16 進の乱数に替える(初回なら postgres のボリュームを作り直す) |
| web のログに「ENCRYPTION_KEY must be 256 bits」 | 64 桁の 16 進でない | `openssl rand -hex 32` の値にする |
| ClickHouse の移行で失敗 | `CLICKHOUSE_PASSWORD` に `& = # ? % + @` 空白 | 16 進の乱数に替える |
| `langfuse-minio` が unhealthy・権限エラー | 公式版の MinIO から引き継いだデータが root 所有で、Chainguard 版(uid 65532)が書けない | 移した後に `docker run --rm --memory=256m --network none --user 0 --entrypoint chown -v <ボリューム>:/data <LANGFUSE_MINIO_IMAGE の値> -R 65532:65532 /data` を実行する。または引き継ぎ元と同じ版の像を使う |
| `pull access denied for minio/minio` | Docker Hub の公開終了 | 既定の Chainguard 版のまま使うか、上の「MinIO のイメージ」の手順 |
| web は起動したが、jobs や Dify から `langfuse-web` に繋がらない | フロント網の名前が違う / HOSTNAME の設定を外した | 各層の `.env` の `FRONT_NET` をそろえる。`docker network inspect <FRONT_NET>` で参加を確認 |
| 評価器の LLM 接続のテストが 403(キーがそのモデルを使えない) | `sys-judge` を使えないキー(Dify 用の `GATEWAY_API_KEY_DIFY` 等)を入れた | `GATEWAY_API_KEY_JOBS` に替える(「5. 画面で行う設定」) |
| 評価器の LLM 接続のテストで「Blocked IP address」/「Blocked hostname」 | SSRF の許可に接続先が無い | `LANGFUSE_LLM_CONNECTION_WHITELISTED_HOST` に接続先のホスト名を足し、web と worker を再作成(`up -d`) |
| 評価器を登録したのに採点されない | 記録が旧来の取り込み API から来ている(注意 1・2) | OTel 経由で送る。Dify の記録は front/jobs の grounding 採点・dify-eval を使う |
| リモート実験で「Only ports 80 and 443 are allowed」/ 許可されない | URL にポートを書いた / 許可ホストが違う | URL は `http://jobs-trigger/remote-experiment`。`LANGFUSE_WEBHOOK_WHITELISTED_HOST` を確認 |
| ログイン後に別の URL へ飛ぶ | `LANGFUSE_PUBLIC_URL`(NEXTAUTH_URL)がブラウザの URL と違う | 実際に開く URL にそろえて `up -d` |
