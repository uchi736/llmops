# front/jobs: 最適化・評価ジョブのイメージ(llmops-jobs:${JOBS_TAG})
#   導入時のみ外部通信: ベースイメージと Python パッケージ(requirements.lock)の取得。
#   実行時は社外へ出ない(下の ENV で litellm / dspy のモデル情報の取得と MLflow の利用統計を止める)。
# ベースは python 3.12.13-slim(複数アーキテクチャの索引の digest で固定)
FROM python:3.12.13-slim@sha256:423ed6ab25b1921a477529254bfeeabf5855151dc2c3141699a1bfc852199fbf

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# 依存は版を完全に固定(どの dspy / mlflow / optuna で回したかをイメージに焼く)
COPY requirements.lock /app/requirements.lock
RUN pip install --no-cache-dir -r /app/requirements.lock

COPY app/*.py /app/

# 実行時に社外へ通信しないための設定
#   LITELLM_LOCAL_MODEL_COST_MAP: litellm と dspy が起動時に GitHub からモデルの料金表を取りに行くのを止める(同梱の写しを使う)
#   MLFLOW_DISABLE_TELEMETRY / DO_NOT_TRACK: MLflow クライアントの利用統計の送信を止める
#   HF_HUB_OFFLINE: Hugging Face Hub への問い合わせを止める(トークナイザはファイルから読む)
ENV LITELLM_LOCAL_MODEL_COST_MAP=True \
    MLFLOW_DISABLE_TELEMETRY=true \
    DO_NOT_TRACK=true \
    HF_HUB_OFFLINE=1

ENTRYPOINT ["python", "/app/p0_flywheel.py"]
