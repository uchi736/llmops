#!/usr/bin/env bash
# 機体に合わせた設定一式(presets/<名前>.preset)を .env に書き込む。
#
#   いつ: 配信層を初めて立てる時(scripts/stack.sh init の後、up-serial.sh の前)。機体を替えた時。
#   なぜ: 機体ごとに変える値(イメージ・GPU の割り当て・util)が 10 個を超え、手で直すと漏れるため。
#   使い方(どこからでも):
#     backend/serve/scripts/use-preset.sh            # 使える一式の一覧
#     backend/serve/scripts/use-preset.sh h200-1gpu  # .env に書き込む(元は .env.bak-<日時> に残す)
#   動き: 一式にある項目は .env の同じ項目を置き換え、.env に無い項目は末尾に足す。
#         一式に無い項目(モデル名・版・ポートなど)は変えない。
set -euo pipefail

LAYER_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$LAYER_DIR"
# shellcheck source=_env.sh
. scripts/_env.sh

if [ "$#" -ne 1 ]; then
  info "使える一式:"
  for f in presets/*.preset; do
    printf '  %-14s %s\n' "$(basename "$f" .preset)" "$(head -n 1 "$f" | sed 's/^# *//')"
  done
  exit 0
fi

PRESET="presets/$1.preset"
ENV_FILE="${ENV_FILE:-./.env}"
[ -f "$PRESET" ] || die "$PRESET が無い(引数なしで実行すると一覧が出る)"
[ -f "$ENV_FILE" ] || die "$ENV_FILE が無い。先にパッケージのルートで scripts/stack.sh init を実行する"

BAK="${ENV_FILE}.bak-$(date +%Y%m%d-%H%M%S)"
cp -p "$ENV_FILE" "$BAK"

python3 - "$PRESET" "$ENV_FILE" <<'PY'
import re, sys
preset, env = sys.argv[1], sys.argv[2]
kv = {}
for line in open(preset, encoding="utf-8"):
    m = re.match(r"^\s*([A-Z0-9_]+)=(.*)$", line.rstrip("\n"))
    if m:
        kv[m.group(1)] = m.group(2)
lines = open(env, encoding="utf-8").read().splitlines()
seen = set()
out = []
for line in lines:
    m = re.match(r"^\s*(?:export\s+)?([A-Z0-9_]+)=", line)
    if m and m.group(1) in kv:
        k = m.group(1)
        if k in seen:
            continue            # 同じ項目が 2 回あれば後ろは捨てる(後勝ちで食い違うのを防ぐ)
        seen.add(k)
        new = f"{k}={kv[k]}"
        if line != new:
            print(f"  変更 {k}: {line.split('=', 1)[1]} → {kv[k]}")
        out.append(new)
    else:
        out.append(line)
missing = [k for k in kv if k not in seen]
if missing:
    out.append("")
    out.append(f"# ---- {preset} で追加 ----")
    for k in missing:
        print(f"  追加 {k}={kv[k]}")
        out.append(f"{k}={kv[k]}")
open(env, "w", encoding="utf-8").write("\n".join(out) + "\n")
PY

info "$PRESET を $ENV_FILE に書き込んだ(元は $BAK)"
info "次: DRY_RUN=1 scripts/up-serial.sh で割り当てを確かめてから scripts/up-serial.sh"
