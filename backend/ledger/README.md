# 本社の集計閲覧用 MLflow

## 1. 目的と位置付け

評価台帳の正本は `backend/evaluation` の SQLite にある。MLflow には本社が明示的に転記した集計値を表示する。領域のプロンプト、明細、DSPy・Optuna の記録は各フロント内に置く。既存の MLflow データは自動移動・削除しない。旧環境からの引継ぎは保存内容と参照権限を先に確認する。

## 2. 作業の索引

起動と確認は第3〜5節、停止は第6節、共通モデルの承認は第7節、移行前の退避と版更新は第8〜9節を参照。

## 3. 前提

本社機のループバックと専用網 `llmops-ledger-private` だけで利用する。フロントの共有網への接続と外部ホストへの公開は行わない。旧 `BIND_ADDR` と `BACKEND_NET` は無効。ポートと Host・Origin の許可先は `.env.example` を参照。

## 4. 起動

新規導入時はリポジトリ直下で次を実行する。既存 DB の版を更新する際は先に第8〜9節の手順を実施する。

```bash
scripts/gen-env.sh ledger
cd backend/ledger
docker compose config -q
docker compose up -d mlflow
```

## 5. 確認

```bash
docker compose ps
curl -fsS http://127.0.0.1:5000/health
curl -fsS -H 'Content-Type: application/json' -d '{}' http://127.0.0.1:5000/api/2.0/mlflow/experiments/search
```

## 6. 停止

```bash
docker compose stop mlflow    # 止めるだけ(データは残る)
docker compose down           # コンテナと網への参加を消す(ボリュームは残る)
```

`docker compose down -v` はボリュームごと台帳と成果物を消す。復元の手段(8 節のバックアップ)が無い限り使わない。

## 7. 共通モデルの承認と領域内の昇格

`front/jobs` の `registry promote` は領域のアプリ・ノード内で採用版を更新する。共通モデルの採否は本社の評価台帳で判断する。[実行手順](../../docs/model-switch-runbook.md) の `project` は明示した評価の集計値だけを転記する。失敗しても台帳の判定や配信先は変わらない。

## 8. バックアップと復元

- いつ: MLflow の版を上げる前と、定期(台帳は小さく、実測で約 90MB)。
- なぜ: sqlite の台帳はファイル 1 つで、壊れると実験の記録と昇格の履歴が失われる。
- どうやって: 書き込み中の写しを避けるため、止めてから写す。

```bash
B="${BACKUP_DIR:?退避先のディレクトリを BACKUP_DIR に入れる(パッケージの外)}"; install -d -m 700 "$B"
docker compose stop mlflow
docker run --rm --memory=1g --network none -v llmops-ledger_ledger-data:/mlflow:ro -v "$B":/backup \
  --entrypoint tar ghcr.io/mlflow/mlflow:v3.18.0@sha256:257204c77980b0f3450a26eb6089e487603fcdd4509529eadaf88f90669f5c13 \
  czf /backup/ledger-$(date +%Y%m%d).tgz -C /mlflow .
docker compose start mlflow
```

復元は、止めた状態で同じボリュームに `tar xzf` で戻す。既存の環境の台帳を引き継ぐ時は migrate の手順に従う。成果物の URI が `mlflow-artifacts:/` 形式であれば、置き場所が変わっても参照は壊れない。

## 9. 注意と運用上の制約

1. **サーバとクライアントの版差、版の上げ方。** サーバは 3.18.0、ジョブ側のクライアント(front/jobs)は 3.17.1 である。古いクライアント 3.3.2 からの記録・成果物・トレース・Model Registry の読み出しも、3.18.0 のサーバで通ることを確かめた(2026-11-28)。サーバを上げる時は、次の順で行う。台帳の移行は戻せない(戻す時は、手順 2 の退避をボリュームに戻し、compose を前の版に戻す)。
   1. 退避の写しを別のボリュームに戻し、新しい版のイメージで手順 3〜4 を先に試す(本番とは別の名前、公開しない網で)。
   2. `docker compose stop mlflow` で止め、8 節の形でボリュームを tar に固める。
   3. 新しい版のイメージで台帳を移行する: `docker run --rm --network none -v llmops-ledger_ledger-data:/mlflow --entrypoint mlflow <新しいイメージ> db upgrade sqlite:////mlflow/mlflow.db`(3.3.2 → 3.18.0 は 5 秒、台帳は 13MB → 18MB)。
   4. `compose.yaml` のイメージを新しい版と digest に直し、`docker compose up -d mlflow`。5 節の確認に加え、利用側が使う宛先の名前のそれぞれから API を 1 回呼ぶ(9 節の 7)。
2. **送り先の切替は LiteLLM の作り直しが要る。** LiteLLM は環境変数と設定ファイルを起動時に読むだけで、`.env` を直しても作り直すまで送り先は変わらない(7 節)。
3. **送り先を替える前に配信を確かめる。** 新しい送り先の `/v1/models` にそのモデルが出ていることを確かめてから litellm を作り直す。
4. **認証を入れていない。** この構成には利用者の認証が無く、届く人は誰でも記録の追加・削除ができる(3.18.0 には basic-auth と役割ごとの権限があるが、使っていない)。公開範囲は ループバックと専用網で絞る。
5. **sqlite は書き込みが 1 本ずつ。** ジョブが数本の使い方では問題は出ていない。多数のジョブから同時に書く運用にするなら、PostgreSQL に移す(この層の範囲外)。
6. **メモリ上限。** 統合メモリの機体では CPU だけのコンテナでも上限が無いと機体全体を巻き込むため、`MLFLOW_MEM_LIMIT`(既定 4g。実測は 3.18.0 で約 2.1〜2.6GB。画面からの評価などを流すジョブの処理が 9 個常駐するためで、3.3.2 は約 0.6GB だった。2g のままだと上限に張り付く)を必ず付けてある。
7. **受け付ける宛先の名前(3.5 以降)。** サーバは要求の Host ヘッダーを確かめ、`--allowed-hosts` の一覧に無い名前で来た API を 403(`Invalid Host header - possible DNS rebinding attack detected`)で断る。何も指定しないと、localhost と 10.*・172.16〜31.*・192.168.* だけが通り、コンテナの別名(`mlflow:5000`)と Tailscale のアドレス(100.*)は断られる。`/health` はこの確認の外なので、healthy のまま API だけ使えない状態になる。`.env` の `MLFLOW_ALLOWED_HOSTS` に、利用側が使う名前とアドレスをすべて入れる。画面からの書き込みは Origin も確かめるので、画面を開く URL を `MLFLOW_CORS_ORIGINS` に入れる(空なら `http://127.0.0.1:<MLFLOW_PORT>`)。
8. **画面が大きく変わった(3.18.0)。** 左上で GenAI と Model training を切り替える。登録モデルは AI Registry の下にある。3.3.2 の画面で作った手順書の画面写真は合わない。

## 10. よくある失敗(症状 → 原因 → 対処)

| 症状 | 原因 | 対処 |
|---|---|---|
| `Bind for 127.0.0.1:5000 failed: port is already allocated` | 同じ機体で 5000 番を別のものが使っている | `.env` の `MLFLOW_PORT` を変える |
| クライアントで `404` / `Endpoint not found` | クライアントの新しい機能がサーバの版に無い(サーバ 3.18.0 より新しいクライアントを使った時) | 動作実績のある操作(記録・成果物・登録・別名)に限るか、9 節の 1 の手順でサーバを上げる |
| クライアントや画面で `403` / `Invalid Host header - possible DNS rebinding attack detected`(`docker compose ps` は healthy) | その宛先の名前が `MLFLOW_ALLOWED_HOSTS` に無い | `.env` の `MLFLOW_ALLOWED_HOSTS` に名前を足し(ポート付きは `名前:*`)、`docker compose up -d mlflow` で作り直す(9 節の 7) |
| 画面で保存や削除だけが `403` / `Cross-origin request blocked` | 画面を開いた URL が `MLFLOW_CORS_ORIGINS` に無い | `.env` の `MLFLOW_CORS_ORIGINS` にその URL を足して作り直す |
| mlflow が遅い、または止まって起き直す(`docker inspect` の OOMKilled が true) | メモリ上限が足りない(3.18.0 は約 2.1〜2.6GB を使う) | `.env` の `MLFLOW_MEM_LIMIT` を 4g 以上にして作り直す(9 節の 6) |
