#!/usr/bin/env bash
# 各層の .env を .env.example から作り、秘密の仮置き CHANGE_ME を乱数に置き換える(冪等)。
#   いつ: 初回の起動前。層を足した時。
#   なぜ: 秘密の実値をパッケージに入れないため。値はこの機体の .env(権限 600)にだけ置く。
#   使い方: scripts/gen-env.sh                 # 秘密を作る層すべて(gateway monitoring ledger serve langfuse jobs dify)
#           scripts/gen-env.sh gateway langfuse # 指定した層だけ
#   決まり: ・.env が既にあれば作り直さない。残っている CHANGE_ME だけを置き換える。権限は既にある .env も 600 にする。
#           ・置き換えるのは値の中の「CHANGE_ME」の部分だけ(sk- / pk-lf- / sk-lf- などの接頭辞を残す)。
#           ・乱数は 64 桁の 16 進(openssl rand -hex 32)。Langfuse の ENCRYPTION_KEY の形式と、
#             DB の URL に埋め込めること(記号なし)を両立する。
#           ・空欄の項目(発行元から受け取るキー)は埋めない。
#           ・Dify は上流の .env.example を使うため、この層だけ front/dify/make-env.sh に任せる。
#           ・値は画面に出さない。
set -euo pipefail
umask 077   # この中で作るファイル(.env・env.local・一時ファイル)は本人だけが読める権限で作る
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
declare -A DIR=(
  [gateway]=backend/gateway [ledger]=backend/ledger [evaluation]=backend/evaluation [monitoring]=backend/monitoring [serve]=backend/serve
  [langfuse]=front/langfuse [jobs]=front/jobs [dify]=front/dify
)
LAYERS=("$@")
[ ${#LAYERS[@]} -eq 0 ] && LAYERS=(gateway ledger monitoring serve langfuse jobs dify)

rand() { openssl rand -hex 32; }

for L in "${LAYERS[@]}"; do
  d="${DIR[$L]:-}"; [ -n "$d" ] || { echo "不明な層: $L" >&2; exit 2; }
  p="$ROOT/$d"
  if [ "$L" = dify ]; then
    if [ ! -f "$p/.env.example" ]; then echo "飛ばす: $d(上流が無い。先に front/dify/fetch-upstream.sh を実行する)"; continue; fi
    [ -f "$p/env.local" ] || { cp "$p/env.local.example" "$p/env.local"; echo "作成: $d/env.local(値を直した時は front/dify/make-env.sh --update で .env に反映する。初回の起動前なら --force も可)"; }
    if [ -f "$p/.env" ]; then echo "あり: $d/.env(env.local を直した時は front/dify/make-env.sh --update。--force は秘密も作り直すので初回の起動前だけ)"; else (cd "$p" && ./make-env.sh >/dev/null) && echo "作成: $d/.env(make-env.sh)"; fi
    # 手で写した env.local も含め、秘密を書くファイルは本人だけが読める権限にする
    chmod 600 "$p/env.local"; [ ! -f "$p/.env" ] || chmod 600 "$p/.env"
    continue
  fi
  [ -f "$p/.env.example" ] || { echo "飛ばす: $d(.env.example なし)"; continue; }
  if [ ! -f "$p/.env" ]; then
    cp "$p/.env.example" "$p/.env"; echo "作成: $d/.env"
  fi
  # 既にある .env(cp .env.example .env で手で作った物を含む)も本人だけが読める権限にする
  chmod 600 "$p/.env"
  # コメント行を除き、値の中の CHANGE_ME を 1 つずつ別の乱数に置き換える
  n=0
  tmp="$(mktemp)"
  while IFS= read -r line || [ -n "$line" ]; do
    if [[ "$line" != \#* && "$line" == *=*CHANGE_ME* ]]; then
      while [[ "$line" == *CHANGE_ME* ]]; do line="${line/CHANGE_ME/$(rand)}"; done
      n=$((n+1))
    fi
    printf '%s\n' "$line"
  done < "$p/.env" > "$tmp"
  cat "$tmp" > "$p/.env"; rm -f "$tmp"
  left=$(grep -v '^[[:space:]]*#' "$p/.env" | grep -c 'CHANGE_ME' || true)
  echo "  $d: 乱数で置き換えた項目 $n、残り $left"
done
