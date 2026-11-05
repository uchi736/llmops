#!/usr/bin/env bash
# Prometheus の収集先ファイル(prometheus/targets/*.json)と LiteLLM 用の鍵ファイルを作る。
#   いつ: 初回の起動前(必須)と、収集先を変えた時(.env の SCRAPE_*_TARGETS を直した後)。
#   なぜ: 収集先は環境ごとに違うため prometheus.yml に書かず、file_sd で読ませる。
#         Prometheus は作り直したファイルを再起動なしで 1 分以内に読み直す。
#   使い方: scripts/render-targets.sh              # 層の .env(無ければ既定値)から作る
#           ENV_FILE=/path/to/.env scripts/render-targets.sh
#           SCRAPE_VLLM_TARGETS=vllm-chat=host.docker.internal:8000 scripts/render-targets.sh   # 環境変数が .env より優先
#             (この形は一時的。scripts/stack.sh up は .env の値で作り直すので、残す値は .env に書く)
#
# 値の書き方(SCRAPE_VLLM_TARGETS / SCRAPE_LITELLM_TARGETS、カンマ区切り):
#   host:port            instance ラベル = host(例: vllm-chat:8000 → vllm-chat)
#   名前=host:port       instance ラベル = 名前(同じ host が並ぶ時に使う。例: vllm-embed=host.docker.internal:8003)
#   空                   収集しない(空の一覧 [] を書く)
set -euo pipefail

LAYER_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ENV_FILE:-$LAYER_DIR/.env}"
TARGETS_DIR="$LAYER_DIR/prometheus/targets"
SECRETS_DIR="$LAYER_DIR/prometheus/secrets"

DEFAULT_VLLM="vllm-chat:8000,vllm-embed:8000,vllm-rerank:8000"
DEFAULT_LITELLM=""

# .env から 1 つの値を読む(source しない: .env の中身をシェルとして実行しないため)。
# 見つからなければ何も出さず 1 を返す。値は表示しない。
read_env_file() {
  local name="$1" line
  [ -f "$ENV_FILE" ] || return 1
  line="$(grep -E "^[[:space:]]*(export[[:space:]]+)?${name}=" "$ENV_FILE" | tail -n 1)" || return 1
  line="${line#*=}"
  # 前後の空白と引用符を外す。引用符なしの値は「 #」以降をコメントとして捨てる(compose の .env と同じ扱い)
  case "$line" in
    \"*\") line="${line#\"}"; line="${line%\"}" ;;
    \'*\') line="${line#\'}"; line="${line%\'}" ;;
    *) line="${line%%[[:space:]]#*}"; line="$(printf '%s' "$line" | sed -E 's/^[[:space:]]+//; s/[[:space:]]+$//')" ;;
  esac
  printf '%s' "$line"
}

# 環境変数 > .env > 既定値 の順で決める
resolve() {
  local name="$1" default="$2" v
  if [ -n "${!name+x}" ]; then
    printf '%s' "${!name}"
  elif v="$(read_env_file "$name")"; then
    printf '%s' "$v"
  else
    printf '%s' "$default"
  fi
}

# カンマ区切りの収集先を file_sd の JSON にして、置き換え(rename)で書く
render() {
  local list="$1" out="$2" item name addr host port tmp
  local -a entries=() seen=()
  IFS=',' read -r -a items <<<"$list"
  for item in "${items[@]:-}"; do
    item="$(printf '%s' "$item" | tr -d '[:space:]')"
    [ -z "$item" ] && continue
    if [[ "$item" == *=* ]]; then
      name="${item%%=*}"; addr="${item#*=}"
    else
      name=""; addr="$item"
    fi
    host="${addr%:*}"; port="${addr##*:}"
    if [[ "$addr" != *:* || -z "$host" || ! "$port" =~ ^[0-9]+$ ]]; then
      echo "エラー: 収集先の書き方が違う: '$item'(host:port か 名前=host:port)" >&2
      return 1
    fi
    [ -z "$name" ] && name="$host"
    if [[ ! "$name" =~ ^[A-Za-z0-9._-]+$ ]]; then
      echo "エラー: 名前に使えない文字がある: '$name'(英数字と . _ - だけ)" >&2
      return 1
    fi
    for s in "${seen[@]:-}"; do
      if [ "$s" = "$name" ]; then
        echo "エラー: instance の名前が重なる: '$name'。同じ host が並ぶ時は 名前=host:port の形で別々の名前を付ける" >&2
        return 1
      fi
    done
    seen+=("$name")
    entries+=("  {\"targets\": [\"$addr\"], \"labels\": {\"instance\": \"$name\"}}")
  done

  tmp="$(mktemp "$out.XXXXXX")"
  {
    echo "["
    local i n=${#entries[@]}
    for ((i = 0; i < n; i++)); do
      if ((i < n - 1)); then echo "${entries[$i]},"; else echo "${entries[$i]}"; fi
    done
    echo "]"
  } >"$tmp"
  chmod 0644 "$tmp"   # Prometheus は nobody で動くので、誰でも読める権限にする
  mv -f "$tmp" "$out"
  echo "作成: ${out#"$LAYER_DIR"/}(${n} 件)"
}

# docker が先にディレクトリを作ると root の持ち物になり書けない。その時は分かる言葉で止める
for d in "$TARGETS_DIR" "$SECRETS_DIR"; do
  if [ -e "$d" ] && [ ! -w "$d" ]; then
    echo "エラー: $d に書けない(持ち主: $(stat -c %U "$d"))。docker が先に作った時に起きる。" >&2
    echo "  対処: sudo chown -R \"\$(id -u):\$(id -g)\" \"$d\" の後でやり直す" >&2
    exit 1
  fi
done

mkdir -p "$TARGETS_DIR"
VLLM_TARGETS="$(resolve SCRAPE_VLLM_TARGETS "$DEFAULT_VLLM")"
LITELLM_TARGETS="$(resolve SCRAPE_LITELLM_TARGETS "$DEFAULT_LITELLM")"
render "$VLLM_TARGETS" "$TARGETS_DIR/vllm.json"
render "$LITELLM_TARGETS" "$TARGETS_DIR/litellm.json"

# LiteLLM の /metrics/ 用の鍵ファイル。収集しない時も空のファイルを置く
# (prometheus.yml が credentials_file を参照するため。ファイルが無いと LiteLLM の収集が失敗する)。
# 鍵の値は表示しない。Prometheus(nobody)が読めるよう 0644 になる点は README の注意を参照。
mkdir -p "$SECRETS_DIR"
chmod 0755 "$SECRETS_DIR"
KEY="$(resolve LITELLM_METRICS_KEY "")"
tmp="$(mktemp "$SECRETS_DIR/litellm-metrics.key.XXXXXX")"
printf '%s' "$KEY" >"$tmp"
chmod 0644 "$tmp"
mv -f "$tmp" "$SECRETS_DIR/litellm-metrics.key"
if [ -n "$KEY" ]; then
  echo "作成: prometheus/secrets/litellm-metrics.key(鍵あり、値は表示しない)"
else
  echo "作成: prometheus/secrets/litellm-metrics.key(空 = 鍵なしで要求)"
  if [ -n "$(printf '%s' "$LITELLM_TARGETS" | tr -d '[:space:],')" ]; then
    echo "注意: LiteLLM を収集するのに LITELLM_METRICS_KEY が空。LiteLLM 側で require_auth_for_metrics_endpoint: false にしていなければ 401 になる" >&2
  fi
fi
unset KEY

# ── 死活監視(blackbox exporter)の宛先・規則・鍵 ─────────────────────────
#   PROBE_TARGETS(カンマ区切り): 名前=確かめ方=URL
#     確かめ方は blackbox/blackbox.yml の modules の名前(http_2xx / llm_generate / dify_chat)
#   既定: ゲートウェイに 1 トークンの生成を送る確認と、比較用の /health の確認
DEFAULT_PROBE="gateway-generate=llm_generate=http://litellm:4000/v1/chat/completions,gateway-health=http_2xx=http://litellm:4000/health/liveliness"
PROBE_TARGETS="$(resolve PROBE_TARGETS "$DEFAULT_PROBE")"
probe_entries=()
IFS=',' read -r -a pitems <<<"$PROBE_TARGETS"
for item in "${pitems[@]:-}"; do
  item="$(printf '%s' "$item" | tr -d '[:space:]')"
  [ -z "$item" ] && continue
  pname="${item%%=*}"; rest="${item#*=}"; pmod="${rest%%=*}"; purl="${rest#*=}"
  if [[ "$item" != *=*=* || ! "$pname" =~ ^[A-Za-z0-9._-]+$ || ! "$pmod" =~ ^[a-z0-9_]+$ || ! "$purl" =~ ^https?:// ]]; then
    echo "エラー: PROBE_TARGETS の書き方が違う: '$item'(名前=確かめ方=URL)" >&2
    exit 1
  fi
  if ! grep -qE "^  ${pmod}:" "$LAYER_DIR/blackbox/blackbox.yml"; then
    echo "エラー: 確かめ方 '$pmod' が blackbox/blackbox.yml に無い" >&2
    exit 1
  fi
  probe_entries+=("  {\"targets\": [\"$purl\"], \"labels\": {\"probe\": \"$pname\", \"module\": \"$pmod\"}}")
done
tmp="$(mktemp "$TARGETS_DIR/probe.json.XXXXXX")"
{
  echo "["
  n=${#probe_entries[@]}
  for ((i = 0; i < n; i++)); do
    if ((i < n - 1)); then echo "${probe_entries[$i]},"; else echo "${probe_entries[$i]}"; fi
  done
  echo "]"
} >"$tmp"
chmod 0644 "$tmp"; mv -f "$tmp" "$TARGETS_DIR/probe.json"
echo "作成: prometheus/targets/probe.json(${#probe_entries[@]} 件)"

# 可用性の計算と通知の規則。提供時間は .env で決める(既定: 平日 9 時〜18 時、日本時間)
SERVICE_HOURS="$(resolve SERVICE_HOURS "9-18")"          # 開始以上・終了未満(時)
SERVICE_DAYS="$(resolve SERVICE_DAYS "1-5")"             # 曜日(0=日曜 … 6=土曜)
SERVICE_TZ_OFFSET_HOURS="$(resolve SERVICE_TZ_OFFSET_HOURS "9")"
PROBE_FAIL_FOR="$(resolve PROBE_FAIL_FOR "3m")"          # この時間続けて失敗したら通知の状態にする
for v in "$SERVICE_HOURS" "$SERVICE_DAYS"; do
  [[ "$v" =~ ^[0-9]+-[0-9]+$ ]] || { echo "エラー: SERVICE_HOURS / SERVICE_DAYS は 開始-終了 の数字で書く: '$v'" >&2; exit 1; }
done
[[ "$SERVICE_TZ_OFFSET_HOURS" =~ ^-?[0-9]+$ ]] || { echo "エラー: SERVICE_TZ_OFFSET_HOURS は整数: '$SERVICE_TZ_OFFSET_HOURS'" >&2; exit 1; }
[[ "$PROBE_FAIL_FOR" =~ ^[0-9]+[smh]$ ]] || { echo "エラー: PROBE_FAIL_FOR は 3m のように書く: '$PROBE_FAIL_FOR'" >&2; exit 1; }
H0="${SERVICE_HOURS%-*}"; H1="${SERVICE_HOURS#*-}"; D0="${SERVICE_DAYS%-*}"; D1="${SERVICE_DAYS#*-}"
OFF=$((SERVICE_TZ_OFFSET_HOURS * 3600))
RULES_DIR="$LAYER_DIR/prometheus/rules"
mkdir -p "$RULES_DIR"
tmp="$(mktemp "$RULES_DIR/probe.yml.XXXXXX")"
cat >"$tmp" <<RULES
# render-targets.sh が作る(手で直さない。提供時間は .env の SERVICE_HOURS・SERVICE_DAYS・SERVICE_TZ_OFFSET_HOURS)
groups:
  - name: probe-availability
    rules:
      # 1 分ごとの成否(1=成功、0=失敗)。blackbox exporter に届かない時(up=0)も失敗として数える
      - record: probe:ok
        expr: max by (instance, module) (probe_success{job="probe"}) or max by (instance, module) (up{job="probe"} * 0)
      # 提供時間内(日本時間 ${H0} 時〜${H1} 時、曜日 ${D0}〜${D1})の成否だけを残す
      - record: probe:ok:service_hours
        expr: probe:ok and on() (hour(vector(time() + ${OFF})) >= ${H0} < ${H1}) and on() (day_of_week(vector(time() + ${OFF})) >= ${D0} <= ${D1})
      # 可用性 = 提供時間内の成功の割合(直近 30 日と直近 1 日)。計画停止の除外は月次の集計で行う(README)
      - record: probe:availability:service_hours_30d
        expr: avg_over_time(probe:ok:service_hours[30d])
      - record: probe:availability:service_hours_1d
        expr: avg_over_time(probe:ok:service_hours[1d])
      # 参考: 時間帯を問わない成功の割合
      - record: probe:availability:all_30d
        expr: avg_over_time(probe:ok[30d])
  - name: probe-alerts
    rules:
      - alert: ProbeFailed
        expr: probe:ok == 0
        for: ${PROBE_FAIL_FOR}
        labels:
          severity: page
        annotations:
          summary: "死活監視 {{ \$labels.instance }} が ${PROBE_FAIL_FOR} 続けて失敗している"
RULES
chmod 0644 "$tmp"; mv -f "$tmp" "$RULES_DIR/probe.yml"
echo "作成: prometheus/rules/probe.yml(提供時間 ${H0}-${H1} 時・曜日 ${D0}-${D1}・時差 ${SERVICE_TZ_OFFSET_HOURS} 時間)"

# 試験のリクエストの鍵。値は表示しない。blackbox exporter はコンテナの中で root として読むので 0600 でよい
#   ゲートウェイ: PROBE_GATEWAY_KEY(.env)か、ゲートウェイ層の secrets/monitoring.keys.env の GATEWAY_API_KEY_PROBE
#   Dify       : PROBE_DIFY_KEY(.env。Dify の死活監視用アプリの API キー)
BB_SECRETS="$LAYER_DIR/blackbox/secrets"
mkdir -p "$BB_SECRETS"; chmod 0700 "$BB_SECRETS"
GW_KEY="$(resolve PROBE_GATEWAY_KEY "")"
GW_KEYS_FILE="$LAYER_DIR/../gateway/secrets/monitoring.keys.env"
if [ -z "$GW_KEY" ] && [ -f "$GW_KEYS_FILE" ]; then
  GW_KEY="$(grep -E '^GATEWAY_API_KEY_PROBE=' "$GW_KEYS_FILE" | tail -n1 | cut -d= -f2-)"
fi
DIFY_KEY="$(resolve PROBE_DIFY_KEY "")"
for pair in "gateway-probe.key:$GW_KEY" "dify-probe.key:$DIFY_KEY"; do
  f="${pair%%:*}"; val="${pair#*:}"
  tmp="$(mktemp "$BB_SECRETS/$f.XXXXXX")"; printf '%s' "$val" >"$tmp"; chmod 0600 "$tmp"; mv -f "$tmp" "$BB_SECRETS/$f"
  if [ -n "$val" ]; then echo "作成: blackbox/secrets/$f(鍵あり、値は表示しない)"; else echo "作成: blackbox/secrets/$f(空)"; fi
done
if [ -z "$GW_KEY" ] && printf '%s' "$PROBE_TARGETS" | grep -q '=llm_generate='; then
  echo "注意: ゲートウェイの死活監視の鍵が無い。backend/gateway/scripts/bootstrap-keys.sh monitoring(KEYS=probe)で作る" >&2
fi
if [ -z "$DIFY_KEY" ] && printf '%s' "$PROBE_TARGETS" | grep -q '=dify_chat='; then
  echo "注意: Dify の死活監視の鍵(PROBE_DIFY_KEY)が空。Dify の死活監視用アプリの API キーを .env に入れる" >&2
fi
unset GW_KEY DIFY_KEY val
