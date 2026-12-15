# 監視の層(backend/monitoring)— Prometheus・Grafana

## 1. 目的と位置付け

配信(vLLM 群)の負荷と応答の速さを常時見るための層である。Prometheus が各 vLLM の `/metrics` を 15 秒ごとに集めて保存し、Grafana のダッシュボード「vLLM Serving (LLMOps bench)」で要求数(実行中・待ち)・トークン/秒・KV キャッシュ使用率・最初のトークンまでの時間(TTFT)の p95・全体の遅延の p95・成功の毎秒件数を表示する。LiteLLM ゲートウェイの `/metrics/` も任意で集められる(既定は集めない。6 節)。

backend(共通の層、基盤の運用者が運用)に属する。

| サービス | イメージ | 役割 | backend 網の別名 | ホストのポート(既定) |
|---|---|---|---|---|
| `prometheus` | `prom/prometheus:v3.13.0`(digest 固定) | 収集・保存(保存期間 `PROMETHEUS_RETENTION`、既定 40d) | `prometheus` | `${PROMETHEUS_BIND_ADDR}:${PROMETHEUS_PORT}` = 127.0.0.1:9090 |
| `grafana` | `grafana/grafana-oss:13.0.2`(digest 固定) | 画面。データソース `http://prometheus:9090` とダッシュボードはファイルで配備 | `grafana` | `${GRAFANA_BIND_ADDR}:${GRAFANA_PORT}` = 127.0.0.1:3001 |

データは名前付きボリューム `llmops-monitoring_prometheus-data` と `llmops-monitoring_grafana-data` に置く。

ファイルの地図:

| ファイル | 中身 | git |
|---|---|---|
| `prometheus/prometheus.yml` | 収集の設定(収集先は書かず targets から読む) | 入れる |
| `prometheus/targets/vllm.json`・`litellm.json` | 収集先(`scripts/render-targets.sh` が作る) | 入れない(`.gitkeep` だけ) |
| `prometheus/secrets/litellm-metrics.key` | LiteLLM の `/metrics/` を読む鍵(同上が作る。空でもよい) | 入れない |
| `grafana/provisioning/datasources/prometheus.yml` | データソース | 入れる |
| `grafana/provisioning/dashboards/provider.yml`・`vllm-serving.json` | ダッシュボードの配備と本体(正本は JSON) | 入れる |

## 2. 作業の索引

| 作業 | いつ | 節 |
|---|---|---|
| 初回の起動 | backend を新しく立てる時 | 4 |
| 動作の確認 | 起動の後・グラフが空の時 | 5 |
| 収集先を変える | vLLM を足した・減らした・試験でホストのポートから集める時 | 6 |
| LiteLLM も収集する | ゲートウェイの負荷も見たくなった時 | 6.3 |
| 死活監視と可用性 | 初回の用意・可用性を見る時・検知を試す時 | 7 |
| ダッシュボードを直す | パネルを足す・式を変える時 | 8 |
| 管理者のパスワードを変える | 初回の起動の後に変える時 | 9 |
| 停止 | 保守・機体の停止の前 | 10 |
| 障害対応 | 症状が出た時 | 12 |

## 3. 前提

- backend の共有網があること。無ければパッケージの最上位で `scripts/net.sh` を実行する。
- 収集先の vLLM は backend 網で別名 `vllm-chat`・`vllm-embed`・`vllm-rerank` を持つ(配信の層 backend/serve)。vLLM が止まっていても監視の層は起動でき、その収集先が「down」と表示されるだけである。
- 導入時のみ外部通信: イメージの取得(Docker Hub)。実行時は社外へ通信しない。Grafana の外部通信(利用統計の送信・新版の確認・プラグインの自動導入と更新・署名用の公開鍵の取得・ニュース・外部スナップショット・利用者アイコン・Grafana Cloud への移行機能)は compose の環境変数で止めてある。名前は 13.0.2 の `defaults.ini` で確かめ、通信を断った一時コンテナで 13 個すべてが設定として読まれ、外部へ取りに行く動きが出ないことを確かめた。

## 4. 起動

- いつ: 初回、または停止の後。
- なぜ: 配信の負荷を常時記録し、遅くなった・詰まった時に原因の当たりを付けられるようにする。
- どうやって:

```bash
cd backend/monitoring
install -m 600 .env.example .env
../../scripts/gen-env.sh monitoring   # この層の .env だけを対象に、CHANGE_ME(GRAFANA_ADMIN_PASSWORD・GRAFANA_SECRET_KEY)を乱数に置き換える
./scripts/render-targets.sh       # 収集先のファイルと鍵のファイルを作る(初回は必須)
docker compose up -d
```

`render-targets.sh` を先に実行しないと、収集先のディレクトリが無いため Prometheus の起動が止まる(作り忘れに気付かせるため、docker にディレクトリを作らせない設定にしてある)。

## 5. 確認

```bash
docker compose ps                                                   # 2 つとも healthy
curl -s http://127.0.0.1:9090/-/ready; echo                         # Prometheus Server is Ready.
# 収集先ごとの状態(up / down)と最後のエラー
curl -s http://127.0.0.1:9090/api/v1/targets | python3 -c 'import json,sys; [print(t["labels"]["job"], t["labels"]["instance"], t["health"], t["lastError"][:80]) for t in json.load(sys.stdin)["data"]["activeTargets"]]'
curl -s http://127.0.0.1:3001/api/health; echo                      # "database": "ok", "version": "13.0.2"
curl -s 'http://127.0.0.1:3001/api/search?query=vLLM'; echo        # uid vllm-serving のダッシュボードがある(匿名閲覧が有効な時)
```

画面はブラウザで `http://127.0.0.1:3001` を開き、フォルダ「LLMOps」のダッシュボードを見る。グラフに線が出るのは vLLM に要求が来てからである。

## 6. 収集先を変える

### 6.1 いつも行う手順

- いつ: vLLM を足した・減らした時、別名やポートを変えた時。
- なぜ: 収集先は環境ごとに違うため、`prometheus.yml` に書かず、`.env` の値から作るファイル(file_sd)で読ませている。
- どうやって: `.env` の `SCRAPE_VLLM_TARGETS` を直し、`./scripts/render-targets.sh` を再実行する。Prometheus は再起動なしで 1 分以内に読み直す。

書き方はカンマ区切りで、要素は `host:port`(instance ラベル = host)か `名前=host:port`(instance ラベル = 名前)。instance ラベルはダッシュボードの凡例に出る。既定は `vllm-chat:8000,vllm-embed:8000,vllm-rerank:8000`(vLLM はコンテナの中で 8000 番)。判定役を別に立てた時は `vllm-judge:8000` を足す。

### 6.2 試験: 別の compose で動いている vLLM をホストのポート経由で集める

backend 網に入っていない vLLM(別の compose で動かしている物など)を集める時は、ホストの公開ポートを `host.docker.internal` で指す(compose で `host.docker.internal:host-gateway` を Prometheus に付けてある)。同じ host が並ぶので、名前を付ける形にする。

- どうやって: `.env` の `SCRAPE_VLLM_TARGETS` を次の値に書き換えてから `./scripts/render-targets.sh` を実行する。

```
# .env の該当行(.env.example にも同じ例がある)
SCRAPE_VLLM_TARGETS=vllm-chat=host.docker.internal:8000,vllm-embed=host.docker.internal:8003,vllm-rerank=host.docker.internal:8006
```

```bash
./scripts/render-targets.sh
```

- 守るもの: 値は必ず `.env` に書く。`scripts/stack.sh up monitoring`(`up backend` を含む)は起動のたびに `.env` の値で `render-targets.sh` を実行し直す。シェルの変数で一時的に渡した収集先は、次の起動で黙って `.env` の値(書いていなければ既定値)に戻る。試験を終えたら `.env` の値を戻し、`render-targets.sh` を再実行する。

ホスト側の vLLM が `127.0.0.1:<ポート>` だけで公開されている場合は、コンテナから `host.docker.internal` 経由では届かない(12 節)。

### 6.3 LiteLLM も収集する(任意)

LiteLLM 1.92.0 のイメージ内のソースで次を確かめた。

- `/metrics/` は無償版でも出る(有償の判定は無い)。ただし、設定の `litellm_settings.callbacks`(または `success_callback`)に `"prometheus"` がある時だけ出る。ゲートウェイ層の既定の設定には無いため、出ない。
- 既定では鍵を求める(`require_auth_for_metrics_endpoint` の既定は有効)。鍵なしの要求は 401 になる。
- 収集する道は `/metrics/`(末尾の `/` あり)。`/metrics` は `/metrics/` への転送(307)になる(同じ作りの最小の例で確認)。

手順:

1. ゲートウェイ層の設定の `litellm_settings.callbacks` に `"prometheus"` を足し、LiteLLM を再起動する(ゲートウェイ層の README に従う)。
2. `/metrics/` を読む鍵を LiteLLM 側で用意し、この層の `.env` の `LITELLM_METRICS_KEY` に写す。乱数ではなく LiteLLM が受け付ける鍵でなければならない(`sk-` で始まる)。どの権限の鍵で読めるかは確かめていないため、起動試験で 200 が返ることを確かめる。
3. `.env` の `SCRAPE_LITELLM_TARGETS=litellm:4000` にして `./scripts/render-targets.sh` を再実行する。
4. 5 節の targets の確認で `litellm` が up になることを見る。

`render-targets.sh` は鍵を `prometheus/secrets/litellm-metrics.key` に書く。Prometheus はコンテナの中で利用者 nobody として動くため、このファイルは誰でも読める権限(0644)になる。機体の他の利用者から読まれないよう、パッケージを置くディレクトリの権限で守る。LiteLLM 側で `require_auth_for_metrics_endpoint: false` にすれば鍵は要らないが、LiteLLM のポートを社内に公開している場合は誰でも読めるようになる(鍵の別名・チーム名・費用が載る)ため勧めない。

## 7. 死活監視と可用性(blackbox exporter)

- **いつ**: 常時。1 分に 1 回、自動で確かめる。
- **なぜ**: 可用性(提供時間内に利用者の要求が成功した割合)を測るため。vLLM はモデルが固まっても /health や /v1/models には応答し続けるので、生成まで確かめないと停止を見逃す。
- **何を確かめるか**: `blackbox/blackbox.yml` の確かめ方と、`.env` の `PROBE_TARGETS` の宛先の組み合わせで決まる。

| 確認の名前(既定) | 確かめ方 | 送る先 | 可用性に数えるか |
|---|---|---|---|
| gateway-generate | `llm_generate`: 論理名 `llm-std` に 1 トークンの生成を送り、回答の項目が返るか | `http://litellm:4000/v1/chat/completions` | 数える |
| gateway-health | `http_2xx`: /health が 200 か | `http://litellm:4000/health/liveliness` | 数えない(比較用) |
| dify-a(足す時) | `dify_chat`: 死活監視用アプリに 1 問送り、回答の項目が返るか | `http://dify-nginx/v1/chat-messages` | 数える |

### 7.1 用意する(初回)

```bash
# パッケージのルートで。死活監視用のキーを作る(期限なし。期限が切れると死活監視が失敗する)
KEYS=probe KEY_DURATION=none backend/gateway/scripts/bootstrap-keys.sh monitoring
#   → backend/gateway/secrets/monitoring.keys.env の GATEWAY_API_KEY_PROBE を render-targets.sh が読む

# Dify も監視する時: front/dify/probe-app.yml を Dify の画面の「DSL ファイルをインポート」で取り込み、
#   そのアプリの API キーを backend/monitoring/.env の PROBE_DIFY_KEY に入れ、PROBE_TARGETS に dify-a=dify_chat=… を足す。
#   同じ機体の Dify なら MONITORING_PROBE_FRONT=1 も書く(フロント網に参加して dify-nginx に届くようにする)

scripts/stack.sh up monitoring   # 宛先・規則・鍵のファイルを作り直して起動する
```

- 死活監視のキーにはタグ `caller:probe` が付く。利用量の集計では、このタグの要求を外す。
- 死活監視用アプリは利用者に公開しない。会話の記録が 1 日 1,440 件たまるので、Langfuse のトレース連携は付けない。

### 7.2 見る

- Grafana のダッシュボード「死活監視(可用性)」: 可用性(提供時間内の直近 30 日と 1 日)、1 分ごとの成否、所要時間、最後の応答コード。
- Prometheus の Alerts の画面: `ProbeFailed` が firing なら、`PROBE_FAIL_FOR`(既定 3 分)続けて失敗している。

### 7.3 可用性の数え方

- `probe:ok`: 1 分ごとの成否。blackbox exporter そのものに届かない時も失敗として数える。
- `probe:availability:service_hours_30d`: 提供時間内の成功の割合(直近 30 日)。提供時間は `.env` の `SERVICE_HOURS`(既定 9-18)・`SERVICE_DAYS`(既定 1-5、0=日曜)・`SERVICE_TZ_OFFSET_HOURS`(既定 9)で決め、`scripts/render-targets.sh` が規則ファイルを作り直す。
- 計画停止は自動では除かない。月次の集計で、運用記録の計画停止の時間帯を分母と分子から除く。
- 30 日分を残すため、保存期間 `PROMETHEUS_RETENTION` の既定は 40 日にしてある。

### 7.4 通知

- Prometheus は失敗の状態(`ProbeFailed`)を判定するだけで、誰にも知らせない(この層に Alertmanager は無い)。
- 知らせるには、Grafana の通知の機能(Alerting の Contact points にメールや Webhook を登録)で、`probe:ok == 0` が 3 分続いた時の通知を作る。

### 7.5 試し方(障害を起こして検知を確かめる)

試験用の環境で行う。本番では行わない。

1. 7.1 のとおり起動し、Grafana のダッシュボードで全部の確認が「成功」になるのを待つ(数分)。
2. ゲートウェイの生成の上流だけを、存在しないポートに向ける。ゲートウェイ自体は動いたままにする。

```bash
sed -i 's#^SERVE_CHAT_URL=.*#SERVE_CHAT_URL=http://host.docker.internal:8099/v1#' backend/gateway/.env
docker compose --env-file backend/gateway/.env -f backend/gateway/compose.yaml up -d litellm
```

3. 期待する結果: gateway-health は成功のまま、gateway-generate と dify-a は失敗になる。3 分後に `ProbeFailed` が firing になる。
4. `SERVE_CHAT_URL` を元に戻して同じ `up -d litellm` を実行し、成功に戻ることと、可用性の値が下がったことを確かめる。

## 8. ダッシュボードを直す

- いつ: パネルを足す・式を変える時。
- なぜ: ダッシュボードはファイル配備で、正本は `grafana/provisioning/dashboards/*.json` である。画面で直しても保存できないか、保存できても再起動で JSON の内容に戻る。
- どうやって: 画面で試した後、ダッシュボードの書き出し(Export)で JSON を取り出し、`vllm-serving.json` を置き換える(`uid` の `vllm-serving` は変えない)。Grafana はファイルの変更を数十秒で読み直す。反映されなければ `docker compose restart grafana`。

## 9. 管理者のパスワードを変える

`GRAFANA_ADMIN_PASSWORD` はデータベースを初めて作る時だけ効く。後から `.env` を直しても変わらない。変える時は `.env` を直した後で次を行う(値はコンテナの環境変数から渡し、画面にもシェルの履歴にも出さない)。

```bash
docker compose up -d grafana     # 新しい環境変数でコンテナを作り直す
docker compose exec grafana sh -c 'grafana cli admin reset-admin-password "$GF_SECURITY_ADMIN_PASSWORD"'
```

## 10. 停止

```bash
docker compose stop      # 止めるだけ(データは残る)
docker compose down      # コンテナを消す(ボリュームは残る)
```

`docker compose down -v` は収集したデータと Grafana のデータベースを消す。

## 11. 注意と運用上の制約

1. **ダッシュボードはファイル配備。** 画面で編集しても再起動で戻る。直すのは JSON(8 節)。
2. **匿名の閲覧は既定で有効。** ログインなしで閲覧(Viewer)できる。本番と、`GRAFANA_BIND_ADDR` を広げる時は `.env` の `GRAFANA_ANONYMOUS_ENABLED=false` にする。
3. **Grafana の既定の鍵は公開されている固定値。** そのため `GRAFANA_SECRET_KEY` で上書きする。データベースを作った後に変えると、保存済みの暗号化された値(画面で足したデータソースの秘密など)が読めなくなるので、初回の起動前に決めて変えない。既定の鍵のまま動かしていた Grafana のデータベースを引き継ぐ場合は鍵が合わない。ダッシュボードとデータソースはファイルで配備されるため、引き継がずに新しく作るのが簡単である。
4. **Grafana は既定のままだと起動時に外部へプラグインを取りに行く。** 既定のプラグインを grafana.com から自動導入する機能があり、閉じた網では名前解決の失敗がログに残る。プラグインの新版の確認も 10 分ごとに外部へ出る。この層ではどちらも止めてある(3 節)。
5. **Prometheus には認証が無い。** `PROMETHEUS_BIND_ADDR` は既定の 127.0.0.1 のままにする。Grafana を社内に見せる時は `GRAFANA_BIND_ADDR` だけを変え、`GRAFANA_ANONYMOUS_ENABLED=false` にする(既定の匿名閲覧のままでは、ログインなしで社内の誰でも見える)。公開範囲は 2 つの変数で別々に決まるため、Grafana を広げても Prometheus は 127.0.0.1 のままである。`GRAFANA_BIND_ADDR` を書かずに `BIND_ADDR` だけを書いた `.env` では、Grafana だけがその値を読む。
6. **ファイルの権限。** Prometheus は nobody、Grafana は利用者 472 で動く。設定ファイルは誰でも読める権限(0644)、ディレクトリは 0755 にしておく(git の取り出しの既定のままでよい)。
7. **メモリ上限。** 統合メモリの機体では CPU だけのコンテナでも上限が無いと機体全体を巻き込むため、`PROMETHEUS_MEM_LIMIT`・`GRAFANA_MEM_LIMIT`(既定 1g、実測は約 0.1GB と 0.3GB)を付けてある。収集先を大きく増やしたら上げる。
8. **compose を重ねて起動しない。** 相対パス(`./prometheus/...`)は最初に渡した compose ファイルのディレクトリから解決される。この層は `docker compose -f backend/monitoring/compose.yaml ...` のように単独で扱う。

## 12. よくある失敗(症状 → 原因 → 対処)

| 症状 | 原因 | 対処 |
|---|---|---|
| `network llmops-backend declared as external, but could not be found` | backend の共有網が無い | パッケージの最上位で `scripts/net.sh` を実行する |
| `required variable GRAFANA_ADMIN_PASSWORD is missing a value`(または `GRAFANA_SECRET_KEY`) | `.env` が無い、または値が空 | `install -m 600 .env.example .env` と `../../scripts/gen-env.sh monitoring` を行う |
| Prometheus が起動せず `bind source path does not exist: …/prometheus/targets` または `…/secrets` | `render-targets.sh` を実行していない | `./scripts/render-targets.sh` を実行してから `docker compose up -d` |
| `render-targets.sh` が「… に書けない(持ち主: root)」 | 以前に docker がディレクトリを作った | 表示された `sudo chown` を実行してからやり直す |
| `render-targets.sh` が「instance の名前が重なる」 | 同じ host の収集先を名前なしで並べた | `名前=host:port` の形で別々の名前を付ける |
| targets で vLLM が down、`lookup vllm-chat … no such host` | vLLM が backend 網にいない(止まっている・別の網) | 配信の層の状態を見る。試験なら 6.2 の形でホストのポートから集める |
| targets で `host.docker.internal:…` が down、`connection refused` | ホスト側の vLLM が 127.0.0.1 だけで公開されている、またはポートが違う | ホスト側の公開を 0.0.0.0(社内の閉じた網)にするか、vLLM を backend 網に入れる |
| targets で litellm が down、`401` | 鍵が無い・違う | 6.3 の 2 を確かめ、`render-targets.sh` を再実行する |
| targets で litellm が down、`404` | LiteLLM の設定に `"prometheus"` の callback が無い | 6.3 の 1 を行う |
| ダッシュボードが空(「No data」) | vLLM に要求がまだ来ていない、または収集先が down | 5 節の targets を見る。要求を 1 件送ってから 1 分待つ |
| 画面でダッシュボードを保存できない(Cannot save provisioned dashboard) | ファイル配備のため | 8 節の手順で JSON を直す |
| `.env` のパスワードを変えたのにログインできない | パスワードは初回だけ効く | 9 節の手順で変える |

## モデル切替の確認

[切替・復旧手順](../../docs/model-switch-runbook.md) 第6節に従い、配信実体、判定器、試験応答、生成失敗率、遅延と各領域の異常を切替前後・復旧後に比較する。監視ラベルに質問、回答、採点理由、トレース URL を含めない。評価用キーの負荷と通常利用を分けて集計する。
