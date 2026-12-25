# From the evaluation repository root:
# docker build -f adapters/lightrag/Dockerfile -t rag-eval-adapter-lightrag:0.1.0 .
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /opt/rag-eval
RUN apt-get update \
    && apt-get install --no-install-recommends -y git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY platform ./platform
COPY adapters/lightrag ./adapter
RUN python -m pip install --no-cache-dir ./platform ./adapter -r adapter/requirements-worker.txt \
    && python -m pip check \
    && useradd --uid 10001 --create-home --shell /usr/sbin/nologin ragworker

USER 10001:10001
ENTRYPOINT ["python", "-m", "rag_eval.worker.main"]
