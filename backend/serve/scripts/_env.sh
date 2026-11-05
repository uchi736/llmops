# shellcheck shell=bash
# scripts/ の共通処理(source して使う。単体では実行しない)。
#   env_get KEY [既定値]  … シェルの環境変数 > ENV_FILE(.env)> 既定値 の順で値を返す。
#                           docker compose の変数展開と同じ優先順位。.env は実行(source)しない。
#   die / info            … 表示用

die()  { printf '[serve] エラー: %s\n' "$*" >&2; exit 1; }
info() { printf '[serve] %s\n' "$*"; }

env_get() {
  local key="$1" def="${2-}" line val
  if [ -n "${!key-}" ]; then
    printf '%s' "${!key}"
    return 0
  fi
  if [ -n "${ENV_FILE:-}" ] && [ -f "$ENV_FILE" ]; then
    line="$(grep -E "^[[:space:]]*(export[[:space:]]+)?${key}=" "$ENV_FILE" | tail -n 1 || true)"
    if [ -n "$line" ]; then
      val="${line#*=}"
      case "$val" in
        \"*\"*) val="${val#\"}"; val="${val%%\"*}" ;;   # "値" の形
        \'*\'*) val="${val#\'}"; val="${val%%\'*}" ;;   # '値' の形
        *)      val="${val%%[[:space:]]#*}" ;;          # 値 # コメント の形
      esac
      val="$(printf '%s' "$val" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
      if [ -n "$val" ]; then
        printf '%s' "$val"
        return 0
      fi
    fi
  fi
  printf '%s' "$def"
}
