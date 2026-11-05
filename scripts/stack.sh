#!/usr/bin/env bash
# パッケージ全体の操作の入口。層ごとの compose の呼び方の違い(--env-file・重ね合わせ・作業ディレクトリ)をここで吸収する。
#
# 使い方(パッケージのルートで):
#   scripts/stack.sh init                  網を作り、各層の .env を作る(秘密は乱数)
#   scripts/stack.sh config [層...]        compose の設定を検証する(起動しない)
#   scripts/stack.sh up <層...>            起動する。層: gateway ledger monitoring langfuse jobs dify
#                                          まとめ: backend(=gateway ledger monitoring)、front(=langfuse jobs dify)
#   scripts/stack.sh keys [フロント名]     ゲートウェイにフロントのチームと仮想キーを作る。このパッケージのフロント
#                                          (front/jobs/.env の FRONT_NAME、無ければ front-a)の時だけ front/jobs/.env にも入れる
#   scripts/stack.sh ps | check            状態の一覧 / 各層の死活の確認
#   scripts/stack.sh stop <層...>          停止する(データは残す。down -v はこのスクリプトでは行わない)
#
# 配信層(backend/serve)は GPU を使うためこのスクリプトでは起動しない。backend/serve/scripts/up-serial.sh で
# 1 つずつ起動する(同時の cold-start で GPU メモリが不足するのを避けるため)。
#
# 設定(.env に書いて保存する。同じ名前のシェルの変数を付けて実行すると、その回だけ上書きする):
#   BACKEND_SAME_HOST  front/langfuse/.env に書く。1(既定)なら langfuse と jobs を backend 網にも参加させる(同じ機体)。
#                      0 なら参加させず、各層の宛先を http://<backend の機体>:<port> にしておく(README 5 節)。
#                      Dify はこの値を見ない。Dify の参加は front/dify/env.local の COMPOSE_FILE で決まる
#                      (既定では plugin_daemon だけが backend 網に入る。front/dify/README.md 5 節)。
#   GATEWAY_TRACE_NET  backend/gateway/.env に書く。1 なら gateway に compose.trace-net.yaml を重ねる
#                      (中央の Langfuse に送る方式で、その Langfuse が同じ機体のフロント網にある時。
#                      backend/gateway/README.md 5.7)。既定 0。
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

envval() { # envval <file> <name> : .env から値を読む(実行しない・表示しない用途)。名前やファイルが無ければ空を返す
  { grep -E "^[[:space:]]*$2=" "$1" 2>/dev/null || true; } | tail -n1 | cut -d= -f2- | sed -e 's/^"//' -e 's/"$//'
}

SAME="${BACKEND_SAME_HOST:-$(envval "$ROOT/front/langfuse/.env" BACKEND_SAME_HOST)}"; SAME="${SAME:-1}"

dc() { # dc <層> <compose の引数...>
  local L="$1"; shift
  case "$L" in
    gateway)    local o=(); [ "$(envval "$ROOT/backend/gateway/.env" GATEWAY_TRACE_NET)" = 1 ] && o=(-f backend/gateway/compose.trace-net.yaml)
                (cd "$ROOT" && docker compose --env-file backend/gateway/.env -f backend/gateway/compose.yaml "${o[@]}" "$@") ;;
    ledger)     (cd "$ROOT/backend/ledger" && docker compose --env-file .env -f compose.yaml "$@") ;;
    monitoring) local o=(); [ "$(envval "$ROOT/backend/monitoring/.env" MONITORING_PROBE_FRONT)" = 1 ] && o=(-f compose.probe-front.yaml)
                (cd "$ROOT/backend/monitoring" && docker compose --env-file .env -f compose.yaml "${o[@]}" "$@") ;;
    serve)      local o=(); [ "$(envval "$ROOT/backend/serve/.env" GPU_MEMORY_MODE)" = discrete ] && o=(-f compose.gpu-ids.yaml)
                (cd "$ROOT/backend/serve" && docker compose --env-file .env -f compose.yaml "${o[@]}" "$@") ;;
    langfuse)   local o=(); [ "$SAME" = 1 ] && o=(-f compose.backend-net.yaml)
                (cd "$ROOT/front/langfuse" && docker compose --env-file .env -f compose.yaml "${o[@]}" "$@") ;;
    jobs)       local o=(); [ "$SAME" = 1 ] && o=(-f compose.backend-net.yaml)
                (cd "$ROOT/front/jobs" && docker compose --env-file ../langfuse/.env --env-file .env -f compose.yaml "${o[@]}" "$@") ;;
    dify)       (cd "$ROOT/front/dify" && docker compose "$@") ;;   # 重ね合わせは .env の COMPOSE_FILE(BACKEND_SAME_HOST は効かない)
    *) echo "不明な層: $L" >&2; exit 2 ;;
  esac
}

expand() { local out=(); for a in $*; do case "$a" in
  backend) out+=(gateway ledger monitoring) ;; front) out+=(langfuse jobs dify) ;; *) out+=("$a") ;; esac; done; echo "${out[@]}"; }

nets() { # 各層の .env の網の名前で網を作る
  local b f
  b="$(envval "$ROOT/backend/gateway/.env" BACKEND_NET)"; f="$(envval "$ROOT/front/langfuse/.env" FRONT_NET)"
  BACKEND_NET="${b:-llmops-backend}" FRONT_NET="${f:-llmops-front-a}" "$ROOT/scripts/net.sh"
}

cmd="${1:-}"; shift || true
case "$cmd" in
  init)
    "$ROOT/scripts/gen-env.sh"
    nets ;;
  config)
    for L in $(expand "${@:-backend serve front}"); do
      if dc "$L" config -q 2>/tmp/stack-config.$$; then echo "OK   $L"; else echo "NG   $L"; sed 's/^/     /' /tmp/stack-config.$$; fi
    done; rm -f /tmp/stack-config.$$ ;;
  up)
    [ $# -gt 0 ] || { echo "層を指定する(例: scripts/stack.sh up backend)" >&2; exit 2; }
    nets
    for L in $(expand "$@"); do
      case "$L" in
        serve) echo "配信層は backend/serve/scripts/up-serial.sh で起動する(GPU のため 1 つずつ)" >&2; exit 2 ;;
        monitoring) (cd "$ROOT/backend/monitoring" && ./scripts/render-targets.sh) ;;
        jobs) # データのディレクトリを先に利用者の権限で作る(無いまま起動すると Docker が root 所有で作り、評価セットを置けなくなる)
              for v in EVALSET_DIR DATA_DIR OUT_DIR; do d="$(envval "$ROOT/front/jobs/.env" "$v")"; case "$v" in EVALSET_DIR) d="${d:-./evalsets}";; DATA_DIR) d="${d:-./data}";; OUT_DIR) d="${d:-./out}";; esac
                (cd "$ROOT/front/jobs" && mkdir -p "$d"); done
              dc jobs build trigger ;;
      esac
      echo "== 起動: $L"
      case "$L" in
        ledger) dc ledger up -d mlflow ;;
        jobs)   dc jobs up -d trigger ;;
        *)      dc "$L" up -d ;;
      esac
    done ;;
  keys)
    # front/jobs/.env は機体に 1 つ(このパッケージのフロントの物)なので、別のフロントのキーで上書きしない
    JE="$ROOT/front/jobs/.env"; OWN="$(envval "$JE" FRONT_NAME)"; OWN="${OWN:-front-a}"
    F="${1:-$OWN}"
    (cd "$ROOT" && backend/gateway/scripts/bootstrap-keys.sh "$F")
    KF="$ROOT/backend/gateway/secrets/$F.keys.env"
    if [ -f "$KF" ]; then
      k="$(envval "$KF" GATEWAY_API_KEY_JOBS)"
      if [ -n "$k" ] && [ "$F" = "$OWN" ] && [ -f "$JE" ]; then
        # キーの値はコマンドの引数に載せない(ps や /proc/<pid>/cmdline から見えるため)。環境変数で渡す
        GW_KEY="$k" python3 - "$JE" <<'PY'
import os, re, sys
p = sys.argv[1]
k = os.environ["GW_KEY"]
s = open(p, encoding="utf-8").read()
s, n = re.subn(r"(?m)^GATEWAY_API_KEY=.*$", lambda m: "GATEWAY_API_KEY=" + k, s)
if n == 0:  # 行が無ければ末尾に足す
    s = s + ("" if s.endswith("\n") or not s else "\n") + "GATEWAY_API_KEY=" + k + "\n"
open(p, "w", encoding="utf-8").write(s)
PY
        echo "front/jobs/.env の GATEWAY_API_KEY に $F-jobs のキーを入れた(値は表示しない)"
      elif [ -n "$k" ]; then
        echo "$F はこのパッケージのフロント($OWN。front/jobs/.env の FRONT_NAME)と違うので、front/jobs/.env には書き込まない"
        echo "$KF の GATEWAY_API_KEY_JOBS を、そのフロントの front/jobs/.env の GATEWAY_API_KEY に写す"
      fi
      echo "Dify に登録するキーは $KF の GATEWAY_API_KEY_DIFY(評価用アプリは GATEWAY_API_KEY_DIFY_EVAL)"
      echo "Langfuse の評価器(LLM 接続)に登録するキーは $KF の GATEWAY_API_KEY_JOBS(sys-judge を使える)"
    fi ;;
  ps)
    for L in gateway ledger monitoring serve langfuse jobs dify; do echo "== $L"; dc "$L" ps --format 'table {{.Service}}\t{{.State}}\t{{.Status}}' 2>/dev/null || true; done ;;
  check)
    # 宛先は層ごとの .env の公開アドレスとポートから作る(公開アドレスは層ごとに別に持つため)
    addr() { # addr <.env> <アドレスの変数...> : 最初に値のある変数を使う。空と 0.0.0.0 は 127.0.0.1 で問い合わせる
      local e="$1" v="" n; shift
      for n in "$@"; do v="$(envval "$e" "$n")"; [ -n "$v" ] && break; done
      case "$v" in ""|0.0.0.0) echo 127.0.0.1 ;; *) echo "$v" ;; esac
    }
    chk() { # chk <名前> <.env> <ポートの変数> <既定のポート> <パス> <アドレスの変数...>
      local name="$1" e="$2" pv="$3" pd="$4" path="$5" p url code; shift 5
      if [ ! -f "$e" ]; then printf '%-12s %-4s %s\n' "$name" "-" "${e#"$ROOT"/} なし(この機体では立てていない)"; return 0; fi
      p="$(envval "$e" "$pv")"; url="http://$(addr "$e" "$@"):${p:-$pd}$path"
      code="$(curl -s -o /dev/null -m 5 -w '%{http_code}' "$url" || true)"
      printf '%-12s %-4s %s\n' "$name" "$code" "$url"
    }
    chk gateway    "$ROOT/backend/gateway/.env"    LITELLM_PORT      4000 /health/liveliness BIND_ADDR
    chk ledger     "$ROOT/backend/ledger/.env"     MLFLOW_PORT       5000 /health            BIND_ADDR
    chk prometheus "$ROOT/backend/monitoring/.env" PROMETHEUS_PORT   9090 /-/ready           PROMETHEUS_BIND_ADDR
    chk grafana    "$ROOT/backend/monitoring/.env" GRAFANA_PORT      3001 /api/health        GRAFANA_BIND_ADDR BIND_ADDR
    chk langfuse   "$ROOT/front/langfuse/.env"     LANGFUSE_PORT     3000 /api/public/health BIND_ADDR
    chk dify       "$ROOT/front/dify/.env"         EXPOSE_NGINX_PORT 80   /console/api/ping  BIND_ADDR
    ;;
  stop)
    [ $# -gt 0 ] || { echo "層を指定する" >&2; exit 2; }
    for L in $(expand "$@"); do echo "== 停止: $L"; dc "$L" stop; done ;;
  *) sed -n '2,20p' "$0"; exit 2 ;;
esac
