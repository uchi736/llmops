#!/usr/bin/env bash
# vLLM を 1 つずつ起動する(直列の cold-start)。
#
#   いつ: この層を初めて起動する時、機体の再起動後、止めていたサービスを戻す時。
#   なぜ: vLLM は起動時に gpu-memory-utilization 分の GPU メモリを一度に確保しに行く。
#         複数を同時に cold-start すると確保が重なって GPU メモリが足りなくなり、
#         統合メモリの機体ではホストごと停止することがある。前のサービスの /health が 200 に
#         なってから次を起動する。
#   使い方(層のディレクトリ backend/serve で):
#     scripts/up-serial.sh                           # vllm-chat → vllm-embed → vllm-rerank の順
#     scripts/up-serial.sh vllm-embed vllm-rerank    # 指定したものだけ(指定した順)
#     scripts/up-serial.sh vllm-judge                # 判定モデル(profile judge)を足す
#     DRY_RUN=1 scripts/up-serial.sh                 # 起動せず、判定と予定だけ表示
#     EXTRA_COMPOSE=compose.gpu-ids.yaml scripts/up-serial.sh   # 独立 GPU の機体
#
#   環境変数(シェル > .env > 既定):
#     ENV_FILE              既定 ./.env
#     EXTRA_COMPOSE         重ねる compose ファイル(空白区切り)
#     GPU_MEMORY_MODE       unified(既定。合計と空きを確かめる)/ discrete(確かめない)
#     GPU_UTIL_CEILING      unified のときの util 合計の上限(既定 0.70)
#     UP_FREE_MARGIN_GB     unified のとき、util×総メモリ に足す余裕(既定 6 GB)
#     UP_TIMEOUT_CHAT_SEC   チャット・判定の /health 待ちの上限(既定 2400 秒)
#     UP_TIMEOUT_POOL_SEC   埋め込み・リランカーの /health 待ちの上限(既定 600 秒)
#     UP_SETTLE_SEC         1 つ上がってから次を起動するまでの間(既定 15 秒)
#     PRE_UP_HOOK           起動前に呼ぶ判定コマンド。引数 <サービス名> <util>。0 以外で中止
#     FORCE=1               空きメモリの確認で止めない(合計の上限は FORCE でも外さない)
set -euo pipefail

LAYER_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$LAYER_DIR"
# shellcheck source=_env.sh
. scripts/_env.sh

ENV_FILE="${ENV_FILE:-./.env}"
[ -f "$ENV_FILE" ] || die "$ENV_FILE が無い。cp .env.example .env として値を入れる"
export ENV_FILE

DC=(docker compose --env-file "$ENV_FILE" -f compose.yaml)
for f in ${EXTRA_COMPOSE:-}; do DC+=(-f "$f"); done
DC+=(--profile judge)   # 名前で指定したサービスだけが起動するので、judge を足しても勝手には上がらない

MODE="$(env_get GPU_MEMORY_MODE unified)"
CEIL="$(env_get GPU_UTIL_CEILING 0.70)"
MARGIN="$(env_get UP_FREE_MARGIN_GB 6)"
T_CHAT="$(env_get UP_TIMEOUT_CHAT_SEC 2400)"
T_POOL="$(env_get UP_TIMEOUT_POOL_SEC 600)"
SETTLE="$(env_get UP_SETTLE_SEC 15)"
HOOK="$(env_get PRE_UP_HOOK '')"
DRY="${DRY_RUN:-0}"

ALL=(vllm-chat vllm-embed vllm-rerank vllm-judge)
if [ "$#" -gt 0 ]; then SVCS=("$@"); else SVCS=(vllm-chat vllm-embed vllm-rerank); fi
for s in "${SVCS[@]}"; do
  case " ${ALL[*]} " in *" $s "*) ;; *) die "知らないサービス名: $s(使えるのは ${ALL[*]})" ;; esac
done

# compose の設定が通るか(変数の不足などはここで止まる)
"${DC[@]}" config -q || die "docker compose config が通らない。.env を見直す"

PROBE="import urllib.request; urllib.request.urlopen('http://localhost:8000/health', timeout=5)"

# 展開後の command から --gpu-memory-utilization の値を取る(複数あれば最後。無ければ vLLM 既定の 0.9)
util_of() {
  "${DC[@]}" config "$1" 2>/dev/null | awk '
    /^ *- --gpu-memory-utilization$/ { getline; v=$0 }
    END { gsub(/[^0-9.]/, "", v); if (v == "") v = "0.9"; print v }'
}

running_svcs() { "${DC[@]}" ps --status running --services 2>/dev/null || true; }

is_healthy() { "${DC[@]}" exec -T "$1" python3 -c "$PROBE" >/dev/null 2>&1; }

timeout_of() { case "$1" in vllm-chat|vllm-judge) echo "$T_CHAT" ;; *) echo "$T_POOL" ;; esac; }

wait_health() {
  local svc="$1" limit="$2" start now el cid st rc pol last_report=0
  start="$(date +%s)"
  while :; do
    cid="$("${DC[@]}" ps -a -q "$svc" 2>/dev/null | head -n 1)"
    st="-"; rc="-"
    if [ -n "$cid" ]; then
      st="$(docker inspect -f '{{.State.Status}}' "$cid" 2>/dev/null || echo '-')"
      rc="$(docker inspect -f '{{.RestartCount}}' "$cid" 2>/dev/null || echo '-')"
      if [ "$st" = running ] && is_healthy "$svc"; then
        info "$svc: /health 200(経過 $(( $(date +%s) - start )) 秒、再起動 ${rc} 回)"
        return 0
      fi
      if [ "$st" = exited ] || [ "$st" = dead ]; then
        pol="$(docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' "$cid" 2>/dev/null || echo '')"
        if [ "$pol" = no ] || [ -z "$pol" ]; then
          info "$svc: 停止した(自動再起動なし)。直近のログ:"
          docker logs --tail 40 "$cid" 2>&1 || true
          return 1
        fi
      fi
    fi
    now="$(date +%s)"; el=$(( now - start ))
    if [ "$el" -ge "$limit" ]; then
      info "$svc: ${limit} 秒たっても /health が 200 にならない(状態 ${st}、再起動 ${rc} 回)。直近のログ:"
      [ -n "$cid" ] && docker logs --tail 40 "$cid" 2>&1 || true
      return 1
    fi
    if [ $(( now - last_report )) -ge 30 ]; then
      last_report="$now"
      info "$svc: 待機中 ${el} 秒(状態 ${st}、再起動 ${rc} 回)"
    fi
    sleep 5
  done
}

# ---- 起動前の確認 ----------------------------------------------------------
mapfile -t RUNNING < <(running_svcs)
declare -A UTIL
for s in "${ALL[@]}"; do UTIL[$s]="$(util_of "$s")"; done

# 稼働中 + これから起動するもの(重複は 1 回)の util の合計
declare -A COUNTED=()
for s in "${RUNNING[@]}" "${SVCS[@]}"; do
  [ -n "$s" ] && [ -n "${UTIL[$s]:-}" ] && COUNTED[$s]=1
done
SUM="$(for s in "${!COUNTED[@]}"; do echo "${UTIL[$s]}"; done | awk '{t+=$1} END {printf "%.2f", t+0}')"

info "GPU_MEMORY_MODE=${MODE}  稼働中: ${RUNNING[*]:-なし}  起動予定: ${SVCS[*]}"
info "gpu-memory-utilization: $(for s in "${!COUNTED[@]}"; do printf '%s=%s ' "$s" "${UTIL[$s]}"; done)合計 ${SUM}"

if [ "$MODE" = unified ]; then
  if awk -v a="$SUM" -v b="$CEIL" 'BEGIN { exit !(a > b + 1e-9) }'; then
    die "util の合計 ${SUM} が上限 ${CEIL} を超える。どれかの *_GPU_UTIL を下げるか、先に止める(docker compose stop <サービス>)"
  fi
fi

# ---- 1 つずつ起動 ----------------------------------------------------------
i=0
for svc in "${SVCS[@]}"; do
  i=$(( i + 1 ))
  u="${UTIL[$svc]}"
  if printf '%s\n' "${RUNNING[@]}" | grep -qx "$svc"; then
    if is_healthy "$svc"; then
      info "$svc: 稼働中で /health 200 のため飛ばす(設定を変えた時は止めてからこのスクリプトで起動し直す)"
      continue
    fi
    info "$svc: 稼働中だが /health がまだ 200 でない。起動の完了を待つ"
  else
    if [ "$MODE" = unified ]; then
      total_kb="$(awk '/^MemTotal:/ {print $2}' /proc/meminfo)"
      free_kb="$(awk '/^MemFree:/ {print $2}' /proc/meminfo)"
      avail_kb="$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)"
      need_gb="$(awk -v u="$u" -v t="$total_kb" -v m="$MARGIN" 'BEGIN { printf "%d", u * t / 1048576 + m + 0.999 }')"
      free_gb=$(( free_kb / 1048576 )); avail_gb=$(( avail_kb / 1048576 ))
      info "$svc: 空きメモリ free ${free_gb}G / avail ${avail_gb}G、必要の目安 ${need_gb}G(util ${u})"
      if [ "$DRY" = 1 ]; then
        [ "$free_gb" -lt "$need_gb" ] && info "$svc: (DRY_RUN)今の空きでは止まる。前のサービスが起動すると空きはさらに減る"
      elif [ "$free_gb" -lt "$need_gb" ] && [ "${FORCE:-0}" != 1 ]; then
        if [ "$avail_gb" -ge "$need_gb" ]; then
          die "$svc: free が足りない(ページキャッシュが占めている)。管理者権限で sync; echo 1 > /proc/sys/vm/drop_caches を実行してから再実行するか、FORCE=1 を付ける"
        fi
        die "$svc: 空きメモリが足りない。GPU を使う他の処理を止めてから再実行する"
      fi
    fi
    if [ "$DRY" = 1 ]; then
      info "$svc: (DRY_RUN)ここで起動し、/health が 200 になるまで最大 $(timeout_of "$svc") 秒待つ"
      continue
    fi
    if [ -n "$HOOK" ]; then
      info "$svc: 起動前の判定 PRE_UP_HOOK を実行"
      # shellcheck disable=SC2086
      $HOOK "$svc" "$u" || die "$svc: PRE_UP_HOOK が起動を認めなかった"
    fi
    info "$svc: 起動する"
    "${DC[@]}" up -d --no-deps "$svc"
    case "$svc" in
      vllm-chat)
        info "$svc: cold-start は KV キャッシュ不足で数回失敗し、自動で再試行することがある(ログに 'To serve at least one request' / 'No available memory for the cache blocks')。再試行の間はページキャッシュを回収せずに待つ" ;;
      vllm-judge)
        info "$svc: 自動再起動しない設定(既定 VLLM_JUDGE_RESTART=no)では、KV キャッシュ不足で失敗するとそのまま止まる。その時は util か max-model-len を見直して再実行する" ;;
    esac
  fi
  if ! wait_health "$svc" "$(timeout_of "$svc")"; then
    die "$svc が上がらなかったので、残り(${SVCS[*]:$i})の起動を中止する。README「よくある失敗」を見る"
  fi
  sleep "$SETTLE"
done

if [ "$DRY" = 1 ]; then info "DRY_RUN=1 のため起動していない"; else info "完了。確認: scripts/smoke.sh"; fi
