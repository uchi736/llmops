#!/usr/bin/env bash
# Dify の公式の docker フォルダ(上流)を取得し、この層のディレクトリに置く。
#   いつ: 導入時に 1 回(この層の起動より前)。Dify の版を上げる時。
#   なぜ: リポジトリには自作の重ね合わせだけを置き、上流の compose 定義・設定の雛形は公式から取る。
#         重ね合わせは DIFY_VERSION の上流に合わせて作ってあるので、版は固定して取る。
#   どうやって:
#     ./fetch-upstream.sh                     # GitHub から取得する(導入時のみ外部通信)
#     ./fetch-upstream.sh --from <tar.gz>     # 社外に出られない機体では、別の手段で持ち込んだ公式の source の tar.gz を使う
#   決まり: この層の自作のファイル(README.md・.gitignore・compose.*.yaml・env.local.example・make-env.sh・
#           probe-app.yml・local/)は上書きしない。上流の README.md は README.upstream.md として置く。
#           取得した上流のファイルは .gitignore で git の対象外になる。
set -euo pipefail
DIFY_VERSION="${DIFY_VERSION:-1.17.1}"
# 重ね合わせを作った版の上流のファイルの sha256(取り違えの検出用)
EXPECT_COMPOSE="df7cbb6098261affc75cd8c90ebc9cd909155bab7411c3370786582f5593dacd"
EXPECT_ENV="364289f13b59a8483de65a83ef86baeaa54ecf75d7ae79adab33e6574d79b152"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT

SRC=""
if [ "${1:-}" = "--from" ]; then SRC="${2:?--from の後に tar.gz のパスを書く}"; fi
if [ -z "$SRC" ]; then
  URL="https://github.com/langgenius/dify/archive/refs/tags/${DIFY_VERSION}.tar.gz"
  echo "取得: $URL"
  curl -fSL --retry 3 -o "$TMP/dify.tar.gz" "$URL"
  SRC="$TMP/dify.tar.gz"
fi
tar -xzf "$SRC" -C "$TMP" --wildcards "dify-${DIFY_VERSION}/docker/*"
UP="$TMP/dify-${DIFY_VERSION}/docker"
[ -d "$UP" ] || { echo "エラー: tar.gz の中に dify-${DIFY_VERSION}/docker が無い" >&2; exit 1; }

if [ "$DIFY_VERSION" = "1.17.1" ]; then
  got_c="$(sha256sum "$UP/docker-compose.yaml" | cut -d' ' -f1)"; got_e="$(sha256sum "$UP/.env.example" | cut -d' ' -f1)"
  if [ "$got_c" != "$EXPECT_COMPOSE" ] || [ "$got_e" != "$EXPECT_ENV" ]; then
    echo "エラー: 上流の docker-compose.yaml か .env.example が想定と違う(取り違え・改変の疑い)。置き換えずに止める" >&2; exit 1
  fi
else
  echo "注意: 重ね合わせは 1.17.1 の上流に合わせて作ってある。${DIFY_VERSION} では compose.override.yaml と make-env.sh の見直しが要る" >&2
fi

# 自作のファイルを残して上流を写す
mv "$UP/README.md" "$UP/README.upstream.md"
rm -f "$UP/.gitignore"
( cd "$UP" && tar -cf - . ) | ( cd "$HERE" && tar -xf - )
echo "完了: Dify ${DIFY_VERSION} の上流を $HERE に置いた。次は ./make-env.sh(README の「初回の起動」)"
