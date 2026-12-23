# 托管控制面与模型网关

[Issue #8](https://github.com/SakuraWang6/rag-evaluation-system/issues/8) 提供 Java 21、Spring Boot 3.4 和虚拟线程的工作负载入口。Java 负责模型调用准入、限流和逐次计量。Python 继续负责原生契约、评分、回执验证与 Artifact 发布。[单机评测](../README.md) 可独立运行，无需启动 Java、PostgreSQL 或 Redis。

## 本地验证

准备 JDK 21 和可访问的 Docker Engine。在仓库根目录运行下列命令。

```sh
export JAVA_HOME=/Users/sakura/.local/share/mise/installs/java/zulu-21.54.201.0
./mvnw -f control-plane/pom.xml clean test
.venv/bin/python -m pytest -q platform/tests/rag_eval_platform/test_documentation_authority.py ci/tests
.venv/bin/python ci/check_ruff_differential.py --ruff "$PWD/.venv/bin/ruff"
```

其他机器将 `JAVA_HOME` 指向自己的 JDK 21。在本目录可直接运行 `./mvnw test`。Wrapper 固定 Maven 3.9.9。JUnit 5 使用 Testcontainers 启动隔离的 PostgreSQL 18 和 Redis 8，MockWebServer 在回环地址模拟上游。测试不读取真实模型凭据。仅演练一条从 Worker 到用量记录的路径时，在本目录运行以下命令。

```sh
./mvnw -Dtest=GatewayRoutingTest#tracesWorkerToProviderAndLedgerWithoutPersistingPayloads test
```

## 启动与配置

先创建空的托管数据库并授予应用账号 Flyway 迁移所需权限。使用独立 Redis 实例或隔离的命名空间，限制执行域和运维账号的访问。通过部署系统注入密钥。跨主机访问须使用受保护的服务网络和加密传输。

| 变量或配置 | 作用 |
| --- | --- |
| `JDBC_URL`、`DB_USER`、`DB_PASSWORD` | 默认连接 `jdbc:postgresql://localhost:5432/rag_eval`，账号 `rag_eval` |
| `SPRING_DATA_REDIS_URL` | Spring Data Redis 连接，默认本机 6379 |
| `GATEWAY_HMAC_SECRET` | 必填，至少 32 字节的独立随机密钥，仅供可信签发方和网关使用 |
| `gateway.providers` | 按提供方配置 `base-url` 与 `api-key`。地址包含 API 根路径，例如 `/v1`。仅允许 HTTPS 或回环 HTTP |
| `gateway.models` | 每个提供方和模型只有一个冻结版本，逐项配置 `provider`、`model`、`revision`、`routes`、`rps`、`tpm`、`minimum-tokens` 和 `concurrency` |
| `gateway.*`、`resilience4j.circuitbreaker.configs.default` | [超时、重试、缓存及熔断设置](src/main/resources/application.yml) |

默认没有上游路由。使用 [isrc 模板](src/main/resources/application-isrc.yml) 时，注入 `ISRC_LLM_API_KEY`、`ISRC_LLM_MODEL` 和已核验的 `ISRC_LLM_REVISION`。`ISRC_LLM_BASE_URL` 默认取 `https://llmapi.isrc.ac.cn/v1`。该模板只开放聊天。其他提供方和路由须使用独立配置明确声明。准备好数据库、Redis 和上述环境变量后，在本目录启动服务。

```sh
SPRING_PROFILES_ACTIVE=isrc ./mvnw spring-boot:run
```

默认 Actuator 仅公开健康检查 `/actuator/health`。服务启动后授权表为空。真实任务接入前，可通过 [集成测试](src/test/java/io/rageval/controlplane/GatewayTestSupport.java) 在同一进程注册合成许可。没有对外签发令牌或激活授权的 HTTP 接口。

## 许可和调用

1. 可信调度方构造 [ExecutionPermit](src/main/java/io/rageval/controlplane/security/ExecutionPermit.java)，调用 `InMemoryPermitRegistry.activate(permit)` 并以 `ExecutionTokens.issue(permit)` 签发限时令牌。两步相互独立。签名覆盖签发者、接收方及完整许可，采用无填充 Base64URL 编码的载荷与 HMAC-SHA256 签名，以点分隔。
2. `MODEL_CALL` 绑定登记、Job、Run、`sha256:` 计划摘要、租约代次和阶段。正式查询还绑定检查点、案例和同一题次的 `attempt_id`。许可固定研究模式、协议、`auth_scope`、缓存政策与 `provider/model@revision` 白名单。独立复核使用 `REVIEW_CALL` 和 `review` 阶段，校验 `sha256:` 加上对路由、单个换行和原始请求字节计算的十六进制摘要，无需借用任务租约。
3. Worker 通过 `Authorization: Bearer <token>` 请求网关。授权在到达、读取请求体后和每次重新尝试前核验。缺失、签名无效或过期返回 401，越权或撤销返回 403，计划漂移或旧租约返回 409。准入决定写入 `gateway_permit_audit`。
4. 发送 UTF-8 JSON，`model` 使用冻结名称。多提供方同名时必须带 `X-Provider`。提供方凭据只在出站请求中注入。拒绝流式调用、未知路径和未声明的模型。请求上限 4 MiB，上游响应上限 16 MiB。若上游明确报告不匹配的模型或版本，暂停核查。

| POST 路径 | 输入 |
| --- | --- |
| `/v1/chat/completions` | 聊天请求，含 `model`、`messages` |
| `/v1/embeddings` | 向量请求，含 `model`、`input` |
| `/v1/rerank` | 重排请求，含 `model`、`query`、`documents` |
| `/v1/unmetered-external` | 空请求体，必须带 `Idempotency-Key`。记录一次 `UNMETERED_EXTERNAL`，提供方、模型、耗时、用量和缓存状态均为 SQL NULL |

每次逻辑操作使用独立的 `Idempotency-Key`。同一授权范围、操作和键在重新鉴权后只返回原调用引用，内容不符返回 `409 IDEMPOTENCY_CONFLICT`。兼容未提供键的模型客户端时，每个请求视为新调用。**关闭 Worker 和 SDK 自动重试**，交由网关判定是否可重试。

`X-Trace-Id` 接受 `tr_` 加 4 至 64 个十六进制字符或 32 位十六进制标识，缺失或无效时自动生成。响应携带 `X-Trace-Id`、`X-Call-Id` 和 `Cache-Control: no-store`。错误正文只包含安全字段。

```json
{"code":"INDETERMINATE","message":"Execution could not be confirmed. Do not replay this call.","retryable":false,"indeterminate":true,"call_id":"7274ace1-e27c-4842-9713-97f662f65d02","trace_id":"tr_61ae"}
```

## 限流、计量与恢复

- [Lua](src/main/resources/lua/acquire.lua) 按提供方和模型原子扣减 RPS 与 TPM 令牌桶。预估量取两者较大值，即每个候选的最小预留量乘以候选数，或规范 JSON 字节数除以四向上取整再加各候选的输出上限。实际用量只采集上游报告的非负整数。Redis 无法确认额度时停止发送。并发槽和 Resilience4j 熔断器在单个 JVM 内生效。
- 默认最多三次尝试，共用 45 秒调用期限，连接超时 2 秒，读写超时 30 秒。仅本地可恢复拒绝、发出 HTTP 请求前的连接失败、带唯一 `X-Upstream-Executed: false` 证据的 429、502、503 可重试。使用指数退避和随机抖动，遵守 `Retry-After` 秒数或 HTTP 日期。若无法在期限内等完，直接结束。次数用尽或熔断时按登记的失败政策处理，保留原题次与额度。
- 只对明确选择 `DEV`、`OPT_IN_ENABLED` 且协议允许的确定性请求使用 Redis 响应缓存。聊天还要求显式零温度和整数种子。封存与 `FORMAL_LATENCY` 禁止读取和写入。缓存键覆盖提供方、模型及版本、用途、授权范围、路径和完整规范请求。缓存默认保留 5 分钟。命中计为一次 `CACHE_HIT`，不访问上游。
- [V1 迁移](src/main/resources/db/migration/V1__init_llm_usage_ledger.sql) 以 `(call_id, attempt_no)` 唯一标识尝试。每次发送前先独立提交保守的 `INDETERMINATE` 行，完成后只允许结算一次。`finished_at IS NULL` 表示尚未结算，可能仍在执行。按 `ingestion`、`warmup`、`query`、`review` 汇总时，重试已计入阶段总量。日志与用量表不保存提示、回答、密钥或 Gold。
- 发送后超时、连接中断和缺少拒绝证据的错误均禁止重放。查询结果不明时发布 [ReviewRequired](src/main/java/io/rageval/controlplane/recovery/QueryRecovery.java)，暂停该题次许可。Worker 在查询中失联且没有已验证的持久回执时，调度方调用 `QueryRecovery.workerLost(permit, false)`。模型调用成功本身不能证明整题回执已落盘。
- 当前授权注册表限单进程，重启后失效。#9 负责持久化 `UNKNOWN` 检查点和 `NEEDS_REVIEW` 任务、恢复对账并补齐组合外键。#9 和 #15 可通过 `@Primary ExecutionPermitVerifier` 接入数据库许可状态。模型限流不扣减封存额度。当前无法核实完整计量范围和价格版本，带硬性费用上限的准入请求返回 `409 COST_LIMIT_UNVERIFIABLE`。

边界依据见[架构](../docs/design/03-architecture.md)、[数据模型](../docs/design/04-data.md)、[接口与故障处理](../docs/design/05-interfaces.md)及[验收矩阵](../docs/design/07-acceptance.md)。
