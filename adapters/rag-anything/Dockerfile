# From the evaluation repository root:
# docker build -f adapters/rag-anything/Dockerfile -t rag-eval-adapter-rag-anything:0.1.0 .
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /opt/rag-eval
# The native DOCX path converts Office documents before invoking MinerU.
RUN apt-get update \
    && apt-get install --no-install-recommends -y git ca-certificates \
        libreoffice-writer libgl1 libglib2.0-0 libxcb1 \
    && rm -rf /var/lib/apt/lists/*
COPY platform ./platform
COPY adapters/rag-anything ./adapter
RUN python -m pip install --no-cache-dir ./platform ./adapter -r adapter/requirements-worker.txt \
    && python -m pip check \
    && useradd --uid 10001 --create-home --shell /usr/sbin/nologin ragworker

USER 10001:10001
ENTRYPOINT ["python", "-m", "rag_eval.worker.main"]
