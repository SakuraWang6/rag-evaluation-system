FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /opt/rag-eval
COPY platform ./platform
COPY adapters/hybrid-rag ./adapter
RUN python -m pip install --no-cache-dir ./platform ./adapter \
    && python -m pip check \
    && useradd --uid 10001 --create-home --shell /usr/sbin/nologin ragworker

USER 10001:10001
ENTRYPOINT ["python", "-m", "rag_eval.worker.main"]
