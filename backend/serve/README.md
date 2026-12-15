# backend/serve — vLLM による推論 API の配信

## 目的と位置づけ

この層は、ゲートウェイ(backend/gateway の LiteLLM)の上流になる推論 API を vLLM で提供する。業務アプリ(フロントの Dify・Langfuse・最適化ジョブ)の生成・判定はゲートウェイを経由する。ただし front/jobs の検索設定の最適化(optuna)と、`RETRIEVAL` を使う optimize は、埋め込み・リランカー(vllm-embed・vllm-rerank)を直接呼ぶ。Dify も、ゲートウェイに無い埋め込み・リランカーを直接登録する場合はこの層を直接呼ぶ。別の機体のフロントから使う時は、`BIND_ADDR` をフロントから届くアドレスにし、ポート 8003・8006(`VLLM_EMBED_PORT`・`VLLM_RERANK_PORT`)を届くようにする。共通の層として基盤の運用者が運用する前提である。

| サービス | 網内の別名と URL | 既定のホスト側ポート | モデル | gpu-memory-utilization の既定 |
|---|---|---|---|---|
| vllm-chat | `http://vllm-chat:8000/v1` | 8000 | google/gemma-4-26B-A4B-it(fp8・KV キャッシュも fp8・最大 16384 トークン) | 0.33 |
| vllm-embed | `http://vllm-embed:8000/v1` | 8003 | cl-nagoya/ruri-v3-310m(埋め込み) | 0.04 |
| vllm-rerank | `http://vllm-rerank:8000/v1` | 8006 | cl-nagoya/ruri-v3-reranker-310m(リランカー) | 0.04 |
| vllm-judge(profile `judge`) | `http://vllm-judge:8000/v1` | 8013 | 既定は vllm-chat と同じ(判定用に別に立てる場合だけ) | 0.29 |

- 別名は backend の共有網(`BACKEND_NET`、既定 `llmops-backend`)で引ける。コンテナ内のポートはすべて 8000 である。
- モデル名(API の `model`)は Hugging Face のモデル ID のまま(例 `google/gemma-4-26B-A4B-it`)である。ゲートウェイの設定では `openai/<モデル ID>` と `api_base: http://vllm-chat:8000/v1` のように書く。
- 構成の要点は、コンテナ名を書かずに別名で引く、実行時はオフライン(`HF_HUB_OFFLINE=1`)で動かす、モデルの版(コミット)を `--revision` で固定する、ホストへの公開を既定で 127.0.0.1 に限る、healthcheck・メモリ上限・ログの上限を付ける、の 5 点である。判定モデルの既定はチャットと同じモデルである。

## 作業の索引

| 作業 | いつ | なぜ | どうやって |
|---|---|---|---|
| イメージの用意 | 導入時、vLLM の版を替える時 | チャット用は機体のアーキテクチャごとに別のイメージが要る | 「イメージの用意」 |
| .env の作成 | 導入時 | ポート・GPU の配分・モデルの版を機体に合わせる | `install -m 600 .env.example .env` して直す(「設定」) |
| 機体別の一式の書き込み | 導入時(x86_64 の独立 GPU の機体など) | イメージ・GPU の割り当て・util をまとめて替える | `scripts/use-preset.sh <名前>`(「機体別の設定一式」) |
| モデルの取得 | 導入時、モデルや版を替える時 | 実行時はオフラインで、取得済みの重みしか読めない | `scripts/fetch-models.sh`(「モデルの取得」) |
| 起動 | 初回、機体の再起動後、止めたサービスを戻す時 | 同時に cold-start するとメモリが足りなくなる | `scripts/up-serial.sh`(「起動」) |
| 確認 | 起動後、設定を変えた後、「応答が止まった」と言われた時 | /health が 200 でも生成だけ止まることがある | `scripts/smoke.sh`(「確認」) |
| 停止・再起動 | 設定の変更、固まった時の復旧 | 再起動も cold-start なので 1 つずつ行う | 「停止と再起動」 |

## イメージの用意(導入時のみ外部通信)

イメージの取得・ビルドは導入時だけ社外へ通信する。実行時は通信しない。compose はタグを `.env` の `VLLM_IMAGE_CHAT` / `VLLM_IMAGE_POOL` で受け取る(既定値は無く、未設定なら `docker compose config` が止まる)。`latest` のような動くタグは使わない。

### arm64(統合メモリの機体)

| 用途 | イメージ | 中身 |
|---|---|---|
| チャット(`VLLM_IMAGE_CHAT`) | 自前ビルド `vllm-node-tf5:0.21.1rc1.dev292-g97e4022c6-tf5.9.0` | vLLM 0.21.1rc1.dev292+g97e4022c6(開発版)、transformers 5.9.0、torch 2.11.0+cu130、FlashInfer 0.6.12、CUDA 13.2 |
| 埋め込み・リランカー(`VLLM_IMAGE_POOL`) | `nvcr.io/nvidia/vllm:25.12.post1-py3@sha256:19a3cff5116bae8b6bdc00b868c5da4d68dcb4fb7a478843af045a1bc017b2d3` | vLLM 0.12.0、transformers 4.57.1 |

チャットに NGC の vLLM を使わない理由: NGC 25.12 の transformers は 4 系で、Gemma 4 のモデル定義を持たないため起動できない。

**方法 A: ビルド済みのイメージを移す(推奨。動作を確かめた物と同じになる)**

動作を確かめたチャット用イメージのイメージ ID は `sha256:86ed6e26b3f1fa6fa12e5d524ca0fa9cac1c78fbed8876c59208a692b14fb2d7` である。イメージを持つ機体で版付きのタグを付けてから保存し、導入先で読み込む。

```bash
# イメージを持つ機体で(イメージ ID で指定してタグを付ける)
docker tag sha256:86ed6e26b3f1fa6fa12e5d524ca0fa9cac1c78fbed8876c59208a692b14fb2d7 \
  vllm-node-tf5:0.21.1rc1.dev292-g97e4022c6-tf5.9.0
docker save vllm-node-tf5:0.21.1rc1.dev292-g97e4022c6-tf5.9.0 | gzip > vllm-node-tf5.tar.gz   # 約 19 GB(展開後)

# 導入先で
gunzip -c vllm-node-tf5.tar.gz | docker load
docker image inspect --format '{{.Id}}' vllm-node-tf5:0.21.1rc1.dev292-g97e4022c6-tf5.9.0
#   → sha256:86ed6e26b3f1… と一致すること
docker pull nvcr.io/nvidia/vllm:25.12.post1-py3@sha256:19a3cff5116bae8b6bdc00b868c5da4d68dcb4fb7a478843af045a1bc017b2d3
```

**方法 B: 作り直す**

このイメージは、公開されている arm64 向けの vLLM ビルド用リポジトリ(MIT ライセンス)をコミット `6e47fa01af6830c5849a7943cc11cebf78c71fc9` で取得し、transformers 5 系を入れる指定(`--tf5`)でビルドしたものである。イメージ内の `/workspace/build-metadata.yaml` に同じ記録がある。

```bash
git clone <ビルド用リポジトリ> vllm-build && cd vllm-build
git checkout 6e47fa01af6830c5849a7943cc11cebf78c71fc9
./build-and-copy.sh --tf5 -t vllm-node-tf5:<版を表すタグ>
```

このスクリプトが行うこと(Dockerfile は 1 本、段は base → wheel の用意 → runner):

1. **wheel の用意**: FlashInfer と vLLM の wheel を、リポジトリの公開リリース(`prebuilt-flashinfer-current` / `prebuilt-vllm-current`)から取得する。取得できない時はソースからビルドする。上のイメージは公開リリースの wheel を使った。
   - vllm-0.21.1rc1.dev292+g97e4022c6.d20260526.cu132-cp312-cp312-linux_aarch64.whl(vLLM のコミット 97e4022c6)
   - flashinfer_python / flashinfer_cubin / flashinfer_jit_cache 0.6.12(FlashInfer のコミット 56d537a1)
2. **runner の段**: `nvidia/cuda:13.2.0-devel-ubuntu24.04` を土台に、NCCL v2.30u1 をソースからビルドして入れ、torch 2.11.0(cu130 の索引)を入れ、上の wheel を `transformers>=5.0.0` の上書き指定で入れる(上のイメージでは 5.9.0 に解決された)。続けて ray・fastsafetensors・instanttensor を入れ、Python 側の NCCL ライブラリをシステムの NCCL へのリンクに差し替える。
3. **ビルド引数**: `PRE_TRANSFORMERS=1`、`BUILD_JOBS=16`、`TORCH_CUDA_ARCH_LIST=12.1a`、`FLASHINFER_CUDA_ARCH_LIST=12.1a`(GPU アーキテクチャ 12.1a 向け)。
4. **パッチ**: vLLM をソースからビルドする場合だけ、vLLM の PR #41524(FlashInfer の自動調整を無効にし、性能が落ちる変更)を差し戻す。FlashInfer をソースからビルドする場合だけ、取得済みの cubin を再取得しないパッチ(flashinfer_cache.patch)を当てる。上のイメージは wheel を使ったため、どちらも当たっていない。

同じ版を再現する時の注意:

- 公開リリースは「current」で更新されていくので、後日ビルドすると別の版の wheel になる。上のイメージと同じ版にするには、上の wheel 4 つを持ち出してリポジトリの `wheels/` に置き、runner の段だけをビルドする:
  ```bash
  cp <持ち出した wheel 4 つ> wheels/
  : > build-metadata.yaml        # Dockerfile が COPY するので空でも置く
  docker build -t vllm-node-tf5:<版を表すタグ> \
    --build-arg PRE_TRANSFORMERS=1 --build-arg BUILD_JOBS=16 \
    --build-arg TORCH_CUDA_ARCH_LIST=12.1a --build-arg FLASHINFER_CUDA_ARCH_LIST=12.1a .
  ```
- transformers は `>=5.0.0` 指定のため、そのままでは新しい版が入る。5.9.0 に揃えるには Dockerfile の上書き指定(`echo "transformers>=5.0.0"`)を `transformers==5.9.0` に替える。
- 公開リリースの wheel は GPU アーキテクチャ 12.1a 向けだけである。別の GPU の arm64 機体では `--gpu-arch` を指定してソースからビルドすることになる(未検証)。
- ビルドには数十 GB のディスクと長い時間がかかる。ビルド中もメモリを大きく使うので、学習や他の GPU 処理と重ねない。

### x86_64(独立 GPU の機体)

| 用途 | イメージ | 確認したこと |
|---|---|---|
| チャット・判定 | `vllm/vllm-openai:v0.32.0@sha256:befccf0e…`(CUDA 13.0) | digest は x86_64 と arm64 を含む。中身に Gemma 4 のモデル定義(`Gemma4ForConditionalGeneration`)、`gemma4` ツール解析器、transformers 5.19.0 があり、使う起動の引数はすべて定義されている |
| チャット・判定(古いドライバ向け) | `vllm/vllm-openai:v0.32.0-cu129@sha256:bc0445da…`(CUDA 12.9) | 同じ版の CUDA 12.9 版。NVIDIA ドライバが 570 系以下の時に使う |
| 埋め込み・リランカー | `nvcr.io/nvidia/vllm:25.12.post1-py3@sha256:19a3cff5…`(統合メモリの機体と同じ digest) | digest は x86_64 と arm64 を含む。起動の引数は統合メモリの機体と同じ |

完全な digest は `presets/h200-1gpu.preset` に書いてある。ホストの NVIDIA ドライバは 580 系以上を推奨する(CUDA 13 系のイメージのため)。

公式 v0.32.0 では `--task` 引数が廃止されている。埋め込み・リランカーにもこの版を使う場合は `VLLM_RERANK_TASK_ARGS="--runner pooling"` にする。

x86_64 の機体での起動そのものは、まだ確かめていない(上は、イメージの中身と設定の展開で確かめた範囲)。

## 設定(.env)

`.env.example` を写して直す。この層に生成する秘密情報は無い。主な項目は次のとおり(全項目と説明は `.env.example` のコメント)。

| 変数 | 既定 | 意味 |
|---|---|---|
| `BACKEND_NET` | llmops-backend | backend の共有網(scripts/net.sh が作る) |
| `BIND_ADDR` | 127.0.0.1 | ホストに公開する bind アドレス。別の機体から直接呼ぶ時だけ変える |
| `VLLM_CHAT_PORT` / `VLLM_EMBED_PORT` / `VLLM_RERANK_PORT` / `VLLM_JUDGE_PORT` | 8000 / 8003 / 8006 / 8013 | ホスト側のポート |
| `VLLM_IMAGE_CHAT` / `VLLM_IMAGE_POOL` / `VLLM_IMAGE_JUDGE` | (必須) / (必須) / チャットと同じ | イメージ |
| `GPU_MEMORY_MODE` | unified | unified(統合メモリ)か discrete(独立 GPU) |
| `DISCRETE_UTIL_CEILING` | 0.90 | discrete のとき、同じ GPU の上の util 合計の上限 |
| `VLLM_*_GPU_UTIL` | 0.33 / 0.04 / 0.04 / 0.29 | `--gpu-memory-utilization` |
| `VLLM_*_GPU_IDS` | 0 / 1 / 1 / 2 | discrete のときの GPU 番号 |
| `VLLM_PRIVILEGED` | true | 特権で動かすか。不要な機体では false |
| `VLLM_*_MODEL` / `VLLM_*_REVISION` | 動作を確かめたモデルとコミット | 配信するモデルと版 |
| `MODEL_CACHE_DIR` / `MODEL_CACHE_VOLUME` | 空 / llmops-serve-hf-cache | 重みの置き場(空なら名前付きボリューム) |
| `VLLM_*_MEM_LIMIT` | 32g / 8g / 8g / 32g | CPU 側のメモリ上限 |
| `VLLM_RESTART` / `VLLM_JUDGE_RESTART` | unless-stopped / no | 自動再起動 |
| `VLLM_*_EXTRA_ARGS` | 空 | 追加の引数(最後に付くので同じ引数は上書きになる) |
| `PRE_UP_HOOK` | 空 | up-serial.sh が起動前に呼ぶ判定コマンド |

## GPU の割り当て

**統合メモリの機体(既定、`GPU_MEMORY_MODE=unified`)**: 全サービスが `count: all` で同じ GPU を共有し、`--gpu-memory-utilization` の合計で配分する。util は「機体の全メモリに対する割合」で、CPU 側のコンテナ群(Dify・Langfuse など)と同じメモリを取り合う。合計は 0.70 以下に保つ(下の「注意」)。既定の 3 つで 0.41、判定モデルを足して 0.70 である。

**独立 GPU の機体(`GPU_MEMORY_MODE=discrete`)**: `VLLM_*_GPU_IDS` でサービスを GPU に振り分ける。`compose.gpu-ids.yaml` は `scripts/up-serial.sh` と `scripts/stack.sh` が自動で重ねる。util は「その GPU のメモリに対する割合」になる。up-serial.sh は、GPU ごとの util の合計が `DISCRETE_UTIL_CEILING`(0.90)以下か、起動する GPU の空き(`nvidia-smi`)が util × その GPU の総量 + 6 GB 以上あるかを確かめ、足りなければ起動しない。

例: GPU 2 枚なら、チャットを 0 番に util 0.90、埋め込みとリランカーを 1 番に各 0.40 にする。

複数枚でテンソル並列にする時は、`VLLM_CHAT_GPU_IDS="0,1"` とし、`VLLM_CHAT_EXTRA_ARGS="--tensor-parallel-size 2"` を足す(未検証)。

### 機体別の設定一式

機体ごとに替える値(イメージ・GPU の割り当て・util・特権)は、`presets/<名前>.preset` にまとめてある。`scripts/use-preset.sh <名前>` が `.env` の同じ項目を置き換え、元の `.env` を `.env.bak-<日時>` に残す。モデル名・版・ポートは変えない。

| 名前 | 機体 | 割り当て(GPU 0 番の上の util) |
|---|---|---|
| `h200-1gpu` | H200(141GB)1 枚、x86_64 | チャット 0.40(約 56GB)・判定 0.30(約 42GB)・埋め込み 0.05・リランカー 0.05、合計 0.80 |

```bash
# パッケージのルートで(scripts/stack.sh init の後)
backend/serve/scripts/use-preset.sh h200-1gpu
backend/serve/scripts/fetch-models.sh
DRY_RUN=1 backend/serve/scripts/up-serial.sh vllm-chat vllm-embed vllm-rerank vllm-judge   # 割り当てと空きの確認だけ
backend/serve/scripts/up-serial.sh                     # チャット → 埋め込み → リランカー
backend/serve/scripts/up-serial.sh vllm-judge          # 判定モデルも別に立てる時だけ
```

- **判定モデル**: 立てない時は `sys-judge` がチャットと同じモデルを使う(`backend/gateway/.env` の `SERVE_JUDGE_*` が空の時)。立てた時は `SERVE_JUDGE_URL=http://vllm-judge:8000/v1` と `SERVE_JUDGE_MODEL` を書く。
- **最大の長さ**: チャットの KV キャッシュには約 30GB が残るので、`VLLM_CHAT_MAX_MODEL_LEN` は 16384 より大きくできる。大きくする時は、ゲートウェイと Dify のモデルの設定も合わせる。
- **特権**: `VLLM_PRIVILEGED=false` にしてある。特権で動かすと、`device_ids` に関係なく全 GPU が見えてしまうためである。

## モデルの取得(導入時のみ外部通信)

```bash
scripts/fetch-models.sh                 # chat / embed / rerank
scripts/fetch-models.sh judge           # 判定モデル(既定はチャットと同じなので、別モデルにした時だけ)
# 利用許諾の同意が要るモデルの場合だけ。トークンは画面に出さずに読み込み、終わったら消す
read -rs -p 'HF_TOKEN: ' HF_TOKEN; echo; export HF_TOKEN; scripts/fetch-models.sh chat; unset HF_TOKEN
```

- **なぜ**: vLLM は実行時に `HF_HUB_OFFLINE=1` で起動し、社外へ通信しない。重みは導入時にこのスクリプトで置き場へ入れておく。
- **何をするか**: GPU を使わない一時コンテナ(`VLLM_IMAGE_POOL`、メモリ上限 `FETCH_MEM_LIMIT`)で、`.env` のモデルを `*_REVISION` のコミットで取得する。途中で止まっても、もう一度実行すれば続きから取る。取得後に「オフラインで同じ場所が引けるか」「`model.safetensors.index.json` のシャードが全部あるか」を確かめ、`OK … commit=… shards=…` と表示する。
- **xet を使わない**: スクリプトは `HF_HUB_DISABLE_XET=1` を必ず付ける。xet 経由の取得は無音で止まり、レジュームもできず、シャードが欠けたまま「完了」したことがある。手で取得する時も必ず付ける。
- **置き場**: `MODEL_CACHE_DIR` が空なら名前付きボリューム `MODEL_CACHE_VOLUME`(既定 llmops-serve-hf-cache)、指定すればその場所(絶対パス、または `./` で始まる層のディレクトリからの相対パス。例 `./models`)。`./` も `/` も付けない値(例 `hf-cache`)は compose が名前付きボリュームの名前として読み、`docker compose config` が止まるため、fetch-models.sh も取得の前に止める。既にある Hugging Face のキャッシュ(`hub/` を含むディレクトリ)を使うなら、その場所を `MODEL_CACHE_DIR` に書く。中のファイルは root の持ち物になる。
- **トークン**: `HF_TOKEN` は `.env` に書かない。コマンド行に値を書くとシェルの履歴に残るため、上の例のとおり `read -rs` で読み込んで `export` し、取得が終わったら `unset` する(スクリプトは名前だけをコンテナに渡し、値をコマンドラインに載せない)。
- **社内のミラー・プロキシ**: `HF_ENDPOINT`、`HTTPS_PROXY` などがシェルに設定されていれば、そのまま一時コンテナに渡す。
- 容量の目安: チャットのモデルが数十 GB、埋め込みとリランカーが各 1 GB 強。

## 起動(1 つずつ)

```bash
cd backend/serve
install -m 600 .env.example .env              # 初回のみ。値を直す
../../scripts/net.sh              # 初回のみ。backend の共有網を作る(パッケージ全体のスクリプト)
scripts/fetch-models.sh           # 初回とモデルを替えた時
DRY_RUN=1 scripts/up-serial.sh    # 起動せず、util の合計・空きメモリ・順番を確かめる
scripts/up-serial.sh              # vllm-chat → vllm-embed → vllm-rerank の順に起動
scripts/up-serial.sh vllm-judge   # 判定モデルを使う時だけ
```

- **なぜ 1 つずつか**: vLLM は起動時に util × メモリ を一度にまとめて確保しに行く。複数を同時に cold-start すると確保が重なってメモリが足りなくなり、統合メモリの機体ではホストごと停止することがある。`docker compose up -d` で 3 つを一斉に起動しない。
- **up-serial.sh が行うこと**: (1) `docker compose config` が通るか、(2) unified のとき、稼働中とこれから起動する分の util の合計が `GPU_UTIL_CEILING`(0.70)以下か、(3) unified のとき、空きメモリ(MemFree)が util × 総メモリ + 余裕(6 GB)以上あるか、(4) `PRE_UP_HOOK` があれば呼ぶ、(5) 1 つ起動して `/health` が 200 になるまで待つ(チャットは最大 2400 秒)、(6) 次へ。どこかで上がらなければ残りは起動しない。
- **チャットの cold-start は数回失敗することがある**: 起動時に KV キャッシュの領域が取れず(ログに `To serve at least one request …` や `No available memory for the cache blocks`)、コンテナが終了して自動で再試行し、数回目で上がることがある。up-serial.sh はその間待ち続ける。再試行の間にページキャッシュを回収(drop_caches)しない。回収すると毎回冷えた状態で重みを読み直すため、かえって失敗が続く。
- **起動前の判定を差し込む**: 機体に GPU の利用を判定する仕組みがある場合は、`.env` の `PRE_UP_HOOK` に判定コマンドを書く。up-serial.sh は各サービスの起動直前に `<コマンド> <サービス名> <util>` の形で呼び、0 以外で終われば起動しない。

## 確認

```bash
docker compose --env-file .env -f compose.yaml ps        # STATUS に (healthy) が出るか
scripts/smoke.sh                                         # 生成・埋め込み・リランクを 1 回ずつ通す
scripts/smoke.sh judge                                   # 判定モデルも
scripts/smoke.sh --hang-check                            # 処理中なのに生成が 20 秒進まないか
curl -s http://127.0.0.1:8000/v1/models                  # 配信中のモデル名
```

ゲートウェイの層から見えるかは、ゲートウェイのコンテナで `http://vllm-chat:8000/v1/models` などを引いて確かめる(同じ backend 網に参加していること)。

## 停止と再起動

```bash
DC="docker compose --env-file .env -f compose.yaml"
$DC stop vllm-chat                  # 1 つ止める
$DC --profile judge stop            # 全部止める(判定モデルを含む)
$DC restart vllm-chat               # 固まった時の復旧(cold-start になる。数分かかる)
$DC --profile judge down            # コンテナを消す。重みのボリュームは残る
```

- 再起動も cold-start である。複数を同時に再起動しない。全部を戻す時は、止めてから `scripts/up-serial.sh` で 1 つずつ起動する。
- `down -v` はボリューム(取得した重み)まで消すので使わない。
- **機体の再起動時**: `VLLM_RESTART=unless-stopped`(既定)のままだと、Docker の起動時に 3 つが同時に cold-start する。再試行を繰り返して 7〜9 分ほどで収まった実績はあるが、確保が時間的にずれて初めて収まる不安定な起動である。厳密に 1 つずつにしたい機体では `VLLM_RESTART=no` とし、機体の起動処理(systemd など)から `scripts/up-serial.sh` を呼ぶ。
- 設定(`.env`)を変えた時は、そのサービスを止めてから up-serial.sh で起動し直す(稼働中で /health が 200 のサービスは飛ばす)。

## 注意

1. **統合メモリの機体では gpu-memory-utilization の合計を 0.70 以下に保つ。** GPU のメモリは CPU 側のコンテナ群と共有している。合計が 0.80 の状態で cold-start が重なると、ホストが再起動した例がある。up-serial.sh は合計が `GPU_UTIL_CEILING` を超える起動を止める(この層の外で GPU を使う処理は数えないので、それも含めて管理する)。
2. **同時 cold-start をしない。** 致命傷になるのは定常の使用ではなく起動時の確保である。起動は up-serial.sh で 1 つずつ行う。機体の再起動時の扱いは「停止と再起動」のとおり。
3. **チャット(Gemma 4)は固まることがある。** 並列の構造化出力(guided)やツール呼び出しの最中に、エンジンが GPU の処理待ちのまま止まる不具合がある(低負荷でも起きた)。
   - 症状: 応答が返らず無限に待つ。GPU 使用率は高いのに消費電力が低い(空回り)。vLLM のログが `Running: N reqs` のまま生成 0 tokens/s で止まる。`/health` と `/v1/models` は 200 を返し続ける。
   - 見分け方: `scripts/smoke.sh --hang-check`(`/metrics` の `vllm:num_requests_running` が 1 以上なのに `vllm:generation_tokens_total` が増えない)。
   - 対処: プロセスは生きているので `restart: unless-stopped` では復帰しない。`docker compose … restart vllm-chat`(またはコンテナ名を指定して `docker restart`)で再起動する。復帰まで数分(実測では 6〜8 分)かかる。
   - 予防: `--no-async-scheduling` は外さない(根治ではなく、付けた後も再発した)。利用側で同時実行を絞る(長文・ツール呼び出しは同時 4 本まで、画像付きの要求は同時 3 本まで)、利用側に必ずタイムアウトを付ける。
4. **チャットに repetition_penalty を付けない・`--enforce-eager` にしない。** vLLM の repetition_penalty はプロンプトを含む全トークンにかかり、逐語引用を求める処理の出力が崩れた。`--enforce-eager` は統合メモリの機体で生成速度が大きく落ちた(メモリを絞りたい時は util を下げる)。埋め込みとリランカーは `--enforce-eager` で動かしており、問題は出ていない。
5. **この層の外で GPU を使う処理も合計に含めて管理する。** up-serial.sh が数えるのはこの層のサービスだけである。同じ機体で学習などを動かす時は、その分を差し引いて util を決めるか、`PRE_UP_HOOK` で判定を差し込む(「起動」の最後)。
6. **`--reasoning-parser` を付けない。** 付けると構造化出力が効かなくなる不具合がある。ツール呼び出しの解析器(`--tool-call-parser gemma4`)だけを付ける。
7. **チャットの util を 0.30 に下げない。** 0.30 では起動時の KV キャッシュが 16384 トークンの 1 本分に届かず、起動失敗を繰り返した。0.33 で解消した。メモリを空けたい時は `VLLM_CHAT_MAX_MODEL_LEN` を下げる方を先に検討する。
8. **リランカーの max-model-len は 8192 にする。** 1024 ではチャンクの 2.2% が長すぎて、リランクの依頼ごと 400 で拒否された(依頼の中の 1 件でも超えると全体が失敗する)。
9. **チャット用イメージに NGC の vLLM を使わない。** transformers 4 系のため Gemma 4 が起動しない。
10. **Hugging Face からの取得は `HF_HUB_DISABLE_XET=1` を付ける。** `HF_HUB_ENABLE_HF_TRANSFER=1` は付けない(NGC のイメージに hf_transfer が入っておらず即座に失敗する)。
11. **重みの置き場にシンボリックリンクを使う場合**: キャッシュの中身を別のディスクへのリンクにしていると、リンク先がコンテナ内に見えず起動できない。リンク先も同じパスでコンテナにマウントする(compose を重ねて volumes を足す)。
12. **メモリ上限(mem_limit)は CPU 側だけに効く。** GPU に載せた重みと KV キャッシュは数えられない。重みの読み込み中はページキャッシュで一時的に増える(実測ではチャットの起動時の最大が約 51 GB、定常は約 8 GB)。上限に当たった時はページキャッシュが回収される想定だが、プロセスが強制終了(終了コード 137)するなら上限を上げる。
13. **privileged**: 既定は true である。必要性は確かめていない。外す場合は `VLLM_PRIVILEGED=false` にして起動と smoke.sh を確かめる。

## よくある失敗

| 症状 | 原因 | 対処 |
|---|---|---|
| `required variable VLLM_IMAGE_CHAT is missing a value` | `.env` が無い、またはイメージ未記入 | `install -m 600 .env.example .env` してイメージを書く |
| `network llmops-backend declared as external, but could not be found` | 共有網が無い | パッケージの `scripts/net.sh` を実行する |
| チャットが起動と終了を繰り返し、ログに `To serve at least one request …` / `No available memory for the cache blocks` | 起動時に KV キャッシュの領域が取れない | 数回の再試行を待つ。続くなら他の GPU 処理を止める、または `VLLM_CHAT_MAX_MODEL_LEN` を下げる(util を上げる時は合計 0.70 以下を守る) |
| `Free memory on device … is less than desired GPU memory utilization` | 空きメモリが util 分に足りない | 他の GPU 処理を止める。ページキャッシュが占めているなら、再試行中でない時に回収してから起動する |
| up-serial.sh が「util の合計 … が上限 … を超える」で止まる | 載せようとした分の合計が上限を超える | どれかの util を下げる、または使わないサービスを止める |
| up-serial.sh が「free が足りない」で止まる | ページキャッシュが空きを占めている | 管理者権限で `sync; echo 1 > /proc/sys/vm/drop_caches` を実行してから再実行する。承知の上なら `FORCE=1` |
| 起動ログに `LocalEntryNotFoundError`、`couldn't connect to 'https://huggingface.co'`、`offline mode` など | 指定した版の重みが置き場に無い(実行時はオフライン) | `scripts/fetch-models.sh` を同じ `*_REVISION` で実行する。`MODEL_CACHE_DIR` の指定先を確かめる |
| 応答が返らない。GPU 使用率は高いが消費電力が低い。`/health` は 200 | チャットのエンジンが固まった(「注意」 3) | `scripts/smoke.sh --hang-check` で確かめ、`docker compose … restart vllm-chat` |
| リランクが 400(最大長を超える旨) | 入力が `--max-model-len` を超える | `VLLM_RERANK_MAX_MODEL_LEN=8192` を確かめる。利用側でチャンクを短くする |
| `unrecognized arguments: --task` | `--task` が廃止された新しい vLLM | `VLLM_RERANK_TASK_ARGS="--runner pooling"` |
| `model type gemma4` を認識しない旨の ValidationError | チャットに transformers 4 系のイメージを使っている | チャット用イメージ(transformers 5 系)を使う |
| コンテナが終了コード 137 で止まる(OOMKilled) | mem_limit が小さい | `VLLM_*_MEM_LIMIT` を上げる |
| `No CUDA GPUs are available` など GPU が見えない | GPU の割り当てが無い・privileged を外した影響 | `nvidia-smi` と NVIDIA Container Toolkit を確かめる。`VLLM_PRIVILEGED=true` に戻す |
| fetch-models.sh の進みが止まる | xet 経由の取得、または通信の問題 | スクリプトは xet を切っている。止めて再実行すれば続きから取る。プロキシの設定を確かめる |
| fetch-models.sh が 401 / 403 | 利用許諾の同意が要るモデル | Hugging Face で同意し、`read -rs -p 'HF_TOKEN: ' HF_TOKEN; echo; export HF_TOKEN; scripts/fetch-models.sh chat; unset HF_TOKEN` |
| fetch-models.sh が `NG … 欠けたシャード` | 取得が途中で壊れた | もう一度実行する(足りないものだけ取る) |

## ファイル

| ファイル | 役割 |
|---|---|
| `compose.yaml` | 4 サービスの定義(判定モデルは profile `judge`) |
| `compose.gpu-ids.yaml` | 独立 GPU の機体で GPU を振り分ける重ね合わせ |
| `.env.example` | 設定の雛形 |
| `scripts/up-serial.sh` | 1 つずつ起動する |
| `scripts/use-preset.sh` | 機体別の設定一式を `.env` に書き込む |
| `presets/*.preset` | 機体別の設定一式(`h200-1gpu`) |
| `scripts/fetch-models.sh` | 重みの取得(導入時のみ外部通信) |
| `scripts/smoke.sh` | 起動後の確認と固まりの確認 |
| `scripts/_env.sh` | スクリプト共通の処理(.env の読み取り) |

## 比較用の独立した候補配信

候補専用の機体または確保済みの GPU 枠を使う。`VLLM_STG_MODEL`、40桁の `VLLM_STG_REVISION`、`VLLM_IMAGE_STG` とモデル固有の引数を確認し、`scripts/fetch-models.sh stg` で重みのコミットを照合する。専用機では `docker compose --profile staging up -d vllm-stg` で候補だけを起動する。既定の公開ポートは8014。標準の起動対象には含まれない。機器と負荷条件がそろわない場合は性能判定を保留する。[配信先の照合手順](../../docs/model-switch-runbook.md)を参照。
