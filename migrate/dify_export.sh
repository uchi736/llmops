#!/usr/bin/env bash
# Dify のアプリ DSL・ナレッジの原本・カスタムツール定義を書き出す(読み取りのみ)。
#
# いつ: 移行元の Dify から、移行先(新しいフロント)の Dify へアプリとナレッジを移すとき。
# なぜ: DSL の書き出しは Dify 自身の処理(AppDslService.export_dsl)を使うのが最も確実なため。
#       画面の「DSL をエクスポート」と同じ処理を、全アプリ分まとめて行う。
# どうやって: 稼働中の dify-api コンテナの中で Flask のアプリ文脈を作り、dify_export_inner.py を流し込む。
#       中の処理は DB を読み取り専用(default_transaction_read_only=on)で開き、commit しない。
#       結果は標準出力へ tar で流し、ホスト側で展開する(コンテナの中には何も書かない)。
#
# 使い方:
#   migrate/dify_export.sh --container <dify-api のコンテナ名> --out migrate/export/dify [--app-source both|draft|published]
#                          [--no-documents] [--no-segments] [--tenant <tenant id>]
#   例(コンテナ名は移行元の docker ps で確かめる): migrate/dify_export.sh --container dify-api-1 --out migrate/export/dify
set -euo pipefail
umask 077  # 書き出しは業務の文書・鍵のハッシュを含むので本人だけが読めるようにする

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONTAINER=""
OUT=""
TIMEOUT="${DIFY_EXPORT_TIMEOUT:-3600}"
INNER=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --container) CONTAINER="$2"; shift 2 ;;
    --out) OUT="$2"; shift 2 ;;
    --app-source|--tenant) INNER+=("$1" "$2"); shift 2 ;;
    --no-documents|--no-segments) INNER+=("$1"); shift ;;
    -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
    *) echo "不明な引数: $1" >&2; exit 2 ;;
  esac
done
[[ -n "$CONTAINER" && -n "$OUT" ]] || { echo "--container と --out は必須" >&2; exit 2; }
docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null | grep -q true \
  || { echo "コンテナ $CONTAINER が動いていない" >&2; exit 2; }

mkdir -p "$OUT"
PART="$OUT/.dify-export.tar.part"
trap 'rm -f "$PART"' EXIT
echo "[dify] $CONTAINER の中で書き出す(読み取り専用。数分かかることがある)" >&2
# -i で標準入力からスクリプトを渡す(-t は付けない: 標準出力に tar を流すため)
docker exec -i -w /app/api "$CONTAINER" timeout "$TIMEOUT" python - "${INNER[@]}" \
  < "$HERE/dify_export_inner.py" > "$PART"
tar -xf "$PART" -C "$OUT"
rm -f "$PART"
python3 - "$OUT/manifest.json" <<'PY'
import json, sys
m = json.load(open(sys.argv[1], encoding="utf-8"))
print("[dify] 書き出し件数:", ", ".join(f"{k}={v}" for k, v in m["counts"].items()), file=sys.stderr)
PY
echo "[dify] 出力: $OUT(manifest.json / MANUAL.md / tenants/<id>/...)" >&2
