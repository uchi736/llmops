#!/usr/bin/env bash
# ==================================================================
# Dify の .env を作る
#
# いつ: フロントを初めて立てる時(env.local を書いた後)。
#       稼働中に env.local を直した時は --update(秘密は今の .env の値を引き継ぐ)。
# なぜ: 上流の .env.example には既知の既定値の秘密(difyai123456 等)が入っている。
#       そのまま使うと誰でも知っている鍵で動くので、乱数に置き換えた .env を作る。
#       上流の .env.example は変更しないので、上流の版を上げる時も差し替えるだけで済む。
# どうやって:
#   1. 上流の .env.example を写す
#   2. env.local(機体・フロントごとの値)で上書きする(.env.example に無い名前は末尾に足す)
#   3. 秘密が「空・CHANGE_ME・上流の既定値」のどれかなら乱数に置き換える
#      (env.local で別の値を書いた秘密はそのまま使う。既存の Dify からの移行用)
#   4. 組になる値を揃える(Weaviate の鍵・sandbox の鍵・Celery の接続 URL)
#   5. 上流の既定値の秘密や CHANGE_ME が残っていないか確かめ、権限 600 で書き出す
#
# 使い方:
#   ./make-env.sh                      # env.local → .env(既に .env があれば何もしない)
#   ./make-env.sh --update             # env.local を直した後。秘密は今の .env から引き継いで作り直す
#   ./make-env.sh --force              # 秘密も新しく作り直す(初回の起動前だけ。起動後に使うと
#                                      #   DB のパスワードが合わなくなり api が DB に接続できない)
#   ./make-env.sh --local FILE --out FILE   # 入力・出力の場所を変える(検証用)
#
# 秘密の値は画面に出さない(作った変数の名前だけ出す)。
# ==================================================================
set -euo pipefail
umask 077

HERE="$(cd "$(dirname "$0")" && pwd)"
EXAMPLE="$HERE/.env.example"
LOCAL="$HERE/env.local"
OUT="$HERE/.env"
FORCE=0
UPDATE=0

usage() { awk 'NR==1{next} /^#/{sub(/^# ?/, ""); print; next} {exit}' "$0"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --force) FORCE=1; shift ;;
    --update) UPDATE=1; shift ;;
    --local) LOCAL="$2"; shift 2 ;;
    --out) OUT="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "不明な引数: $1(--help で使い方)" >&2; exit 2 ;;
  esac
done

[ -f "$EXAMPLE" ] || { echo "上流の .env.example がありません: $EXAMPLE" >&2; exit 1; }
if [ ! -f "$LOCAL" ]; then
  echo "env.local がありません: $LOCAL" >&2
  echo "  cp \"$HERE/env.local.example\" \"$HERE/env.local\" として値を決めてから実行してください。" >&2
  exit 1
fi
if [ "$FORCE" -eq 1 ] && [ "$UPDATE" -eq 1 ]; then
  echo "--force と --update は同時に使えません" >&2; exit 2
fi
if [ "$UPDATE" -eq 1 ] && [ ! -f "$OUT" ]; then
  echo "--update の元になる .env がありません: $OUT(初回は引数なしで実行)" >&2; exit 1
fi
if [ -e "$OUT" ] && [ "$FORCE" -ne 1 ] && [ "$UPDATE" -ne 1 ]; then
  echo "既にあります: $OUT(上書きしない。env.local を直した時は --update)"
  exit 0
fi

OUT_DIR="$(dirname "$OUT")"
mkdir -p "$OUT_DIR"
TMP="$(mktemp "$OUT_DIR/.env.tmp.XXXXXX")"
trap 'rm -f "$TMP" "$TMP.n"' EXIT
cp "$EXAMPLE" "$TMP"

# ---- 小道具 ----
# 値を取り出す(同じ名前が複数あれば最後の行)
get_var() {
  K="$1" awk 'BEGIN{k=ENVIRON["K"]; v=""} index($0, k"=")==1 {v=substr($0, length(k)+2)} END{print v}' "$TMP"
}
# 値を置き換える(無ければ末尾に足す)。値はそのまま書く(引用符もそのまま)
set_var() {
  K="$1" V="$2" awk 'BEGIN{k=ENVIRON["K"]; v=ENVIRON["V"]; done=0}
    index($0, k"=")==1 { if (!done) { print k"="v; done=1 }; next }
    { print }
    END{ if (!done) print k"="v }' "$TMP" > "$TMP.n"
  mv "$TMP.n" "$TMP"
}
# 英数字だけの乱数(URL・.env に入れても崩れない)
rand_alnum() {
  local n="$1" s=""
  while [ "${#s}" -lt "$n" ]; do
    s="$s$(head -c 96 /dev/urandom | LC_ALL=C tr -dc 'A-Za-z0-9')"
  done
  printf '%s' "${s:0:$n}"
}
# 32 バイトの乱数を、詰め物(=)なしの base64url で(DIFY_AGENT_SERVER_SECRET_KEY の形式)
rand_b64url32() {
  head -c 32 /dev/urandom | base64 | tr -d '\n=' | tr '+/' '-_'
}

# ---- 2. env.local で上書き ----
LOCAL_NAMES=" "
while IFS= read -r line || [ -n "$line" ]; do
  line="${line%$'\r'}"
  case "$line" in ''|'#'*) continue ;; esac
  case "$line" in *=*) ;; *) echo "読めない行を飛ばします(名前=値 ではない): ${line%%=*}" >&2; continue ;; esac
  name="${line%%=*}"
  name="$(printf '%s' "$name" | tr -d '[:space:]')"
  value="${line#*=}"
  if ! printf '%s' "$name" | grep -Eq '^[A-Za-z_][A-Za-z0-9_]*$'; then
    echo "読めない名前を飛ばします: $name" >&2; continue
  fi
  set_var "$name" "$value"
  LOCAL_NAMES="$LOCAL_NAMES$name "
done < "$LOCAL"

is_local() { case "$LOCAL_NAMES" in *" $1 "*) return 0 ;; *) return 1 ;; esac; }

# ---- 2b. --update: 秘密を今の .env から引き継ぐ(env.local で実値を書いたものは env.local が勝つ) ----
# 組になる値(Weaviate の許可鍵・CODE_EXECUTION_API_KEY・CELERY_BROKER_URL)は引き継いだ元の値から 4. で作り直す
KEEP_NAMES="SECRET_KEY INIT_PASSWORD DB_PASSWORD REDIS_PASSWORD WEAVIATE_API_KEY SANDBOX_API_KEY
  PLUGIN_DAEMON_KEY PLUGIN_DIFY_INNER_API_KEY DIFY_AGENT_API_TOKEN DIFY_AGENT_SERVER_SECRET_KEY
  DIFY_AGENT_LOCAL_SANDBOX_AUTH_TOKEN"
KEPT=""
if [ "$UPDATE" -eq 1 ]; then
  for n in $KEEP_NAMES; do
    lv="$(get_var "$n")"
    if is_local "$n" && [ -n "$lv" ] && [ "$lv" != "CHANGE_ME" ]; then continue; fi
    old="$(K="$n" awk 'BEGIN{k=ENVIRON["K"]; v=""} index($0, k"=")==1 {v=substr($0, length(k)+2)} END{print v}' "$OUT")"
    if [ -n "$old" ]; then
      set_var "$n" "$old"
      KEPT="$KEPT $n"
    fi
  done
fi

# ---- 3. 既知の既定値の秘密を乱数に置き換える ----
# 名前|上流の既定値(.env.example または docker-compose.yaml の ${...:-既定})|乱数の形
# 既定値が空のものは「空なら作る」。
SECRETS='
SECRET_KEY||alnum48
INIT_PASSWORD||alnum24
DB_PASSWORD|difyai123456|alnum32
REDIS_PASSWORD|difyai123456|alnum32
WEAVIATE_API_KEY|WVF5YThaHlkYwhGUSmCRgsX3tD5ngdN8pkih|alnum40
SANDBOX_API_KEY|dify-sandbox|alnum40
PLUGIN_DAEMON_KEY|lYkiYYT6owG+71oLerGzA7GXCgOT++6ovaezWAjpCjf+Sjc3ZtU+qUEi|alnum48
PLUGIN_DIFY_INNER_API_KEY|QaHbTe77CtuXmsfyhR7+vRjI/+XbV1AaFy691iy+kGDv2Jvy0/eAh8Y1|alnum48
DIFY_AGENT_API_TOKEN|dify-agent-run-token-for-dev-only|alnum48
DIFY_AGENT_SERVER_SECRET_KEY|MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY|b64url32
DIFY_AGENT_LOCAL_SANDBOX_AUTH_TOKEN||alnum48
'
GENERATED=""
while IFS='|' read -r name default kind; do
  [ -n "$name" ] || continue
  cur="$(get_var "$name")"
  if [ -z "$cur" ] || [ "$cur" = "CHANGE_ME" ] || [ "$cur" = "$default" ]; then
    case "$kind" in
      alnum24) new="$(rand_alnum 24)" ;;   # INIT_PASSWORD は 30 文字以内(Dify の制約)
      alnum32) new="$(rand_alnum 32)" ;;
      alnum40) new="$(rand_alnum 40)" ;;
      alnum48) new="$(rand_alnum 48)" ;;
      b64url32) new="$(rand_b64url32)" ;;
      *) echo "内部エラー: 形が不明 $kind" >&2; exit 1 ;;
    esac
    set_var "$name" "$new"
    GENERATED="$GENERATED $name"
  fi
done <<EOF_SECRETS
$SECRETS
EOF_SECRETS

# ---- 4. 組になる値を揃える(env.local で明示した実値はそのまま) ----
needs_follow() {  # 名前: env.local で実値を書いていなければ 0
  local v; v="$(get_var "$1")"
  if is_local "$1" && [ -n "$v" ] && [ "$v" != "CHANGE_ME" ]; then return 1; fi
  return 0
}
if needs_follow WEAVIATE_AUTHENTICATION_APIKEY_ALLOWED_KEYS; then
  set_var WEAVIATE_AUTHENTICATION_APIKEY_ALLOWED_KEYS "$(get_var WEAVIATE_API_KEY)"
fi
if needs_follow CODE_EXECUTION_API_KEY; then
  set_var CODE_EXECUTION_API_KEY "$(get_var SANDBOX_API_KEY)"
fi
if needs_follow CELERY_BROKER_URL; then
  set_var CELERY_BROKER_URL "redis://$(get_var REDIS_USERNAME):$(get_var REDIS_PASSWORD)@$(get_var REDIS_HOST):$(get_var REDIS_PORT)/1"
fi
# INIT_PASSWORD の長さの確認(31 文字以上だと初期化画面で通らない)
ip="$(get_var INIT_PASSWORD)"
if [ "${#ip}" -gt 30 ]; then echo "INIT_PASSWORD は 30 文字以内にしてください(env.local)" >&2; exit 1; fi

# ---- 5. 残っていないか確かめる ----
KNOWN_DEFAULTS='difyai123456
WVF5YThaHlkYwhGUSmCRgsX3tD5ngdN8pkih
lYkiYYT6owG+71oLerGzA7GXCgOT++6ovaezWAjpCjf+Sjc3ZtU+qUEi
QaHbTe77CtuXmsfyhR7+vRjI/+XbV1AaFy691iy+kGDv2Jvy0/eAh8Y1
dify-agent-run-token-for-dev-only
MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY'
bad=0
while IFS= read -r d; do
  [ -n "$d" ] || continue
  hits="$(grep -v '^[[:space:]]*#' "$TMP" | grep -F -- "$d" | cut -d= -f1 | tr '\n' ' ' || true)"
  if [ -n "$hits" ]; then echo "上流の既定値の秘密が残っています: $hits" >&2; bad=1; fi
done <<EOF_KNOWN
$KNOWN_DEFAULTS
EOF_KNOWN
for n in SANDBOX_API_KEY CODE_EXECUTION_API_KEY; do
  if [ "$(get_var "$n")" = "dify-sandbox" ]; then echo "上流の既定値の秘密が残っています: $n" >&2; bad=1; fi
done
left="$(grep -v '^[[:space:]]*#' "$TMP" | grep -E '=CHANGE_ME$' | cut -d= -f1 | tr '\n' ' ' || true)"
if [ -n "$left" ]; then echo "CHANGE_ME が残っています: $left" >&2; bad=1; fi
[ "$bad" -eq 0 ] || { echo "中止しました(.env は作っていません)" >&2; exit 1; }

chmod 600 "$TMP"
mv "$TMP" "$OUT"
trap - EXIT

get_out() { K="$1" awk 'BEGIN{k=ENVIRON["K"]} index($0, k"=")==1 {v=substr($0, length(k)+2)} END{print v}' "$OUT"; }
echo "作成: $OUT(権限 600)"
echo "  乱数で作った秘密:${GENERATED:- なし}"
[ -z "$KEPT" ] || echo "  今の .env から引き継いだ秘密:$KEPT"
for n in COMPOSE_PROJECT_NAME FRONT_NET BIND_ADDR EXPOSE_NGINX_PORT EXPOSE_NGINX_SSL_PORT VECTOR_STORE COMPOSE_PROFILES; do
  printf '  %s=%s\n' "$n" "$(get_out "$n")"
done
echo "次: README「初回の起動」の手順へ(INIT_PASSWORD は初回の管理者登録で使う。値は自分の端末で .env を開いて見る)"
