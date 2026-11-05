#!/usr/bin/env bash
# migrate の python スクリプトを一時コンテナ(python:3.12-slim)で動かす。
#
# いつ: 作業する機体に python3 が無いとき、または機体の python を汚したくないとき。
#       (スクリプトは標準ライブラリだけで書いてあるので、python3.10 以上があればホストで直接動かしてもよい)
# なぜ: CPU と GPU がメモリを共有する機体では、CPU だけのコンテナにもメモリ上限が要る(上限が無いと他のジョブを巻き込んで落とし得る)。
#       ここでは --memory を必ず付け、終わったら消す(--rm)。
# どうやって: いまいるディレクトリを /work に、migrate を /migrate(読み取り専用)に載せて実行する。
#       env ファイル・書き出し先はいまいるディレクトリからの相対パスで渡すこと(/work の外は見えない)。
#
# 使い方:
#   migrate/run.sh langfuse_export.py --src-env migrate/source-langfuse.env --host http://127.0.0.1:3000 --out migrate/export/langfuse
#   migrate/run.sh mlflow_import.py --dst-env migrate/backend-mlflow.env --in migrate/export/mlflow --apply
# 環境変数:
#   MIGRATE_PYTHON_IMAGE  使うイメージ(既定は下の固定版。導入時のみ外部から取得)
#   MIGRATE_NETWORK       コンテナの網(既定 host: ホストの 127.0.0.1:<port> に届くようにする)
#   MIGRATE_MEM_LIMIT     メモリ上限(既定 1g)
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMAGE="${MIGRATE_PYTHON_IMAGE:-python:3.12.13-slim@sha256:423ed6ab25b1921a477529254bfeeabf5855151dc2c3141699a1bfc852199fbf}"
NET="${MIGRATE_NETWORK:-host}"
MEM="${MIGRATE_MEM_LIMIT:-1g}"

[[ $# -ge 1 ]] || { sed -n '2,17p' "$0"; exit 2; }
SCRIPT="$1"; shift
case "$SCRIPT" in
  langfuse_export.py|langfuse_import.py|mlflow_export.py|mlflow_import.py|dify_import.py) ;;
  *) echo "run.sh で動かせるのは langfuse_*/mlflow_*/dify_import.py だけ(dify_export.sh・litellm_db_*.sh はホストで直接動かす)" >&2; exit 2 ;;
esac

exec docker run --rm -i \
  --memory="$MEM" --network "$NET" \
  -u "$(id -u):$(id -g)" \
  -e PYTHONDONTWRITEBYTECODE=1 -e PYTHONUNBUFFERED=1 \
  -v "$HERE:/migrate:ro" -v "$PWD:/work" -w /work \
  "$IMAGE" python -I "/migrate/$SCRIPT" "$@"
