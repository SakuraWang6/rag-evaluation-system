# 托管控制面与模型网关

[Issue #9](https://github.com/SakuraWang6/rag-evaluation-system/issues/9) 在 [#8 模型网关](https://github.com/SakuraWang6/rag-evaluation-system/issues/8) 上接入 PostgreSQL 任务、租约与检查点。Java 21 负责托管队列、模型准入、限流与逐次计量。Python 负责原生契约、评分、回执验证与 Artifact 发布。[单机评测](../README.md) 可独立运行，无需启动 Java、PostgreSQL 或 Redis。

## 本地验证

准备 JDK 21、可访问的 Docker Engine 和已安装平台及测试依赖的 Python 环境。跨语言测试优先选用仓库的 `.venv/bin/python`，找不到时使用 `python3`。在仓库根目录运行下列命令。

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

## 托管任务

调度默认关闭。在独立的受控目录中准备已核验的 Release、System 和通过 `create-experiment` 固定的运行计划。该目录须支持文件锁、硬链接和原子重命名，不能由单机实例同时挂载。用部署系统为两端注入同一份至少 32 字节的随机密钥，Java 读取 `JOBS_HMAC_SECRET`，Python 读取 `RAG_EVAL_SERVICE_SECRET`。它也保护待对账的磁盘回执，保留期内须能验证原密钥。网关使用另一份独立密钥。

在仓库根目录启动仅提供内部接口的 Python 实例，再在另一个终端启动控制面。

```sh
RAG_EVAL_CONTROL_URL=http://127.0.0.1:8080 \
  .venv/bin/rag-eval --home "$MANAGED_HOME" serve --managed-worker --port 8765
JOBS_DISPATCH_ENABLED=true ./mvnw -f control-plane/pom.xml spring-boot:run
```

| 设置 | 用途 |
| --- | --- |
| `JOBS_PYTHON_URL` | 默认 `http://127.0.0.1:8765`。跨主机使用 HTTPS 和受限服务网络 |
| `JOBS_PROXY_SECRET` | 可信入口持有的独立密钥。入口先移除客户端自报身份，再注入 `X-Proxy-Secret`、`X-Principal-Id`、`X-Role`。未配置时人员接口拒绝访问 |
| `JOBS_MAX_ACTIVE`、`JOBS_MAX_CASES` | 默认最多 2 个活动任务，每个计划的题目并发上限为 16。正式时延任务独占执行时段，每轮遵守冻结的预热及串行协议 |
| `JOBS_POLL_MS`、`JOBS_LEASE_SECONDS` | 默认每 1000 毫秒扫描队列，租约为 90 秒。接管提升代次，原执行者的写入失效 |

### 准入和操作

[V2 迁移](src/main/resources/db/migration/V2__job_orchestration_and_checkpoints.sql) 提供 #15 的准入边界。由受信登记服务调用 `PythonClient.resolve(experimentId)` 取得元数据，将原返回对象写入 `job_admissions.expected`，同步固定 `experiment_id`、`plan_ref`、`plan_digest`、人员、研究、登记、套件、成员、配置及执行策略。Python 在创建 Run 前逐项复核。封存登记必须已有对应的 `job_grants`，任一套件授权失效即停止整个登记。当前没有对外的额度分配或披露接口。仅用合成材料演练，正式封存部署仍需 #15 的审批与访问治理。

- `execution_policy` 包含正整数 `concurrency`，以及与计划一致的 `formal_latency`、`warmup_queries`。可选 `allowed_models` 为 `provider/model@revision` 列表。确证未执行且网关重试耗尽时，`failure_policy` 默认 `fail`，也可登记为 `unavailable` 以保留核验过的失败案例。
- 同索引对照预先登记相同的 `index_snapshot`，含 `group_id` 和有序 `experiment_ids` 数组。先提交 A · Native Mix，再提交 B · Protected Text + KG。Java 绑定同登记、同授权、同成员的来源任务，B 等待 A 完成。Python 重新计算快照内容摘要，按轮次核对构建输入、来源回执和版本，再复制到隔离目录。
- `POST /api/v1/jobs` 只接受 `{"admission_id":"<uuid>"}`。写入带 `Idempotency-Key`。同主体同操作的同键异文返回 `409 IDEMPOTENCY_CONFLICT`。通过 `GET /api/v1/jobs` 或 `GET /api/v1/jobs/{id}` 查看授权范围内的任务。研究者只可操作自己的开发任务。
- `POST /api/v1/jobs/{id}/cancel` 和 `/resume` 带 `reason`，并将查询返回的 ETag 放入 `If-Match`。已进入发布阶段禁止取消。过期租约由调度器接管，在途结果未明时进入 `NEEDS_REVIEW`。
- 审批者向 `POST /api/v1/jobs/{id}/resolve` 提交相同的版本头和 `attempt_id`、`evidence_digest`、`reason`、`disposition`。选择 `RECEIPT` 时 Python 须验明原尝试的受控回执与依据摘要相同。仅在核查证实未发出时才能选择 `NOT_DISPATCHED`，留存旧尝试审计并允许签发新 ID。以上两种决定后显式调用 `/resume`。选择 `TERMINATE` 则终止该任务。

### 恢复与验证

内部请求按用途、任务、计划摘要和租约代次签名。Python 在 `managed/<run_id>/` 保存受理映射及逐题回执，Java 仅保存引用和摘要。Python 先持久化再回调，重启后先对账。发布前 Java 比对完整题次集合，Python 验证并原子提交 Artifact 2.0。通知丢失时使用原授权复验既有记录。撤销或到期后隔离待查，无自动重发、补发布或披露。状态变化与 `run_events` 同事务提交，SSE 由 #10 接入。

每次接管或首次执行时，Python 先核对本地版本和计划，再用 `admit` 回调确认登记、原授权与当前租约，成功后才写入 RunRecord。拒绝或失联时不新建本地运行。共享索引的来源任务一旦失败或被取消，调度器将等待它的任务记为 `FAILED / INDEX_SOURCE_UNAVAILABLE`，不重建替代索引。

[故障演练](src/test/java/io/rageval/controlplane/ManagedJobsTest.java) 用真实 FastAPI 子进程、隔离 Worker、合成 DOCX、模拟模型服务和两个 Testcontainers 检验 30 个任务、300 个正式题次。两个场景均在第 205 次暂停，保留 204 个已核验项、1 个未知项和 95 个未发起项。

- **许可响应丢失**时，Worker 尚未收到题目。由审批者核实未发出并明确恢复后，使用原来的两份授权完成全部 300 个题次。
- **上游已收到请求体后超时**时，网关账本保留发送证据。系统拒绝未发出声明和直接续跑，保持待核查状态。

另有独立的 Worker 崩溃、回执丢失、索引篡改和发布后进程退出测试。保管员可在受控环境用 `rag-eval --home "$MANAGED_HOME" verify-run <run_id>` 复验结果。

## 许可和调用

1. 调度方根据已登记的范围构造 [ExecutionPermit](src/main/java/io/rageval/controlplane/security/ExecutionPermit.java)，以 `ExecutionTokens.issue(permit)` 签发限时令牌。签名覆盖签发者、接收方及完整许可，采用无填充 Base64URL 编码的载荷与 HMAC-SHA256 签名，以点分隔。托管任务每次通过 PostgreSQL 核对授权。独立网关演练沿用进程内的 `InMemoryPermitRegistry`。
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
- 发送后超时、连接中断和缺少拒绝证据的错误均禁止重放。查询结果不明时网关发布 [ReviewRequired](src/main/java/io/rageval/controlplane/recovery/QueryRecovery.java)。Worker 在查询中失联且没有持久化核验回执时，Python 报告未知结果。任一路径都将数据库检查点变为 `UNKNOWN`、任务变为 `NEEDS_REVIEW`。模型调用成功本身不能证明整题回执已落盘。
- [托管模型传输](../platform/src/rag_eval/managed/gateway.py) 支持共享适配器传输层的 OpenAI 格式聊天、嵌入和重排。原生 Ollama 协议及由目标进程自行发起的调用不在此计量范围内。部署方须另行限制 Worker 的出站网络。缺少可验证的版本或无法证明完整计量时，不应据此宣称正式对照成立或承诺硬性费用上限。

边界依据见[架构](../docs/design/03-architecture.md)、[数据模型](../docs/design/04-data.md)、[接口与故障处理](../docs/design/05-interfaces.md)及[验收矩阵](../docs/design/07-acceptance.md)。
