#!/usr/bin/env bash
# 共有ネットワークを作る(冪等)。
#   いつ: 初回の起動前、またはフロントを増やす時。
#   なぜ: backend の各層と front の各層は別々の compose で動くため、名前解決に使う網を先に用意する。
#   使い方: scripts/net.sh                      # backend 網と既定のフロント網(llmops-front-a)
#           FRONT_NET=llmops-front-b scripts/net.sh   # 2 つ目のフロント網を足す
set -euo pipefail
BACKEND_NET="${BACKEND_NET:-llmops-backend}"
FRONT_NET="${FRONT_NET:-llmops-front-a}"
for n in "$BACKEND_NET" "$FRONT_NET"; do
  if docker network inspect "$n" >/dev/null 2>&1; then
    echo "あり: $n"
  else
    docker network create --driver bridge "$n" >/dev/null && echo "作成: $n"
  fi
done
