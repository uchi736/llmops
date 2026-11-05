#!/usr/bin/env bash
# 起動後の確認(実際に生成・埋め込み・リランクを 1 回ずつ通す)。
#
#   いつ: up-serial.sh の後、設定やイメージを変えた後、「応答が止まった」と言われた時。
#   なぜ: /health や /v1/models が 200 でも、チャットのエンジンが固まって生成だけ返らないことがある。
#         実際に短い生成を通し、--hang-check では生成トークン数が増えているかも見る。
#   使い方(層のディレクトリ backend/serve で。ホストに公開したポートへ curl する):
#     scripts/smoke.sh                 # chat / embed / rerank
#     scripts/smoke.sh judge           # 判定モデルも
#     scripts/smoke.sh --hang-check    # チャットが処理中なのに生成が進んでいないかを 20 秒見る
set -uo pipefail

LAYER_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$LAYER_DIR"
# shellcheck source=_env.sh
. scripts/_env.sh
ENV_FILE="${ENV_FILE:-./.env}"
export ENV_FILE

ADDR="$(env_get BIND_ADDR 127.0.0.1)"
[ "$ADDR" = 0.0.0.0 ] && ADDR=127.0.0.1
CHAT="http://$ADDR:$(env_get VLLM_CHAT_PORT 8000)"
EMBED="http://$ADDR:$(env_get VLLM_EMBED_PORT 8003)"
RERANK="http://$ADDR:$(env_get VLLM_RERANK_PORT 8006)"
JUDGE="http://$ADDR:$(env_get VLLM_JUDGE_PORT 8013)"
CHAT_MODEL="$(env_get VLLM_CHAT_MODEL google/gemma-4-26B-A4B-it)"
EMBED_MODEL="$(env_get VLLM_EMBED_MODEL cl-nagoya/ruri-v3-310m)"
RERANK_MODEL="$(env_get VLLM_RERANK_MODEL cl-nagoya/ruri-v3-reranker-310m)"
JUDGE_MODEL="$(env_get VLLM_JUDGE_MODEL "$CHAT_MODEL")"

FAIL=0
check() {  # check <名前> <URL> <JSON>
  local name="$1" url="$2" body="$3" tmp code
  tmp="$(mktemp)"
  code="$(curl -sS -m 120 -o "$tmp" -w '%{http_code}' -H 'Content-Type: application/json' \
          -d "$body" "$url" 2>>"$tmp")" || true
  if [ "$code" = 200 ]; then
    printf '[smoke] OK  %-7s %s  %s\n' "$name" "$url" "$(head -c 160 "$tmp" | tr '\n' ' ')"
  else
    printf '[smoke] NG  %-7s %s → HTTP %s %s\n' "$name" "$url" "$code" "$(head -c 400 "$tmp" | tr '\n' ' ')"
    FAIL=1
  fi
  rm -f "$tmp"
}

metric() {  # metric <URL> <名前> … /metrics の値(ラベル違いは合計)
  curl -sS -m 10 "$1/metrics" 2>/dev/null | awk -v n="$2" '$1 !~ /^#/ { split($1, a, "{"); if (a[1] == n) s += $NF } END { printf "%.0f", s+0 }'
}

if [ "${1:-}" = --hang-check ]; then
  r1="$(metric "$CHAT" vllm:num_requests_running)"; g1="$(metric "$CHAT" vllm:generation_tokens_total)"
  sleep 20
  r2="$(metric "$CHAT" vllm:num_requests_running)"; g2="$(metric "$CHAT" vllm:generation_tokens_total)"
  echo "[smoke] 処理中 ${r1}→${r2} 件、生成トークン累計 ${g1}→${g2}"
  if [ "$r2" -gt 0 ] && [ "$g2" -le "$g1" ]; then
    echo "[smoke] 処理中の要求があるのに 20 秒間生成が進んでいない。エンジンが固まっている疑い(README「よくある失敗」)"
    exit 2
  fi
  echo "[smoke] 固まりの兆候なし"
  exit 0
fi

check chat   "$CHAT/v1/chat/completions" \
  "{\"model\":\"$CHAT_MODEL\",\"messages\":[{\"role\":\"user\",\"content\":\"日本の首都を一語で答えてください。\"}],\"max_tokens\":16,\"temperature\":0}"
check embed  "$EMBED/v1/embeddings" \
  "{\"model\":\"$EMBED_MODEL\",\"input\":[\"検索クエリ: 設備の点検周期\"]}"
check rerank "$RERANK/v1/rerank" \
  "{\"model\":\"$RERANK_MODEL\",\"query\":\"点検の周期\",\"documents\":[\"点検は年に 1 回行う。\",\"昼食は 12 時から。\"]}"
if [ "${1:-}" = judge ]; then
  check judge "$JUDGE/v1/chat/completions" \
    "{\"model\":\"$JUDGE_MODEL\",\"messages\":[{\"role\":\"user\",\"content\":\"1+1 は?\"}],\"max_tokens\":8,\"temperature\":0}"
fi
exit "$FAIL"
