FROM eclipse-temurin:21-jdk-jammy AS build-control
WORKDIR /build/control-plane
# The wrapper pins the ZIP digest and otherwise falls back to a different tarball.
RUN apt-get update && apt-get install -y --no-install-recommends unzip && apt-get clean
COPY control-plane/.mvn/ .mvn/
COPY control-plane/mvnw control-plane/pom.xml ./
COPY platform/src/rag_eval/managed/protocols.json ../platform/src/rag_eval/managed/protocols.json
COPY control-plane/src/main/ src/main/
RUN --mount=type=cache,target=/root/.m2 ./mvnw -B -ntp -Dmaven.test.skip=true package

FROM eclipse-temurin:21-jre-jammy AS control
WORKDIR /opt/demo
COPY --from=build-control /build/control-plane/target/control-plane-*.jar ./app.jar
COPY demo/application-demo.yaml ./
USER 10001:10001
ENTRYPOINT ["java", "-jar", "app.jar"]

FROM node:24.12.0-bookworm-slim AS build-web
WORKDIR /build/webui
COPY webui/package*.json ./
RUN --mount=type=cache,target=/root/.npm npm ci --no-fund --no-audit
COPY contracts/ ../contracts/
COPY webui/ ./
RUN VITE_SYNTHETIC_DEMO=1 npm run build:managed

FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /opt/demo

FROM base AS bootstrap
COPY demo/bootstrap.py ./
CMD ["python", "bootstrap.py"]

FROM base AS webui
COPY --from=build-web /build/webui/dist-managed/ ./dist/
COPY demo/web.py ./
USER 10001:10001
CMD ["python", "web.py"]

FROM base AS mock
COPY demo/mock.py ./
USER 10001:10001
CMD ["python", "mock.py"]

FROM base AS build-engine
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy
RUN --mount=type=cache,target=/root/.cache python -m pip install uv==0.13.5
WORKDIR /opt/app
COPY pyproject.toml uv.lock ./
COPY adapters/ adapters/
COPY platform/ platform/
RUN --mount=type=cache,target=/root/.cache uv sync --frozen --no-dev --compile-bytecode --no-editable --package rag-eval-adapter-hybrid-rag

# The managed engine spawns a fresh Worker over loopback HTTP. No Docker socket or sibling checkout.
FROM base AS engine
# Worker termination needs the process table to distinguish zombies and track detached children.
RUN apt-get update && apt-get install -y --no-install-recommends procps && apt-get clean
COPY --from=build-engine /opt/app/.venv/ /opt/app/.venv/
ENV PATH="/opt/app/.venv/bin:${PATH}" RAG_EVAL_CONTROL_URL=http://127.0.0.1:8080 HOME=/tmp
COPY demo/driver.py demo/deployment.json demo/fixtures.json ./
USER 10001:10001
ENTRYPOINT ["python", "driver.py"]
CMD ["engine"]
