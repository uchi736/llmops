#!/usr/bin/env bash
# モデルの重みを Hugging Face から取得する(導入時のみ外部通信)。
#
#   いつ: 導入時と、モデルや版(*_REVISION)を変えた時。配信中は使わない
#         (vLLM は HF_HUB_OFFLINE=1 で起動し、実行時は社外へ通信しない)。
#   なぜ: 実行時にオフラインで読めるよう、MODEL_CACHE_DIR(または名前付きボリューム)に
#         重みを入れておく。取得は GPU を使わない一時コンテナで行う(キャッシュの持ち主は root になる)。
#         HF_HUB_DISABLE_XET=1 は必ず付ける。xet 経由の取得は無音で止まり、レジュームもできず、
#         シャードが欠けたまま「完了」したことがある。取得後にシャードの欠けを確かめる。
#   使い方(層のディレクトリ backend/serve で):
#     scripts/fetch-models.sh                    # chat / embed / rerank の 3 つ
#     scripts/fetch-models.sh embed rerank       # 指定したものだけ
#     scripts/fetch-models.sh judge              # 判定モデル(VLLM_JUDGE_MODEL。既定はチャットと同じ)
#     read -rs -p 'HF_TOKEN: ' HF_TOKEN; echo; export HF_TOKEN; scripts/fetch-models.sh chat; unset HF_TOKEN
#         # 利用許諾の同意が要るモデルの場合だけ。トークンは .env にもコマンド行にも書かない
#         # (コマンド行に値を書くとシェルの履歴に残る)。終わったら unset する
#   環境変数(シェル > .env > 既定):
#     ENV_FILE            既定 ./.env
#     FETCH_IMAGE         取得に使うイメージ(既定 VLLM_IMAGE_POOL。huggingface_hub が入っていればよい)
#     FETCH_MEM_LIMIT     一時コンテナのメモリ上限(既定 4g)
#     HF_ENDPOINT         社内のミラーを使う場合の URL(任意)
#     HTTPS_PROXY / HTTP_PROXY / NO_PROXY   プロキシ(任意。設定されていればコンテナへ渡す)
set -euo pipefail

LAYER_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$LAYER_DIR"
# shellcheck source=_env.sh
. scripts/_env.sh

ENV_FILE="${ENV_FILE:-./.env}"
[ -f "$ENV_FILE" ] || die "$ENV_FILE が無い。cp .env.example .env として値を入れる"
export ENV_FILE

IMAGE="$(env_get FETCH_IMAGE "$(env_get VLLM_IMAGE_POOL '')")"
[ -n "$IMAGE" ] || die "FETCH_IMAGE か VLLM_IMAGE_POOL を指定する"
MEM="$(env_get FETCH_MEM_LIMIT 4g)"

# 置き場: MODEL_CACHE_DIR(./ や ../ で始まる相対なら層のディレクトリから)か、名前付きボリューム
#   ./ も / も付かない値は compose が名前付きボリュームの名前として読み、起動の前の config で止まる。
#   取得を終えてから失敗しないよう、ここで先に止める
CACHE_DIR="$(env_get MODEL_CACHE_DIR '')"
if [ -n "$CACHE_DIR" ]; then
  case "$CACHE_DIR" in
    /*)       SRC="$CACHE_DIR" ;;
    ./*|../*) SRC="$LAYER_DIR/${CACHE_DIR#./}" ;;
    *) die "MODEL_CACHE_DIR は / か ./ で始める(例 ./models。今の値は compose が名前付きボリュームの名前として読む)" ;;
  esac
  mkdir -p "$SRC"
  info "置き場: ディレクトリ $SRC"
else
  SRC="$(env_get MODEL_CACHE_VOLUME llmops-serve-hf-cache)"
  if ! docker volume inspect "$SRC" >/dev/null 2>&1; then
    # compose が自分の作ったボリュームとして扱えるよう、compose と同じラベルを付けて作る
    docker volume create \
      --label "com.docker.compose.project=$(env_get COMPOSE_PROJECT_NAME llmops-serve)" \
      --label com.docker.compose.volume=serve-hf-cache "$SRC" >/dev/null
  fi
  info "置き場: 名前付きボリューム $SRC"
fi

CHAT_MODEL="$(env_get VLLM_CHAT_MODEL google/gemma-4-26B-A4B-it)"
CHAT_REV="$(env_get VLLM_CHAT_REVISION main)"
role_model() {
  case "$1" in
    chat)   echo "$CHAT_MODEL" ;;
    embed)  env_get VLLM_EMBED_MODEL cl-nagoya/ruri-v3-310m ;;
    rerank) env_get VLLM_RERANK_MODEL cl-nagoya/ruri-v3-reranker-310m ;;
    stg)    env_get VLLM_STG_MODEL '' ;;
    judge)  env_get VLLM_JUDGE_MODEL "$CHAT_MODEL" ;;
    *) die "知らない種類: $1(chat / embed / rerank / judge / stg)" ;;
  esac
}
role_rev() {
  case "$1" in
    chat)   echo "$CHAT_REV" ;;
    embed)  env_get VLLM_EMBED_REVISION main ;;
    rerank) env_get VLLM_RERANK_REVISION main ;;
    stg)    env_get VLLM_STG_REVISION '' ;;
    judge)  env_get VLLM_JUDGE_REVISION "$CHAT_REV" ;;
  esac
}

# コンテナ内で動かす取得処理: 取得(途中からの再開あり)→ オフラインで引けるか → シャードの欠け
read -r -d '' PY <<'PYEOF' || true
import json, os, sys
from huggingface_hub import snapshot_download
repo, rev = sys.argv[1], sys.argv[2]
path = snapshot_download(repo_id=repo, revision=rev)
offline = snapshot_download(repo_id=repo, revision=rev, local_files_only=True)
if os.path.realpath(offline) != os.path.realpath(path):
    print(f"NG {repo}: オフラインで引いた場所が取得先と違う ({offline})"); sys.exit(4)
idx = os.path.join(path, "model.safetensors.index.json")
if os.path.exists(idx):
    shards = sorted(set(json.load(open(idx))["weight_map"].values()))
    missing = [s for s in shards if not os.path.exists(os.path.join(path, s))]
    if missing:
        print(f"NG {repo}: 欠けたシャード {len(missing)}/{len(shards)}: {missing[:5]}"); sys.exit(3)
    n = len(shards)
elif os.path.exists(os.path.join(path, "model.safetensors")):
    n = 1
else:
    print(f"NG {repo}: 重みファイル(*.safetensors)が見つからない"); sys.exit(2)
print(f"OK {repo} revision={rev} commit={os.path.basename(path)} shards={n}")
PYEOF

if [ "$#" -gt 0 ]; then ROLES=("$@"); else ROLES=(chat embed rerank); fi

PASS=()
for v in HF_TOKEN HF_ENDPOINT HTTPS_PROXY HTTP_PROXY NO_PROXY https_proxy http_proxy no_proxy; do
  # 値はコマンドラインに載せず、名前だけ渡す(docker が呼び出し元の環境変数から値を写す)
  if [ -n "${!v-}" ]; then PASS+=(-e "$v"); fi
done

info "導入時のみ外部通信: Hugging Face(または HF_ENDPOINT)から取得する。イメージ $IMAGE"
for r in "${ROLES[@]}"; do
  m="$(role_model "$r")"; rv="$(role_rev "$r")"
  if [ "$r" = stg ]; then
    [[ -n "$m" && "$rv" =~ ^[a-f0-9]{40}$ ]] || die "候補のモデルと固定コミットを指定する"
  fi
  info "$r: $m(revision $rv)を取得する"
  docker run --rm --memory="$MEM" --memory-swap="$MEM" \
    -e HF_HUB_DISABLE_XET=1 -e HF_HUB_ENABLE_HF_TRANSFER=0 -e HF_HUB_DISABLE_TELEMETRY=1 \
    "${PASS[@]}" \
    -v "$SRC:/root/.cache/huggingface" \
    --entrypoint python3 "$IMAGE" -c "$PY" "$m" "$rv"
done
info "完了。起動は scripts/up-serial.sh"
