# 台帳の層(backend/ledger)— MLflow

## 1. 目的と位置付け

最適化ジョブ(front/jobs)が回した実験の記録と、本番で使う組み合わせ(モデル × プロンプト × 検索設定。以下「バンドル」)の版を一か所で管理するための層である。バンドルは MLflow の Model Registry に版として登録し、別名(alias)`@champion`(本番で使う版)と `@challenger`(挑戦中の版)で昇格を管理する。

backend(共通の層、基盤の運用者が運用)に属し、利用部門ごとのフロントが共通の記録先として使う。

| サービス | イメージ | 役割 | backend 網の別名 | ホストのポート(既定) |
|---|---|---|---|---|
| `mlflow` | `ghcr.io/mlflow/mlflow:v3.3.2`(digest 固定) | 追跡サーバ。台帳は sqlite、成果物はサーバ経由で受け渡す | `mlflow` | `${BIND_ADDR}:${MLFLOW_PORT}` = 127.0.0.1:5000 |
| `promote` | `llmops-jobs:${JOBS_TAG}`(front/jobs が作る) | 昇格ゲートの補助。`registry.py` を 1 回だけ走らせる(profile `promote`、常駐しない) | なし | なし |

データは名前付きボリューム `llmops-ledger_ledger-data`(コンテナの `/mlflow`)に置く。`mlflow.db` が台帳、`artifacts/` が成果物である。

## 2. 作業の索引

| 作業 | いつ | 節 |
|---|---|---|
| 初回の起動 | backend を新しく立てる時 | 4 |
| 動作の確認 | 起動の後・障害が疑われる時 | 5 |
| 停止 | 保守・機体の停止の前 | 6 |
| 昇格(champion の差し替え)とゲートウェイへの反映 | 最適化ジョブが challenger を登録した後 | 7 |
| バックアップ | 版を上げる前・定期 | 8 |
| 障害対応 | 症状が出た時 | 10 |

## 3. 前提

- backend の共有網があること。無ければパッケージの最上位で `scripts/net.sh` を実行する(網の名前は `BACKEND_NET`、既定 `llmops-backend`)。
- `promote` を使う機体には、front/jobs のイメージ `llmops-jobs:${JOBS_TAG}` があること(`pull_policy: never` なので取りに行かない)。front と backend が別の機体なら、front/jobs の手順でこの機体でもビルドするか、`docker save` / `docker load` で運ぶ。この層の `.env` の `JOBS_TAG` は front/jobs の `.env` と同じ値にする(front/jobs でタグを上げたら、ここも上げる)。
- `promote` は台帳の確認と昇格だけを行い、ゲートウェイの設定は書き換えない(ゲートウェイの設定も載せない)。送り先の切替は 7 節の 3 で、ゲートウェイ層を置いた機体で行う。
- 導入時のみ外部通信: イメージの取得(ghcr.io)。front/jobs のイメージのビルド(Python パッケージの取得)は front/jobs の README を参照。実行時は社外へ通信しない(MLflow のテレメトリは `MLFLOW_DISABLE_TELEMETRY` と `DO_NOT_TRACK` で切ってある)。

## 4. 起動

- いつ: 初回、または停止の後。
- なぜ: front の最適化ジョブが記録・登録する先を用意する。
- どうやって:

```bash
cd backend/ledger
install -m 600 .env.example .env          # この層に秘密の値は無い。公開範囲・ポート・メモリ上限を必要に応じて直す
docker compose up -d mlflow
```

front から台帳への届け方は 2 通りある。

| front の置き場所 | front 側の設定 | この層の設定 |
|---|---|---|
| 同じ機体 | front の `compose.backend-net.yaml` を重ね、`MLFLOW_URI=http://mlflow:5000` | 既定のまま(`BIND_ADDR=127.0.0.1`) |
| 別の機体 | 重ね合わせを使わず `MLFLOW_URI=http://<backend の機体>:5000` | `BIND_ADDR=0.0.0.0`(または backend の機体の社内向けアドレス)。MLflow 3.3.2 には認証が無いため、社内の閉じた網に限る |

## 5. 確認

```bash
docker compose ps                                        # mlflow が healthy
curl -s http://127.0.0.1:5000/health; echo               # OK と返る(MLFLOW_PORT を変えたらその番号)
docker compose exec mlflow mlflow --version              # mlflow, version 3.3.2
# backend 網の中から届くか(別名 mlflow の確認。既存のイメージを使い、網の外へは出ない)
docker run --rm --memory=256m --network "${BACKEND_NET:-llmops-backend}" --entrypoint python3 \
  ghcr.io/mlflow/mlflow:v3.3.2@sha256:b166428a3ab479e396f14d671987a70b27741a8d9b22f9d69a559c1fbf09d551 \
  -c "import urllib.request; print(urllib.request.urlopen('http://mlflow:5000/health', timeout=5).read())"
```

画面はブラウザで `http://127.0.0.1:5000`(別の機体からは公開アドレス)を開く。

## 6. 停止

```bash
docker compose stop mlflow    # 止めるだけ(データは残る)
docker compose down           # コンテナと網への参加を消す(ボリュームは残る)
```

`docker compose down -v` はボリュームごと台帳と成果物を消す。復元の手段(8 節のバックアップ)が無い限り使わない。

## 7. 昇格とゲートウェイへの反映

- いつ: 最適化ジョブが新しい版を `@challenger` として登録した後(ジョブ側で自動登録した場合も含む)。
- なぜ: 本番で使う版(champion)を、評価で勝った版だけに切り替えるため。負けた版は本番に出さない。
- 自動登録との関係: front/jobs の optimize を `AUTO_REGISTER=1` で流すと(trigger の定時運転も同じ)、ジョブが登録に続けて同じゲートを通す。差の下限は front/jobs の `PROMOTE_MIN_DELTA`(既定 5。下の 2 の `--min-delta 5` と同じ値)である。勝てばその場で champion が替わり、`@challenger` の別名は消える。そのため 2 は、1 で `@challenger` が残っている時だけ行う(自動のゲートで却下された版は、同じ下限で 2 を流しても却下される)。
- どうやって(コマンドは `backend/ledger` で実行する):

```bash
# 1. 現状を見る(版の一覧と、どの版が @champion / @challenger か)
docker compose --profile promote run --rm promote status --name qa

# 2. ゲートを通す: challenger の点が champion の点 + min-delta 以上なら昇格する
#    終了コード 0 = 昇格、2 = 却下(据え置き)、1 = challenger が無い
docker compose --profile promote run --rm promote promote --name qa --min-delta 5

# 3. 新しい champion の gen_model(1 の status の gen= の欄)を見て、ゲートウェイの送り先を替えるかを決める
#    - 論理名(llm-std・llm-std-stg など。front/jobs が登録した版)なら、送り先は替えない
#    - 実体名(google/… など)で、../gateway/.env の SERVE_CHAT_MODEL と違う時だけ替える。
#      配信先の /v1/models にその id があることを確かめてから(9 節の 3)、SERVE_CHAT_MODEL / SERVE_CHAT_URL を直し、
#      litellm を作り直す(コマンドはパッケージのルートで実行)
#        docker compose --env-file backend/gateway/.env -f backend/gateway/compose.yaml up -d litellm
```

- `registry.py sync-litellm` は使わない。ゲートウェイの設定は環境変数を読む形(`models.yaml` の `os.environ/ROUTE_*`。compose が `.env` の `SERVE_*` から写す)で、`sync-litellm` が書き換える AUTO-SYNC 区画が無い。`sync-litellm` が持つ対応表(実体名 → 送り先)はこのパッケージの送り先と合わず、送り先に届かずに止まる。`promote` にはゲートウェイの設定も載せていない。送り先の切替は上の 3 の手順で行う。
- 送り先を替えるのは、champion の gen_model が実体名で、それが替わった時だけである。front/jobs が登録する版の gen_model は論理名(`llm-std`)なので、昇格しても送り先は替えない(論理名の中身は `../gateway/.env` の `SERVE_CHAT_*` が決める)。migrate で引き継いだ版は、gen_model が実体名のことがある。プロンプトと検索設定は Dify のアプリに手で写す(front/dify の手順)。
- `../gateway/.env` の `SERVE_JUDGE_*`・`SERVE_STG_*` が空の時は、判定 `sys-judge` と `llm-std-stg` も `SERVE_CHAT_*` と同じ実体を参照する。3 で `SERVE_CHAT_*` を替えると判定のモデルも替わるため、判定を据え置くなら先に `SERVE_JUDGE_URL` / `SERVE_JUDGE_MODEL` に今の値を入れる。
- 再起動の間はゲートウェイに短い断が出る。利用の少ない時間に行う。

## 8. バックアップと復元

- いつ: MLflow の版を上げる前と、定期(台帳は小さく、実測で約 90MB)。
- なぜ: sqlite の台帳はファイル 1 つで、壊れると実験の記録と昇格の履歴が失われる。
- どうやって: 書き込み中の写しを避けるため、止めてから写す。

```bash
B="${BACKUP_DIR:?退避先のディレクトリを BACKUP_DIR に入れる(パッケージの外)}"; install -d -m 700 "$B"
docker compose stop mlflow
docker run --rm --memory=1g --network none -v llmops-ledger_ledger-data:/mlflow:ro -v "$B":/backup \
  --entrypoint tar ghcr.io/mlflow/mlflow:v3.3.2@sha256:b166428a3ab479e396f14d671987a70b27741a8d9b22f9d69a559c1fbf09d551 \
  czf /backup/ledger-$(date +%Y%m%d).tgz -C /mlflow .
docker compose start mlflow
```

復元は、止めた状態で同じボリュームに `tar xzf` で戻す。既存の環境の台帳を引き継ぐ時は migrate の手順に従う。成果物の URI が `mlflow-artifacts:/` 形式であれば、置き場所が変わっても参照は壊れない。

## 9. 注意と運用上の制約

1. **サーバとクライアントの版差。** サーバは 3.3.2、ジョブ側のクライアント(front/jobs)は 3.17.1 である。この組み合わせでは、実験の記録・成果物の保存・Model Registry の登録と別名の付け替えに動作実績がある。それ以外の新しい機能(サーバ 3.3.2 に無い API を使う機能)は失敗しうる。サーバを上げる時は、8 節のバックアップを取ってから台帳の移行(`mlflow db upgrade sqlite:////mlflow/mlflow.db` を新しい版のイメージで実行)が要る。移行は戻せない。
2. **送り先の切替は LiteLLM の作り直しが要る。** LiteLLM は環境変数と設定ファイルを起動時に読むだけで、`.env` を直しても作り直すまで送り先は変わらない(7 節の 3)。
3. **送り先を替える前に配信を確かめる。** 新しい送り先の `/v1/models` にそのモデルが出ていることを確かめてから litellm を作り直す(退役したモデルの版を champion にしてしまった時の保険)。
4. **認証が無い。** MLflow 3.3.2 の既定の構成には利用者の認証が無く、届く人は誰でも記録の追加・削除ができる。公開範囲は `BIND_ADDR` と網の構成で絞る。
5. **sqlite は書き込みが 1 本ずつ。** ジョブが数本の使い方では問題は出ていない。多数のジョブから同時に書く運用にするなら、PostgreSQL に移す(この層の範囲外)。
6. **メモリ上限。** 統合メモリの機体では CPU だけのコンテナでも上限が無いと機体全体を巻き込むため、`MLFLOW_MEM_LIMIT`(既定 2g、実測は約 0.6GB)と `PROMOTE_MEM_LIMIT`(既定 1g)を必ず付けてある。

## 10. よくある失敗(症状 → 原因 → 対処)

| 症状 | 原因 | 対処 |
|---|---|---|
| `network llmops-backend declared as external, but could not be found` | backend の共有網が無い | パッケージの最上位で `scripts/net.sh` を実行する |
| `Bind for 127.0.0.1:5000 failed: port is already allocated` | 同じ機体で 5000 番を別のものが使っている | `.env` の `MLFLOW_PORT` を変える(front 側の `MLFLOW_URI` も合わせる) |
| `promote` で `No such image: llmops-jobs:1` | この機体にジョブのイメージが無い(取りに行かない設定) | front/jobs の手順でビルドするか `docker load` で運ぶ。タグが違うなら `JOBS_TAG` を合わせる |
| `promote` で `Connection refused` / 台帳に届かない | mlflow が動いていない、または `PROMOTE_MLFLOW_URI` が違う | `docker compose ps` で healthy を確かめる。既定の `http://mlflow:5000` のままにする |
| `promote promote` が `[gate] challenger 不在` で終了コード 1 になる | 自動登録(`AUTO_REGISTER=1`)のジョブがゲートを通し、昇格を済ませている(昇格すると `@challenger` の別名は消える) | 7 節の 1 で champion の版を確かめ、7 節の 3 に進む |
| `sync-litellm` が `AssertionError: BACKENDS に … のroutingが未定義` か `[sync-litellm] 中止: 送り先 … に届かない` で止まる | このパッケージでは使わない機能である。対応表がこのパッケージの送り先と合わず、ゲートウェイの設定にも AUTO-SYNC 区画が無い | `sync-litellm` は使わない。送り先の切替は 7 節の 3 の手順で行う |
| 昇格したのにゲートウェイの応答のモデルが変わらない | champion の gen_model が論理名(`llm-std`)で、送り先は元から替わらない。または実体名の版で、`.env` を直した後に LiteLLM を作り直していない | 論理名なら対処は不要(プロンプトは Dify のアプリに写す)。実体名なら 7 節の 3 を行う(`../gateway/.env` の `SERVE_CHAT_*` を直して litellm を作り直す) |
| クライアントで `404` / `Endpoint not found` | クライアント 3.17.1 の新しい機能がサーバ 3.3.2 に無い | 動作実績のある操作(記録・成果物・登録・別名)に限るか、9 節の 1 の手順でサーバを上げる |
