# 托管控制面与模型网关

[#9 托管任务](https://github.com/SakuraWang6/rag-evaluation-system/issues/9) 在 [#8 模型网关](https://github.com/SakuraWang6/rag-evaluation-system/issues/8) 上接入 PostgreSQL 任务、租约与检查点。[#15 封存研究](#封存研究演练) 增加预登记、跨域额度、独立披露和只追加审计。Java 21 负责授权、托管队列、模型准入与逐次计量。Python 负责原生契约、评分、回执验证、Artifact 和报告快照。[单机评测](../README.md) 可独立运行，无需启动 Java、PostgreSQL 或 Redis。

## 本地验证

准备 JDK 21、可访问的 Docker Engine 和 uv。工作区同步会安装平台、适配器及其测试依赖。将 `JAVA_HOME` 指向本机 JDK 21 的根目录。跨语言测试优先选用仓库的 `.venv/bin/python`，找不到时使用 `python3`。在仓库根目录运行下列命令。

```sh
"$JAVA_HOME/bin/java" -version
uv sync --locked --python 3.12.12 --all-packages --extra test
./mvnw -f control-plane/pom.xml clean test
.venv/bin/python -m pytest -q platform/tests/rag_eval_platform/test_documentation_authority.py
uv run --no-project --python 3.11.15 --with pytest==9.1.1 --with pyyaml==6.0.3 pytest -q ci/tests
uv run --no-project --python 3.11.15 --with ruff==0.16.1 --with pyyaml==6.0.3 python ci/check_ruff_differential.py
```

在本目录可直接运行 `./mvnw test`。Wrapper 固定 Maven 3.9.9。JUnit 5 使用 Testcontainers 启动隔离的 PostgreSQL 18 和 Redis 8，MockWebServer 在回环地址模拟上游。测试不读取真实模型凭据。仅演练一条从 Worker 到用量记录的路径时，在本目录运行以下命令。

```sh
./mvnw -Dtest=GatewayRoutingTest#tracesWorkerToProviderAndLedgerWithoutPersistingPayloads test
```

真实 A/B/C、A/B/C/D 验收单独运行。先按[本地开发与同索引对照](../adapters/lightrag/README.md#本地开发与同索引对照)安装独立 Worker 并准备分词器缓存，再在仓库根目录执行。

```sh
export RAG_EVAL_LIGHTRAG_WORKER_PYTHON="$PWD/.workspace/workers/lightrag/bin/python"
export TIKTOKEN_CACHE_DIR="$PWD/.workspace/tiktoken"
./mvnw -f control-plane/pom.xml -Dtest=NativeLightRagGatewayIT test
# 同一组合成文档与模拟服务，改为显式登记的 1024 维向量
./mvnw -f control-plane/pom.xml -Dtest=NativeLightRagGatewayIT -Drageval.it.embedding1024=true test
```

[原生集成测试](src/test/java/io/rageval/controlplane/NativeLightRagGatewayIT.java) 使用合成文档、实际 LightRAG 服务和回环模拟模型。每组重复两轮。A 建库，B 挂载同轮快照，C 重新构建 BM25 和向量索引，D 只向模型发送指令和问题。测试按 `X-Call-Id` 核对上游请求、提供方、路由、冻结版本和报告资格。另一用例让回答请求返回无拒绝执行证据的 502，核对只发一次、检查点转为 `UNKNOWN` 且任务不能直接续跑。该演练不评估真实模型效果。

### 本机 BGE-M3 集成验收

可选验收使用与上面相同的 Worker 和合成文档，生成继续使用模拟服务。Java 直接将嵌入发往本机 Ollama 的 OpenAI 兼容端点。准备运行中的独立实例，预置 `bge-m3:latest`，事先从可信清单核对版本。测试只连接 `127.0.0.1`，不会拉取模型或修改服务设置。沿用上面的两个环境变量，按实际端口与已核准的摘要执行。

```bash
./mvnw -f control-plane/pom.xml -Dtest=NativeLightRagGatewayIT \
  -Drageval.it.ollamaPort=11434 \
  -Drageval.it.ollamaDigest=sha256:7907646426070047a77226ac3e684fbbe8410524f7b4a74d02837e43f2146bab test
```

[验收配置](src/test/java/io/rageval/controlplane/NativeEmbedding.java)在每个用例前后从 `/api/tags` 校验完整清单摘要。只为本机模型测试将网关读超时调整到 20 秒，调用上限为 30 秒，以涵盖模型冷启动。上例摘要来自本次验收，标签将来可能指向其他版本。若不符，停止并独立核实来源。标签检查无法替代受控环境的模型存储权限。

2026-12-23 在独立的 Ollama 0.32.5 实例上实测上述版本，使用合成材料、同轮已核验快照、真实 1024 维嵌入和模拟生成。A/B/C、A/B/C/D 各执行两轮，分别有 38、40 次成功调用和同数账本行。两批均包含 20 个嵌入请求，共 496 个嵌入输入 Token（每批）。加 D 只增加 2 次生成。独立故障用例检查回答结果不明时禁止重发。数值只描述此测试输入，不能据此比较真实生成质量或成本。

## 启动与配置

先创建空的托管数据库。部署时使用独立 Flyway 迁移账号，运行账号只授予必要的表和序列权限，禁止拥有表、执行 DDL 或清空表。`audit_logs` 仅允许查询与追加。使用独立 Redis 实例或隔离的命名空间，限制执行域和运维账号的访问。通过部署系统注入密钥。跨主机访问须使用受保护的服务网络和加密传输。

登记、审批、报告版本和披露记录按只读、追加授权。其中四张不可变表还需要 [PostgreSQL 行锁权限](https://www.postgresql.org/docs/18/sql-select.html#SQL-FOR-UPDATE-SHARE)。下例仅补充加锁所需的列权限，表上的 `immutable` 或 `immutable_admission` 触发器仍拒绝实际改写。请将 `rag_eval_runtime` 替换为运行账号。

```sql
GRANT UPDATE (registration_id) ON experiment_registrations TO rag_eval_runtime;
GRANT UPDATE (pool_id) ON holdout_pools TO rag_eval_runtime;
GRANT UPDATE (admission_id) ON job_admissions TO rag_eval_runtime;
GRANT UPDATE (disclosure_id) ON disclosures TO rag_eval_runtime;
```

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

默认 Actuator 仅公开健康检查 `/actuator/health`。独立鉴权的进度流和指标见[进度与监控](#进度与监控)。服务启动后授权表为空。真实任务接入前，可通过 [集成测试](src/test/java/io/rageval/controlplane/GatewayTestSupport.java) 在同一进程注册合成许可。没有对外签发令牌或激活授权的 HTTP 接口。

## 托管任务

调度默认关闭。保管员在独立的受控目录中用 `managed-deploy` 固定安装及路由，再用 `create-suite-plans` 生成套件计划。普通单机 `create-experiment` 只能访问公开目录。该目录须支持文件锁、硬链接和原子重命名，不能由单机实例同时挂载。用部署系统为两端注入同一份至少 32 字节的随机密钥，Java 读取 `JOBS_HMAC_SECRET`，Python 读取 `RAG_EVAL_SERVICE_SECRET`。它也保护待对账的磁盘回执，保留期内须能验证原密钥。网关使用另一份独立密钥。

计划批次绑定评分器源码摘要。升级评分器后，用原套件和部署重新运行 `create-suite-plans` 会得到新的实验 ID。运行时仍会拒绝评分器与冻结计划不一致的任务。旧计划、运行结果和已占用的额度保留。若涉及封存研究，新计划须重新登记和独立审批，不能沿用旧授权。

在仓库根目录启动仅提供内部接口的 Python 实例，再在另一个终端启动控制面。

```sh
RAG_EVAL_CONTROL_URL=http://127.0.0.1:8080 \
  .venv/bin/rag-eval --home "$MANAGED_HOME" serve --managed-worker --port 8765
JOBS_GOVERNANCE_ENABLED=true JOBS_DISPATCH_ENABLED=true ./mvnw -f control-plane/pom.xml spring-boot:run
```

| 设置 | 用途 |
| --- | --- |
| `JOBS_PYTHON_URL` | 默认 `http://127.0.0.1:8765`。跨主机使用 HTTPS 和受限服务网络 |
| `JOBS_PROXY_SECRET` | 可信入口持有的独立密钥。入口先移除客户端自报身份，再注入 `X-Proxy-Secret`、`X-Principal-Id`、`X-Role`。未配置时人员接口拒绝访问 |
| `JOBS_GOVERNANCE_ENABLED` | 默认关闭。设为 `true` 开放套件、登记、审批、研究级启动、披露和审计接口。调度另由 `JOBS_DISPATCH_ENABLED` 控制 |
| `JOBS_MAX_ACTIVE`、`JOBS_MAX_CASES` | 默认最多 2 个活动任务，每个计划的题目并发上限为 16。正式时延任务独占执行时段，每轮遵守冻结的预热及串行协议 |
| `JOBS_POLL_MS`、`JOBS_LEASE_SECONDS` | 默认每 1000 毫秒扫描队列，租约为 90 秒。接管提升代次，原执行者的写入失效 |

### 固定嵌入维度

保管员先核验模型的不可变版本和原生向量长度。若显式指定维度，Java 的 `gateway.models` 条目只允许一条 `/v1/embeddings` 路由，且须与 `managed-deploy` 的 `models.embedding` 同时填写相同的 `dimensions` 正整数（1 至 65536）。例如 1024 维模型在两处都填 `1024`。生成模型不接受该字段，Closed-Book 不取得嵌入许可。

- 维度进入连接配置、计划、Worker 探测摘要及缓存范围。LightRAG 还将维度写入索引身份，向原生进程传入 `EMBEDDING_DIM` 并关闭请求端缩维。未声明维度的现有部署继续使用原有协议，原生 LightRAG 默认 1536 维。
- 重新部署后须重新冻结计划。准入发现不匹配时返回 409，显式请求其他维度时网关在派发前返回 422。对已登记维度的路由，网关在记成功和缓存之前检查返回的模型、批大小、索引顺序、向量长度和有限数值。派发后发现异常按 `INDETERMINATE` 处理，保留账本，禁止自动重试。
- 同一台主机的开发环境可以为嵌入单独配置 `http://127.0.0.1:11434/v1` 和独立占位凭据。模型标签只表示请求名称，需另取经核验的完整清单摘要作为 `revision`。在隔离部署中固定模型文件，避免运行期间标签漂移。演示容器的回环地址指向容器自身。

### 从空目录准入

先用临时 PostgreSQL、Redis、隔离的 Python 进程及模拟模型复现完整路径。仓库根目录的 `.venv` 需安装平台、测试依赖和 Hybrid 适配器。测试仅用 SQL 清理测试库和核对结果。

```sh
./mvnw -f control-plane/pom.xml -Dtest=ControlledWorkflowTest test
```

[ControlledWorkflowTest](src/test/java/io/rageval/controlplane/ControlledWorkflowTest.java) 从两篇合成论文生成开发和封存套件，分别验证开发调度与封存预览。模拟上游的路由只在集成测试中生效。实际部署须先核验模型不可变版本，确保 Java 的路由、模型能力与以下配置一致。Python 不接收真实提供方地址和凭据。部署配置和解释器由受控服务账号维护，请勿接收研究者上传的可执行文件。

```sh
# 在仓库根目录运行，MANAGED_HOME 指向空目录，服务密钥由部署系统注入
managed_eval() { .venv/bin/rag-eval --home "$MANAGED_HOME" "$@"; }
managed_eval init --managed
managed_eval quick-demo --managed --build-only > demo.json
cat > development.json <<EOF
{
  "protocol_version": "development/1",
  "workers": {"dev": {"connection_id": "demo-hybrid", "python_executable": "$PWD/.venv/bin/python"}},
  "verified_at": "2026-09-01T00:00:00Z",
  "models": {
    "llm": {"provider": "mock", "model": "test-chat", "revision": "r1"},
    "embedding": {"provider": "mock", "model": "test-embed", "revision": "r1"}
  }
}
EOF
deployment=$(managed_eval managed-deploy development.json | jq -er .deployment_digest)
jq -c '.[]' demo.json | while read -r suite; do
  managed_eval create-suite-plans "$(echo "$suite" | jq -r .suite_key)" \
    "$(echo "$suite" | jq -r .revision)" --digest "$(echo "$suite" | jq -r .manifest_digest)" \
    --owner owner --seed 17 --deployment "$deployment" | jq -ec '.plans[]'
done
```

开发套件必须指明研究者主体。将输出的每条 `{"experiment_id":"…","plan_digest":"sha256:…"}` 交给对应的研究者。本人经可信入口依次向 `POST /api/v1/development-admissions` 提交这条引用，再向 `POST /api/v1/jobs` 提交上一步返回的 `{"admission_id":"…"}`。两个请求各带独立的 `Idempotency-Key`。同键重放返回原资源。提交前会再次验证版本和主体。开发路径不申请封存授权，也不占额度。

开发准入请求可增加 `"cache_policy":"OPT_IN_ENABLED"`。默认 `DISABLED`。仅当同一研究者在完全相同的冻结开发计划下显式启用时，新的独立准入才可复用确定性模型响应。网关根据计划摘要和所有者生成缓存范围，研究者无法指定范围。每次读取仍须通过实时许可校验，命中单独记账。正式时延协议拒绝启用，封存许可始终禁用。复现场景见[后端压测](../benchmarks/README.md)。

**生成封存计划**时，保管员在同一受控目录对审核过的来源及元数据执行以下命令。示例中的 `SOURCE`、`METADATA` 由保管员提供，`REVIEW_DIGEST` 来自 `import-public --managed --review-output` 的私有预览。已分配的冻结版本无需重新导入。

```sh
managed_eval import-public "$SOURCE" --managed --metadata "$METADATA" \
  --review-digest "$REVIEW_DIGEST" --suite-key papers --holdout-families 1 > imported.json
digest=$(jq -er '.suites[] | select(.split == "sealed_test") | .manifest_digest' imported.json)
managed_eval verify-suite papers-internal-holdout 1 --managed --digest "$digest"
deployment=$(managed_eval managed-deploy study.json | jq -er .deployment_digest)
managed_eval create-suite-plans papers-internal-holdout 1 --digest "$digest" \
  --deployment "$deployment" --seed 17 --repetitions 2 > registration-input.json
```

`study.json` 沿用上述配置格式，将 `protocol_version` 和 `workers` 一起替换。每组均须有独立 `connection_id` 和绝对解释器路径。

- `native-context/1` 必选 A、B，二者使用同一 LightRAG 安装并在各自的 Worker 条目填写相同的 `expected_target_source_digest`。可选 C 为 Hybrid，D 为 Closed-Book。默认只给 D 分配生成模型。原生四组的可执行示例见 [NativeLightRagGatewayIT](src/test/java/io/rageval/controlplane/NativeLightRagGatewayIT.java) 和[合成输入](../platform/tests/rag_eval_platform/planning_inputs.py)。
- `hybrid-version/1` 的 `baseline`、`candidate` 分别指向两个实际版本不同的 Hybrid 安装。保留相同模型、配置与计量规则。

部署时仅在无文档的工作目录探测 Worker 健康状态。用返回的部署摘要一次冻结全部成员，复核套件、分区、Release、系统和 Worker 版本后才发布整批引用。重复执行相同命令得到同一批计划。封存命令不带 `--owner`，输出可直接作为 `POST /api/v1/suites` 的请求体，研究者随后通过 `POST /api/v1/studies` 和 `GET /api/v1/studies/{id}/preview` 查看规模与摘要。至此没有模型推理，也没有额度占位。

### 封存研究演练

**只使用合成套件。** 在仓库根目录运行以下命令。测试使用临时目录，自动注入测试身份与密钥。无需个人数据、外部模型或已经运行的平台。

```sh
./mvnw -f control-plane/pom.xml -Dtest=StudyLifecycleTest,StudyQualificationTest,GrantServiceTest,GovernanceIntegrityTest,ExceptionServiceTest,St024Test test
.venv/bin/python -m pytest -q platform/tests/rag_eval_platform/test_managed_*.py
```

[StudyLifecycleTest](src/test/java/io/rageval/controlplane/StudyLifecycleTest.java) 有两个不同规模的场景。

- 小规模测试用 #5 的导入器生成一份合成论文，保管员预置 A/B 计划。Java 通过签名 HTTP 读取 Python 套件和计划摘要，完成审批及启动。两个独立 Worker 共享同一份索引快照，两份结果分别通过 CLI 核验。
- ST-024 用模拟目录提供两个领域、每域五份文档、三组配置、每份五题和两次重复。预览为 30 个任务、300 个正式题次，独立准备上限为 60。批准产生两个批次占位和六个配置占位。并发启动只创建一批任务。这个场景在分派前撤销，检查整批停止及不退额。查询执行中的中断演练见下文。

[St024Test](src/test/java/io/rageval/controlplane/St024Test.java) 还会通过 QASPER 和 TAT-QA 导入器生成两个合成套件，在真实 Java、PostgreSQL、Redis 和 Python 进程中跑完全批。预期 30 份结果、300 个核验题次、60 次预热、40 次建库和 20 次同轮挂载。第 29 个任务完成时仍禁止冻结。披露后从 F03-Q02 的表格片段复算 (150 − 120) / 120 = 25%。测试 Worker 根据收到的上下文计算增幅。该证据只支持复算，不证明 A 出现上下文丢失。

所有路径以 `/api/v1` 开头。写请求须带 `Idempotency-Key`。受信代理负责把同一自然人在不同角色下映射到同一个稳定主体 ID。

| 角色 | 操作 | 检查 |
| --- | --- | --- |
| 保管员 `custodian` | `POST /suites` 提交 `suite_key`、`revision`、`manifest_digest` 和 `plans`，每项含 `arm_code`、`experiment_id` | 仅引用已冻结清单和预置计划。Python 核验来源、成员分区及版本，Java 固定家族与额度池。开发套件不能进入封存批次 |
| 研究者 `researcher` | `GET /suites` 选套件，`POST /studies` 生成预览，`GET /studies/{id}/preview` 复查 | [示例请求](src/test/java/io/rageval/controlplane/GovernanceSupport.java) 的 `studyBody` 包含 A/B 对照、回答判分、阈值、排除规则、不确定性、多重校正与执行策略。当前每次变更新建研究 |
| 研究者 | `POST /registrations` 提交 `study_id` 和 `preview_digest` | 再次解析所有计划。登记冻结后不可增删套件、改配置或覆盖分析方案 |
| 审批者 `approver` | `GET /registrations` 查看待审项，`GET /registrations/{id}` 查看摘要，`POST /grants` 批准或 `POST /registrations/{id}/reject` 驳回 | 均需登记摘要和理由。批准另传 `registration_id` 与未来的 UTC `expires_at`。禁止自批。按额度池 ID 顺序加锁，任一池不足则整批回滚，仅保留拒绝审计 |
| 研究者 | `POST /studies/{id}/start` 提交 `registration_id`、`registration_digest`。用 `GET /studies/{id}` 读汇总进度 | 重验全部计划及授权，原子创建整批任务。研究者不能通过单任务接口获取封存明细。已完成待披露时仍为 `SEALED_PROGRESS_ONLY` |
| 审批者 | `GET /grants/{id}` 取得 ETag，再以 `If-Match` 和 `reason` 调用 `POST /grants/{id}/revoke` | 撤销或到期阻止后续执行与重放。已分配额度保留。审批、拒绝、接管和发布摘要写入只追加的 `audit_logs` |
| 研究者与审批者 | 新登记的所有者以 `POST /registrations/{id}/exceptions` 提交 `registration_digest`、`reference_registration_id`、`exception_reason`。独立审批者在 `POST /grants` 中另传 `exception_digest` | 只可引用本人同一组套件、已停止或已结束的原批次。一个原批次最多追加一次。新批次永久标为 `EXPLORATORY` |
| 保管员与审批者 | 全批核验后，保管员用 `POST /reports` 提交登记 ID 和摘要。审批者通过 `GET /registrations/{id}/reports` 选版 | 只返回版本引用。裁决变更后使用新幂等键冻结新版，旧版保留原裁决 |
| 审批者 | `POST /disclosures` 提交 `registration_id`、`subject_id`、`report_digest`、`expires_at` 和 `reason`。撤销时用 `GET /disclosures/{id}` 的 ETag 作 `If-Match`，携理由调用 `POST /disclosures/{id}/revoke` | 登记人、接收人均不能自批。审批身份本身不能读正文 |
| 接收人以研究者身份 | `GET /disclosures?study_id=…` 只列本人的有效授权。读取 `GET /studies/{id}/report`、`GET /runs/{run_id}/cases/{case_id}` 均需 `disclosure_id` 和 `report_digest`，案例另需 `repetition` | `DISCLOSED` 返回分域汇总和可核查题次索引，案例返回问题、回答、裁决及有限证据。Gold、全文和下载保持关闭 |
| 审批者 | `GET /audit-logs?registration_id=…`，可传 `action`、`from`、`to` 和 `after` | 按事件编号分页，时间区间左闭右开。每页至多 200 条，取返回的 `cursor` 作为下一页的 `after` |

首次托管启动会给专用目录写入持久标记。**不要把日常单机数据目录用作 `MANAGED_HOME`。** 普通服务、CLI、审核及导出路径拒绝挂载受控目录。托管重启与 `verify-run` 需原服务密钥。部署时仍须使用隔离账号、文件权限和独立 Worker 文件系统，限制出站访问。旧版未标记的托管目录或缺少新增身份摘要的在途任务需先离线核查，不能直接按新登记续跑。

#### 披露边界和正式资格

[V4 迁移](src/main/resources/db/migration/V4__study_disclosures.sql) 将报告摘要与接收人、登记和有效期绑定。Python 在受控目录 `managed/reports/<study_id>/` 冻结版本，包含当次执行、裁决与案例视图的摘要。每次读取均先由 Java 签发一次性请求，Python 回调兑换后复验整批 Artifact 和版本，Java 在返回前复查授权。缺少版本返回 422，越权或失效返回 403，受控内容失配返回 409。任一执行授权撤销或过期，整批已有披露也随即失效。独立撤销某一披露仅阻止该授权继续访问，不影响其余披露或已批准的执行。响应禁止缓存。事件订阅沿用披露边界，导出暂不开放。

合成演练、额外批次和获批例外只可用于探索。原文保护对照的正式预览要求 A/B 的 `ComparisonSpec`、分析契约、模型锁、实测版本和时延协议匹配，处理因素仅为上下文策略。登记采用 `answer_pass_rate`、A/B 配对、`v1` 评分、文档重采样、Holm 校正、无事后排除。报告按题、文档、领域分层汇总，缺判时不填通过率。确认性资格还要求真实执行记录满足注册方案、计量完整且证据覆盖达到阈值。资格本身不代表效果显著。盲评事件发生前不生成已完成的 `BlindProtocol`。

受控部署须由保管员在 `PlatformPaths.product/managed-pins/<system_digest 的十六进制部分>.json` 预置 [WorkerPin](../platform/src/rag_eval/managed/research.py)，绑定系统摘要、完整 Worker 身份、`model_transport=gateway` 及按生成、嵌入顺序排列的版本化路由。闭卷组只需生成路由。运行时再查 Worker 健康信息、实际配置、索引来源与逐题用量。

### 选择版本化研究协议

`POST /studies` 的可选顶层字段 `protocol_version` 从[共享协议表](../platform/src/rag_eval/managed/protocols.json)选取。预览返回完整定义。登记、审批、执行、计量和报告复验使用冻结定义。客户端不得提交自定义能力或放宽受控差异。已有登记缺少版本时沿用原文保护对照规则。

| 协议 | `arm_codes` 和 `analysis.paired_comparison` | 对照约束 |
| --- | --- | --- |
| `native-context/1`（默认） | `["A","B"]` 可追加 C、D，`A:B` | 主对照只改变 `adapter.context_policy`。正式运行须启用 `share_index`。C、D 单列参考 |
| `hybrid-version/1` | `["baseline","candidate"]`，`baseline:candidate` | `share_index=false`，两套独立安装的 Hybrid 源码版本必须不同。仅允许 `system.system_config_digest` 作为处理因素，安装路径以外的启动控制项与算法配置固定，各自建库 |

运行 `./mvnw -f control-plane/pom.xml -Dtest=HybridVersionTest,StudyMeteringTest test` 可用合成资料验收双版本登记、审批、发布中断恢复、对账和报告冻结。测试把一份临时 Hybrid 实现的 BM25 参数改为 1.5，另一份保留 1.2。每组两轮，核对四次正式回答、十六次实际调用和报告资格。此处的合成模型只检验流程。

### 预登记与报告版本

新建正式研究时，`analysis` 使用下列结构。以下是验证流程用的合成参数，不能作为 #13 真实研究的决策依据。保管员与评测负责人须在访问留出材料前选定参数和来源。实际登记为 `PUBLIC_HOLDOUT` 时必须覆盖两个领域。模拟提供方和合成 Worker 不能宣称使用正式留出数据。旧登记的全局 `thresholds` 仍可复验，仅作描述性分析。

```json
{
  "primary_metric": "answer_pass_rate",
  "paired_comparison": "A:B",
  "scoring_rubric": "v1",
  "uncertainty": "document_bootstrap",
  "correction": "holm",
  "exclusions": [],
  "inference": {
    "version": "document-bootstrap/1",
    "data_kind": "SYNTHETIC",
    "confidence_level": 0.95,
    "resamples": 2000,
    "seed": 17,
    "primary_test": "centered_bootstrap_greater",
    "correction_scope": "registered_domains",
    "missing_policy": "complete_pairs",
    "domains": {
      "qasper": {"minimum_documents": 20, "minimum_gain": 0.03, "evidence_coverage": 0.8},
      "tatqa": {"minimum_documents": 20, "minimum_gain": 0.03, "evidence_coverage": 0.8}
    }
  }
}
```

`managed-report/2` 将文档分母、配对统计、计算结果、诊断及已计量的查询成本纳入冻结摘要。每次读取复验整批原始产物。旧版报告和案例继续按原字段校验，不追加新信息。

- `classification` 说明执行资格，`inference.data_kind` 标记材料，`domains[].inference.status` 判别推断能力，`effect` 说明效果。即使使用了真实 Worker 且执行符合登记，单篇合成文档也只作描述。区间、检验族和拒绝条件见[文档等权分析](../docs/design/02-evaluation.md)。
- 仅比较同成员、同 Release、问题、轮次和种子。对每个阶段按顺序核对原生块标识和内容摘要。相同前缀不足以证明全序列一致。候选或排序不同、观测不足、索引挂载或严格对照缺证时，限制为完整配置差异。上游一致时，仍须有已核验来源和组装阶段证据损失量才可定位改善。每次检查复用已有产物，不发起检索。
- 获准的案例提供三个阶段的首个差异位置及前五项可验证的段落、单元格或字符范围。无定位时返回空数组。原始块 ID、内容摘要、完整原文、提示与 Gold 均不随之公开。图上的成本仅汇总已成功计量的查询输入与输出 Token，含查询嵌入，不含建库、预热和额外评审。计量有缺口时显示未知。

### 只读诊断

`JOBS_DIAGNOSTICS_ENABLED` 默认关闭。启用后仍须开启治理，由持有有效披露的研究者按版本访问 `/api/v1/studies/{study_id}/diagnostics`。每个案例分别复验，返回阶段、裁决、原件摘要和有限原文坐标，不向工具提供题干、回答正文、原文片段或 Gold。配置、限额、审计及合成验收见[只读诊断与可选 MCP](../diagnosis/README.md)。常规验收不依赖 MCP。

### 各阶段的模型调用

原生 A/B 使用[自带适配器](../adapters/lightrag/README.md#控制面托管的原生查询)、支持 Mix 的产品配置、已核验的目标源码摘要及两个 OpenAI 兼容模型。将提供方、模型名和不可变版本同时固定在计划、WorkerPin、执行策略和网关路由中。版本由部署方核验并固定，网关拒绝上游明确报告的版本冲突。建议预先准备离线分词器缓存，并限制子进程出站网络仅可连接 Worker 的回环服务。

Worker 按操作接收许可。长时间建库可跨多次心跳，正式研究许可的最晚过期时间取本次登记最早到期的授权。网关每次派发仍核验当前租约、代次、授权与阶段。切换准备阶段、下一道预热或开始正式题次会使之前的准备许可失效。查询许可绑定轮次、检查点和具体尝试。B 挂载时不签发建库许可。

[V5 迁移](src/main/resources/db/migration/V5__metered_model_routes.sql) 在逐次账本中增加 `route`、`repetition`、`warmup_index`，历史未知字段留空。正式报告逐轮核对来源组建库、两组每道预热及每个已核验题次的聊天与嵌入请求。Mix 查询至少需要两个独立聊天调用，分别用于关键词和回答。Hybrid 每轮建库、每次预热及每个正式题次均须有嵌入账单，正式题次还须有生成账单。闭卷组只允许正式题次的生成调用。网关在同一调用下的重试只算一次。缺少必要调用、用量不全、命中缓存或执行结果不明时，不保留确认性资格。

### 准入和操作

[V3 迁移](src/main/resources/db/migration/V3__sealed_studies.sql) 复用 [V2 迁移](src/main/resources/db/migration/V2__job_orchestration_and_checkpoints.sql) 的授权和任务记录。研究启动时将经过核验的计划元数据写入 `job_admissions.expected`，同步固定人员、研究、登记、套件、成员、配置及执行策略。Python 在创建 Run 前逐项复核。封存任务只允许整批启动。

- `execution_policy` 包含正整数 `concurrency`，以及与计划一致的 `formal_latency`、`warmup_queries`。可选 `allowed_models` 为 `provider/model@revision` 列表。确证未执行且网关重试耗尽时，`failure_policy` 默认 `fail`，也可登记为 `unavailable` 以保留核验过的失败案例。
- 同索引对照预先登记相同的 `index_snapshot`，含 `group_id` 和有序 `experiment_ids` 数组。先提交 A · Native Mix，再提交 B · Protected Text + KG。Java 绑定同登记、同授权、同成员的来源任务，B 等待 A 完成。Python 重新计算快照内容摘要，按轮次核对构建输入、来源回执和版本，再复制到隔离目录。
- `POST /api/v1/jobs` 只接受 `{"admission_id":"<uuid>"}`。写入带 `Idempotency-Key`。同主体同操作的同键异文返回 `409 IDEMPOTENCY_CONFLICT`。通过 `GET /api/v1/jobs` 或 `GET /api/v1/jobs/{id}` 查看授权范围内的任务。研究者只可操作自己的开发任务。
- `POST /api/v1/jobs/{id}/cancel` 和 `/resume` 带 `reason`，并将查询返回的 ETag 放入 `If-Match`。已进入发布阶段禁止取消。过期租约由调度器接管，在途结果未明时进入 `NEEDS_REVIEW`。
- 审批者向 `POST /api/v1/jobs/{id}/resolve` 提交相同的版本头和 `attempt_id`、`evidence_digest`、`reason`、`disposition`。选择 `RECEIPT` 时 Python 须验明原尝试的受控回执与依据摘要相同。仅在核查证实未发出时才能选择 `NOT_DISPATCHED`，留存旧尝试审计并允许签发新 ID。正常恢复时，在全部待查尝试处理完后显式调用 `/resume`。已取消研究只保全结果并停止。选择 `TERMINATE` 则终止该任务。

[V7 迁移](src/main/resources/db/migration/V7__controlled_reviews.sql) 持久化研究取消和执行授权撤销决定。以下写操作也需要幂等键。

- 研究发起人向 `POST /api/v1/studies/{id}/cancel` 提交 `{"reason":"…"}`。在同一事务锁定整批并停止分派。已核验结果保留，在途结果不明或已进入发布的任务隔离待查。`GET /api/v1/studies/{id}` 的 `cancellation` 为 `STOPPED_PENDING_REVIEW` 或 `STOPPED`。取消不会恢复额度，审批者核查后也不能续跑已取消的研究。
- 独立审批者通过 `GET /api/v1/jobs/{id}/review` 获得 ETag、待查的 `attempt_id`、发送证据状态和原回执核验结果。只有验明的回执返回 `evidence_digest`。服务端在 `/resolve` 决定及真正恢复时复验原件。缺失或无效回执不能作为 `RECEIPT`，已有发送记录或本地回执时也不能声明未发送。
- 发布复验异常时，核查结果单独返回 `publication`。原件恢复后，以当前 ETag 作 `If-Match`，向 `POST /api/v1/jobs/{id}/publication` 提交 `{"disposition":"RECONCILE","artifact_digest":"sha256:…","reason":"…"}`。Python 重验原 Run、Artifact 与全部逐题回执，Java 只补原记录和指标索引。失配时保留隔离。审批者可改用 `{"disposition":"TERMINATE","reason":"…"}` 终止，数据库将原运行标为 `quarantined`，保留磁盘原件。
- `GET /api/v1/grants/{id}` 的 `batch_active` 反映整批执行授权是否有效。非登记人的审批者可通过 `GET /api/v1/grants/{id}/revocation` 核实撤销操作者、时间、范围和原始理由。进度和审计摘要不含该自由文本。升级前未采集的理由不作补写。

### 恢复与验证

内部请求按用途、任务、计划摘要和租约代次签名。Python 在 `managed/<run_id>/` 保存受理映射及逐题回执，Java 仅保存引用和摘要。Python 先持久化再回调，重启后先对账。发布前 Java 比对完整题次集合，Python 验证并原子提交 Artifact 2.0。通知丢失时使用原授权复验既有记录。撤销或到期后隔离待查，无自动重发、补发布或披露。状态变化与 `run_events` 同事务提交。

每次接管或首次执行时，Python 先核对本地版本和计划，再用 `admit` 回调确认登记、原授权与当前租约，成功后才写入 RunRecord。拒绝或失联时不新建本地运行。共享索引的来源任务一旦失败或被取消，调度器将等待它的任务记为 `FAILED / INDEX_SOURCE_UNAVAILABLE`，不重建替代索引。

[故障演练](src/test/java/io/rageval/controlplane/ManagedJobsTest.java) 用真实 FastAPI 子进程、隔离 Worker、合成 DOCX、模拟模型服务和两个 Testcontainers 检验 30 个任务、300 个正式题次。两个场景均在第 205 次暂停，保留 204 个已核验项、1 个未知项和 95 个未发起项。

- **许可响应丢失**时，Worker 尚未收到题目。由审批者核实未发出并明确恢复后，使用原来的两份授权完成全部 300 个题次。
- **上游已收到请求体后超时**时，网关账本保留发送证据。系统拒绝未发出声明和直接续跑，保持待核查状态。

另有独立的 Worker 崩溃、回执丢失、索引篡改和发布后进程退出测试。保管员可在受控环境用 `rag-eval --home "$MANAGED_HOME" verify-run <run_id>` 复验结果。

## 进度与监控

开启 `JOBS_GOVERNANCE_ENABLED=true` 后，使用可信代理认证的研究者身份访问下列接口。代理应删除客户端自带的身份和代理密钥头，再按会话注入。关闭 SSE 路由的代理缓冲，禁止共享缓存，空闲超时应长于心跳间隔。

| 视图 | 获取快照 | 订阅变化 |
| --- | --- | --- |
| 自己的开发任务 | `GET /api/v1/runs/{run_id}/progress` | `GET /api/v1/runs/{run_id}/events` |
| 自己的封存研究 | `GET /api/v1/studies/{id}` | `GET /api/v1/studies/{id}/events` |
| 已披露的单项运行 | 同开发接口，须附 `disclosure_id` 和 `report_digest` | 同开发接口及版本参数，仅返回已核验终态 |

1. 提交任务响应含 32 位 `run_id`。保存快照的 `cursor`，首次订阅传 `?after=<cursor>`，重连时优先使用 `Last-Event-ID`。缺省游标直接收到当前快照。每条数据的 `cursor` 与 SSE 的 `id` 相同。游标与主体、研究、运行和授权绑定，伪造或跨范围复用返回 403。
2. [版本 1 示例](../contracts/managed-progress-v1.json)中的游标签名仅作示意。`progress` 使用绝对计数覆盖，开发集 `transition` 区分准备、恢复、限流、回执和发布，只有开发集核验回执携带题号、轮次。封存流定期读取整批汇总，游标独立于逐题事件计数。执行授权撤销或到期会关闭流，重新订阅返回 403。披露范围变化后须重新读取授权快照。
3. `terminal` 后重新鉴权获取最终快照，已经收到终态的游标返回 204。完成时可能仍是 `SEALED_PROGRESS_ONLY`。收到 `reset` 后丢弃旧游标、重取快照再订阅。心跳为 `:heartbeat` 注释。断流后复查授权，拒绝时清空受限内容。
4. [V8 迁移](src/main/resources/db/migration/V8__progress_and_traces.sql)保存运行级绝对计数、开发回执坐标和提交时的 `X-Trace-Id`。调度重启、Python 回调、Worker 模型调用、Java 网关和上游共用追踪标识。审计表保存受限操作关联，普通日志仅记录故障与追踪标识。
5. 开发进度通过 Redis 频道 `rag-eval:progress:v1` 发送已提交的任务 UUID 作为唤醒提示。快照、重放和授权以 PostgreSQL 为准。默认每 2 秒回查、15 秒心跳，单节点最多 128 个订阅，连接 30 分钟后重连。默认重放窗口为 512 个序号，可设置 `JOBS_PROGRESS_POLL_MS`、`JOBS_PROGRESS_HEARTBEAT_MS`、`JOBS_PROGRESS_LIMIT` 和 `JOBS_PROGRESS_WINDOW`。

单独配置至少 32 字节的 `JOBS_METRICS_SECRET`，采集器以 `Authorization: Bearer <secret>` 请求 `GET /actuator/prometheus`。凭据缺失或错误返回 403。保持默认 Actuator 暴露列表，禁用 Prometheus 导出时自定义端点也关闭。仅导出 `rag_` 系列。逻辑调用用 `rate(rag_gateway_calls_total[5m])`，进程内延迟用 `rag_gateway_latency_seconds` 的 0.50、0.95 和 0.99 分位，不能跨副本平均分位数。另有并发、重试尝试、限流、熔断、计量 Token、缺失用量和流连接指标。无模型、账号、题号、任务、追踪或凭据标签。重启后累计指标从零开始，正式对账仍查 PostgreSQL。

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
- [托管模型传输](../platform/src/rag_eval/managed/gateway.py) 支持 OpenAI 格式聊天、嵌入和重排。原生 LightRAG 通过 [Worker 回环服务](../adapters/lightrag/src/rag_eval_lightrag_adapter/gateway_bridge.py) 接入聊天与嵌入。独立运行的 Ollama、外部直连服务和未经接入的目标进程不在计量范围内。部署方须另行限制 Worker 的出站网络。缺少可验证的版本或无法证明完整计量时，不应据此宣称正式对照成立或承诺硬性费用上限。

边界依据见[架构](../docs/design/03-architecture.md)、[数据模型](../docs/design/04-data.md)、[接口与故障处理](../docs/design/05-interfaces.md)及[验收矩阵](../docs/design/07-acceptance.md)。


## WebUI 托管入口

[审查台部署说明](../webui/README.md)与[关键 API 契约](../contracts/webui-critical-api.json)中的 `managed_operations` 共同约束浏览器边界。启用 `jobs.governance-enabled` 后，`GET /api/v1/session` 仅读取可信代理确认的主体和单一角色。`GET /api/v1/studies` 向研究者返回本人研究及有效分享的编号和归属标志。被分享的非所有者只能按版本读取获批内容，不能订阅所有者进度。`GET /api/v1/registration-history` 仅供审批者发现待审和已决登记。列表授权不替代单项授权。

运行 `./mvnw -Dtest=WorkspaceTest,St024Test,ProgressStreamTest,GrantServiceTest test` 可检查 Spring 路由、身份伪造、跨用户披露、撤权和进度恢复。
