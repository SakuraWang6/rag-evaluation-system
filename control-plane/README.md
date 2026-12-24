# 托管控制面与模型网关

**下文只使用合成材料演练。** [#13 研究仍封存](../docs/research/HOLDOUT.md)。TAT-QA 的原报告映射尚未由保管员核验，也没有独立执行授权。不要用公开开发集替代留出材料。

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
| `gateway.models` | 每个提供方和模型只有一个冻结版本，逐项配置 `provider`、`model`、`revision`、`routes`、`rps`、`tpm`、`minimum-tokens` 和 `concurrency`。嵌入路由另须[固定维度](#固定嵌入维度) |
| `gateway.*`、`resilience4j.circuitbreaker.configs.default` | [超时、重试、缓存及熔断设置](src/main/resources/application.yml) |

默认没有上游路由。使用 [isrc 模板](src/main/resources/application-isrc.yml) 时，注入 `ISRC_LLM_API_KEY`、`ISRC_LLM_MODEL` 和已核验的 `ISRC_LLM_REVISION`。`ISRC_LLM_BASE_URL` 默认取 `https://llmapi.isrc.ac.cn/v1`。该模板只开放聊天。其他提供方和路由须使用独立配置明确声明。准备好数据库、Redis 和上述环境变量后，在本目录启动服务。

```sh
SPRING_PROFILES_ACTIVE=isrc ./mvnw spring-boot:run
```

默认 Actuator 仅公开健康检查 `/actuator/health`。独立鉴权的进度流和指标见[进度与监控](#进度与监控)。独立网关的进程内许可表启动时为空，[集成测试](src/test/java/io/rageval/controlplane/GatewayTestSupport.java) 在进程内注册合成许可。托管任务的审批和授权保存在 PostgreSQL，调度方签发短期执行令牌。

## 托管任务

调度默认关闭。保管员在独立的受控目录中用 `managed-deploy` 固定安装及路由，再用 `create-suite-plans` 生成套件计划。该目录须支持文件锁、硬链接和原子重命名，禁止单机实例挂载。由部署系统为两端注入同一份至少 32 字节的随机密钥，Java 读取 `JOBS_HMAC_SECRET`，Python 读取 `RAG_EVAL_SERVICE_SECRET`。它也保护待对账的磁盘回执，保留期内须能验证原密钥。网关使用另一份独立密钥。

### 升级和归档

**升级到 [V9](src/main/resources/db/migration/V9__suite_plan_batches.sql) 和 [V10](src/main/resources/db/migration/V10__batch_admission.sql) 时须停机切换。** 先关闭旧入口的新提交，在原版本完成现有任务，或取消后逐项核查收尾。再停掉全部旧控制面副本、Python 服务和 Worker，执行升级。禁止新旧实例混跑。

- 迁移在事务内以 `NOWAIT` 独占锁检查队列。并发写入造成锁冲突或仍有未收尾任务时拒绝升级并回滚。唯一例外是已无租约、所在登记授权已撤销或过期而无法恢复的封存 `NEEDS_REVIEW` 记录。它们保留原状态供核查，数据库禁止恢复执行。
- PostgreSQL 将旧计划归档为只读的 `suite_plans_archive_v8`。新发布写入 `suite_plan_batches` 和 `suite_plans`。新登记须在 `registration_suites` 中以 `(suite_id, batch_id)` 外键绑定已发布批次。旧登记缺少可信批次证据，保留空值，仍可驳回、撤权和审计，禁止推定批次、补发授权或重新入队。套件、成员、额度池、既有占位和审计历史保留。
- V10 从登记快照和保管员发布的计划共同生成获批矩阵。启动时一次写入整批准入记录和作业。数据库按集合复核授权、执行策略、成员和共享索引来源。缺项、重复或坐标不符会回滚整批。每个作业保留独立的初始事件。
- Python 只接受当前来源投影 `public-docx-projection/6`、显式布尔值 `synthetic` 及 `benchmark-suite/2`。套件登记库校验 SQLite `user_version=5`，并核对独立的 `product/curation-checkpoint.sqlite3`。校验记录缺失或两库代次不一致时会阻断使用。即使两库代次一致，已有托管批次的套件摘要或已发布的开发副本与登记不符，也会停止准入。请[成套备份和恢复](../platform/docs/BENCHMARK_AUTHORING.md#restore-a-custody-home)，整套回滚还需核对独立审计记录。旧材料保留原件供核查。从经复核的完整输入重新生成，补齐历史开发接触记录后再划分。用 `import-public --managed --record-development-contact` 记录既往接触，不能靠清空登记库或丢弃别名解除隔离。
- 发现晚到的同源证据后，保管员可在原受控目录使用 `suite-conflicts --managed` 核对未决项，按[冲突裁决流程](../platform/docs/BENCHMARK_AUTHORING.md#resolve-late-family-conflicts)记录核实结论。未裁决和已确认同源都不能继续使用。多个封存家族要各自核查接触记录。解除一条错误别名关联后，独立接触过的原文、同文改名和其余有效别名仍受约束。`verify-suite KEY REV --managed --history-only` 只查历史摘要。
- 系统身份覆盖完整配置，包括 `retrieval_supported` 和 `offline_bindings`。更换连接配置时用新的 `connection_id` 重新部署。评分器源码、部署摘要、种子或重复次数改变后重新生成整批计划，新实验 ID 与原记录分开。新封存研究须重新登记和独立审批，不能沿用旧授权。

### 启动托管服务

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

保管员核验不可变版本与原生向量长度。Java 的嵌入条目只允许 `/v1/embeddings` 这一条路由。`gateway.models` 的该条目和 `managed-deploy` 的 `models.embedding` **都必须填写相同的整数 `dimensions`，范围为 1 至 65536**。任一处缺失均拒绝。生成模型禁止填写此字段，Closed-Book 只获生成许可。[演示网关](../demo/application-demo.yaml)和[部署文件](../demo/deployment.json)显式使用 1536。换成 1024 维模型时，两端都要改为 1024。

- 维度进入连接配置、Worker 探测摘要、计划和缓存范围。LightRAG 还将维度写入索引身份，向原生进程传入 `EMBEDDING_DIM`，并用 `EMBEDDING_SEND_DIM=false` 关闭请求端缩维。
- 每个检索计划必须按生成、嵌入顺序声明两个不同的模型。准入和每次网关授权复查都要核对当前节点路由与冻结计划。即使服务重启或任务由另一节点接管，同一版本的宽度漂移也返回 `409 EMBEDDING_DIMENSION_DRIFT`，不访问上游、不记成功。见[任务跨节点验收](src/test/java/io/rageval/controlplane/jobs/GatewayDimensionsTest.java)。
- 请求体可以省略 `dimensions`。显式指定其他宽度或在聊天请求中填写该字段，网关在派发前返回 422。网关在记成功和写缓存前检查返回的模型、批大小、索引顺序、向量长度和有限数值。派发后发现异常按 `INDETERMINATE` 处理，保留账本，禁止自动重试。
- 同一台主机的开发环境可以为嵌入单独配置 `http://127.0.0.1:11434/v1` 和独立占位凭据。模型标签只表示请求名称，需另取经核验的完整清单摘要作为 `revision`。在隔离部署中固定模型文件，避免运行期间标签漂移。演示容器的回环地址指向容器自身。

### 从空目录准入

先用临时 PostgreSQL、Redis、隔离的 Python 进程及模拟模型复现完整路径。仓库根目录的 `.venv` 需安装平台、测试依赖和 Hybrid 适配器，后续命令示例另需 `jq`。测试仅用 SQL 清理测试库和核对结果。

```sh
./mvnw -f control-plane/pom.xml -Dtest=ControlledWorkflowTest test
```

[ControlledWorkflowTest](src/test/java/io/rageval/controlplane/ControlledWorkflowTest.java) 从两篇合成论文生成开发和封存套件，分别验证开发调度与封存预览。模拟上游的路由只在集成测试中生效。实际部署须先核验模型不可变版本，确保 Java 的路由、模型能力与以下配置一致。Python 不接收真实提供方地址和凭据。部署配置和解释器由受控服务账号维护，请勿接收研究者上传的可执行文件。

```sh
# 在仓库根目录运行，MANAGED_HOME 指向空目录，服务密钥由部署系统注入
umask 077
work=$(mktemp -d)
managed_eval() { .venv/bin/rag-eval --home "$MANAGED_HOME" "$@"; }
managed_eval init --managed
managed_eval quick-demo --managed --build-only > "$work/demo.json"
cat > "$work/development.json" <<EOF
{
  "protocol_version": "development/1",
  "workers": {"dev": {"connection_id": "demo-hybrid", "python_executable": "$PWD/.venv/bin/python"}},
  "verified_at": "2026-09-01T00:00:00Z",
  "models": {
    "llm": {"provider": "mock", "model": "test-chat", "revision": "r1"},
    "embedding": {"provider": "mock", "model": "test-embed", "revision": "r1", "dimensions": 1536}
  }
}
EOF
deployment=$(managed_eval managed-deploy "$work/development.json" | jq -er .deployment_digest)
jq -c '.[]' "$work/demo.json" | while read -r suite; do
  managed_eval create-suite-plans "$(echo "$suite" | jq -r .suite_key)" \
    "$(echo "$suite" | jq -r .revision)" --digest "$(echo "$suite" | jq -r .manifest_digest)" \
    --owner owner --seed 17 --deployment "$deployment" | jq -ec '.plans[]'
done
```

开发套件必须指明研究者主体。将输出的每条 `{"experiment_id":"…","plan_digest":"sha256:…"}` 交给对应的研究者。本人经可信入口依次向 `POST /api/v1/development-admissions` 提交这条引用，再向 `POST /api/v1/jobs` 提交上一步返回的 `{"admission_id":"…"}`。两个请求各带独立的 `Idempotency-Key`。同键重放返回原资源。提交前会再次验证版本和主体。开发路径不申请封存授权，也不占额度。

开发准入请求可增加 `"cache_policy":"OPT_IN_ENABLED"`。默认 `DISABLED`。仅当同一研究者在完全相同的冻结开发计划下显式启用时，新的独立准入才可复用确定性模型响应。网关根据计划摘要和所有者生成缓存范围，研究者无法指定范围。每次读取仍须通过实时许可校验，命中单独记账。正式时延协议拒绝启用，封存许可始终禁用。复现场景见[后端压测](../benchmarks/README.md)。

**生成合成封存计划。** 在同一终端继续，用[测试输入生成器](../platform/tests/rag_eval_platform/planning_inputs.py)写出两篇虚构论文、标为 `synthetic: true` 的元数据和一套双版本 Hybrid 配置。预览文件包含题干、Gold、坐标及排除项，仅供保管员私下核验。以下命令假定使用新建临时目录和上面的 `managed_eval` 函数。

```sh
PYTHONPATH="$PWD/platform" .venv/bin/python -m tests.rag_eval_platform.planning_inputs "$work"
managed_eval import-public "$work/source.json" --managed --metadata "$work/metadata.json" \
  --review-output "$work/review.json" > "$work/preview.json"
```

核验合成预览后用同一份输入及预览摘要划分。只为封存套件冻结计划，命令不带 `--owner`。`papers` 是套件键，领域仍取自源数据 `qasper`。

```sh
review=$(jq -er .import_digest "$work/preview.json")
managed_eval import-public "$work/source.json" --managed --metadata "$work/metadata.json" \
  --review-digest "$review" --suite-key papers --holdout-families 1 > "$work/imported.json"
digest=$(jq -er '.suites[] | select(.split == "sealed_test") | .manifest_digest' "$work/imported.json")
managed_eval verify-suite papers-internal-holdout 1 --managed --digest "$digest"
deployment=$(managed_eval managed-deploy "$work/hybrid-version.json" | jq -er .deployment_digest)
managed_eval create-suite-plans papers-internal-holdout 1 --digest "$digest" \
  --deployment "$deployment" --seed 17 --repetitions 2 > "$work/registration-input.json"
```

每套部署必须指定 `protocol_version` 和对应的 `workers`。每组均须有独立的 `connection_id` 和绝对解释器路径。

- `native-context/1` 必选 A、B，二者使用同一 LightRAG 安装，在各自的 Worker 条目填写相同的 `expected_target_source_digest`。可选 C 为 Hybrid，D 为 Closed-Book。D 只分配生成模型。四组可执行示例见 [NativeLightRagGatewayIT](src/test/java/io/rageval/controlplane/NativeLightRagGatewayIT.java)。
- `hybrid-version/1` 的 `baseline`、`candidate` 分别指向两个实际版本不同的 Hybrid 安装。保留相同模型、配置与计量规则。

`managed-deploy` 在无文档的工作目录探测 Worker，写入 [WorkerPin](../platform/src/rag_eval/managed/research.py)，固定系统、Worker 身份、`model_transport=gateway` 及按生成、嵌入顺序排列的版本化路由。`create-suite-plans` 用部署摘要冻结全部成员。相同输入得到同一批计划。保留受控安装及工作目录供后续复验。

### 发布和选择计划批次

1. 保管员先核对分区、成员、Release、系统和 Worker 版本。将上例 `registration-input.json` 原样作为 `POST /api/v1/suites` 的请求体。只提交 `suite_key`、`revision`、`manifest_digest` 及 `plans`，每项含 `arm_code` 和 `experiment_id`。Python 从受控来源提供 `source_dataset`、`synthetic_source` 和每项的 `suite_binding`。Java 核对套件版本、清单摘要、组别、`batch_digest` 和 `plan_count`，所有成员须有同一组完整配置。漏项、混批或绑定不符时整批回滚，分别检查 `INCOMPLETE_PLAN_BATCH`、`MIXED_PLAN_BATCH`、`SUITE_BINDING_DRIFT`。
2. 保存返回的 `suite_id` 和 `batch_id`。同一幂等键同内容重放可找回原批次。换键重复发布同一批次返回 `409 SUITE_CONFLICT`。如需在同一套件测试另一执行种子，用 `--seed 18` 重新生成计划并以新键发布。套件、成员及额度池不变，另获一个 `batch_id`。
3. 研究者从 `GET /api/v1/suites` 或 `GET /api/v1/suites/{id}` 的 `batch_ids` 选批。`POST /api/v1/studies` 的 `plan_batches` 按套件 UUID 映射到批次 UUID。仅当每个套件都恰有一个批次时可省略。有多个批次却省略时返回 `409 PLAN_BATCH_REQUIRED`。显式选择须覆盖全部套件，映射数量不符返回 422，批次不属于指定套件返回 `409 PLAN_BATCH_MISMATCH`。选定后再发布其他批次不会改变原研究。到预览为止不发起模型推理，也不占额度。

### 封存研究演练

**只使用合成套件。** 在仓库根目录运行以下命令。测试使用临时目录，自动注入测试身份与密钥。无需个人数据、外部模型或已经运行的平台。

```sh
./mvnw -f control-plane/pom.xml -Dtest=SuiteBatchTest,HoldoutQualificationTest,StudyComparisonTest,StudyLifecycleTest,StudyQualificationTest,GrantServiceTest,GovernanceIntegrityTest,ExceptionServiceTest,St024Test test
.venv/bin/python -m pytest -q platform/tests/rag_eval_platform/test_managed_*.py
```

[StudyLifecycleTest](src/test/java/io/rageval/controlplane/StudyLifecycleTest.java) 有两个不同规模的场景。

- 小规模测试用 #5 的导入器生成一份合成论文，保管员预置 A/B 计划。Java 通过签名 HTTP 读取 Python 套件和计划摘要，完成审批及启动。两个独立 Worker 共享同一份索引快照，两份结果分别通过 CLI 核验。
- ST-024 用模拟目录提供两个领域、每域五份文档、三组配置、每份五题和两次重复。预览为 30 个任务、300 个正式题次，独立准备上限为 60。批准产生两个批次占位和六个配置占位。并发启动只创建一批任务。这个场景在分派前撤销，检查整批停止及不退额。查询执行中的中断演练见下文。

[St024Test](src/test/java/io/rageval/controlplane/St024Test.java) 还会通过 QASPER 和 TAT-QA 导入器生成两个合成套件，在真实 Java、PostgreSQL、Redis 和 Python 进程中跑完全批。预期 30 份结果、300 个核验题次、60 次预热、40 次建库和 20 次同轮挂载。第 29 个任务完成时仍禁止冻结。披露后从 F03-Q02 的表格片段复算 (150 − 120) / 120 = 25%。测试 Worker 根据收到的上下文计算增幅。该证据只支持复算，不证明 A 出现上下文丢失。

所有路径以 `/api/v1` 开头。写请求须带 `Idempotency-Key`。受信代理负责把同一自然人在不同角色下映射到同一个稳定主体 ID。

| 角色 | 操作 | 检查 |
| --- | --- | --- |
| 保管员 `custodian` | `POST /suites` [发布整批引用](#发布和选择计划批次) | Java 固定家族与额度池。开发套件不能进入封存研究 |
| 研究者 `researcher` | `GET /suites` 选批，`POST /studies` 生成预览，`GET /studies/{id}/preview` 复查 | [请求示例](#预登记与报告版本)含研究协议、分域判定和执行策略。每次变更新建研究 |
| 研究者 | `POST /registrations` 提交 `study_id` 和 `preview_digest` | 再次解析所有计划。登记冻结后不可增删套件、改配置或覆盖分析方案 |
| 审批者 `approver` | `GET /registrations` 查看待审项，`GET /registrations/{id}` 查看摘要，`POST /grants` 批准或 `POST /registrations/{id}/reject` 驳回 | 均需登记摘要和理由。批准另传 `registration_id` 与未来的 UTC `expires_at`。禁止自批。按额度池 ID 顺序加锁，任一池不足则整批回滚，仅保留拒绝审计 |
| 研究者 | `POST /studies/{id}/start` 提交 `registration_id`、`registration_digest`。用 `GET /studies/{id}` 读汇总进度 | 重验全部计划及授权，原子创建整批任务。研究者不能通过单任务接口获取封存明细。已完成待披露时仍为 `SEALED_PROGRESS_ONLY` |
| 审批者 | `GET /grants/{id}` 取得 ETag，再以 `If-Match` 和 `reason` 调用 `POST /grants/{id}/revoke` | 撤销或到期阻止后续执行与重放。已分配额度保留。审批、拒绝、接管和发布摘要写入只追加的 `audit_logs` |
| 研究者与审批者 | 新登记的所有者以 `POST /registrations/{id}/exceptions` 提交 `registration_digest`、`reference_registration_id`、`exception_reason`。独立审批者在 `POST /grants` 中另传 `exception_digest` | 只可引用本人同一组套件、已停止或已结束的原批次。一个原批次最多追加一次。提交例外后即永久标为 `EXPLORATORY`，理由含私有路径或凭据等内容返回 `422 PRIVATE_EXCEPTION_REASON` |
| 保管员与审批者 | 全批核验后，保管员用 `POST /reports` 提交登记 ID 和摘要。审批者通过 `GET /registrations/{id}/reports` 选版 | 只返回版本引用。裁决变更后使用新幂等键冻结新版，旧版保留原裁决 |
| 审批者 | `POST /disclosures` 提交 `registration_id`、`subject_id`、`report_digest`、`expires_at` 和 `reason`。撤销时用 `GET /disclosures/{id}` 的 ETag 作 `If-Match`，携理由调用 `POST /disclosures/{id}/revoke` | 登记人、接收人均不能自批。审批身份本身不能读正文 |
| 接收人以研究者身份 | `GET /disclosures?study_id=…` 只列本人的有效授权。读取 `GET /studies/{id}/report`、`GET /runs/{run_id}/cases/{case_id}` 均需 `disclosure_id` 和 `report_digest`，案例另需 `repetition` | `DISCLOSED` 返回分域汇总和可核查题次索引，案例返回问题、回答、裁决及有限证据。Gold、全文和下载保持关闭 |
| 审批者 | `GET /audit-logs?registration_id=…`，可传 `action`、`from`、`to` 和 `after` | 按事件编号分页，时间区间左闭右开。每页至多 200 条，取返回的 `cursor` 作为下一页的 `after` |

首次托管启动会给专用目录写入持久标记。**不要把日常单机数据目录用作 `MANAGED_HOME`。** 普通服务、CLI、审核及导出路径拒绝挂载受控目录。托管重启与 `verify-run` 需原服务密钥。部署时仍须使用隔离账号、文件权限和独立 Worker 文件系统，限制出站访问。

套件创建、登记、审批和启动在数据库事务外等待远端复验。启动前先核验整批授权，入队时在写事务内重新核对登记摘要、取消状态和全部授权。同键重放同样受当前授权约束。已撤销或过期返回 HTTP 403 `GRANT_REVOKED`，有效授权下引擎不可用才返回 HTTP 503 `ENGINE_UNAVAILABLE`。撤权即时生效，后台分轮清理未结束作业并保留逐作业审计。见[连接池和批量清理实测](../docs/research/CONTROL_PLANE.md#慢复验时的套件创建登记和启动)。

#### 审批前核对实际配置

研究者预览和审批者登记详情都返回 `comparison.version=execution-comparison/1`。先核对预览或登记摘要，再按以下顺序审查。

- `comparison.suites` 逐套件列出套件 ID、批次 ID、版本、领域、来源、合成标记、总家族数 `family_count`、可用于主指标的家族数 `primary_family_count`、仅拒答家族数 `refusal_only_family_count` 及该域的 `minimum_documents`。`run_count`、`queries` 和 `prepare_upper_bound` 描述工作量。`budgets[].batches_remaining` 是实时额度，可能在预览与批准之间变化。
- `comparison.arms` 给出角色、系统与适配器版本、部署及配置摘要、Worker 身份、模型与维度、评分器、检索截断、上下文策略和预算、温度、执行种子、轮次、预热、时延与计量规则。`retrieval_candidate_k`、`final_context_k`、`max_context_tokens` 来自冻结查询计划，分别是候选数、最终上下文条数和上下文 token 预算上限。它们只在采用相应阶段时生效。`@1/3/5` 表示评分指标观察的位置。`comparison.bootstrap_seed` 只控制统计重采样。核对 `pair`、`treatment`、`controls` 和 `share_index`。同组跨套件配置不一致时拒绝预览，不能以第一份配置代表全批。
- `design_classification` 保留冻结设计，`classification` 反映例外或额外批次等因素对当前资格的影响。返回字段采用白名单，敏感模型标签等显示为空，不公开路径、成员、题干、原文或 Gold。旧登记若返回 `comparison.conflict`，审批者可驳回，不能据此批准执行。

#### 披露边界和正式资格

工作台读取 `GET /api/v1/disclosures?study_id=…` 时使用单值条件头 `If-Disclosure-Recipient` 绑定发起读取时的会话主体。按 UTF-8 逐字节编码，只有字母、数字、`-._~` 原样保留，其余写成大写十六进制百分号编码。控制面只按可信代理提供的身份查询。条件不符、重复或格式不规范返回 `412 PRECONDITION_FAILED`。直接调用方可省略条件，仍只能读自己的授权。

**代理配置。** 原样传递工作台的条件头，禁止丢弃、解码、替换成当前身份或记入日志。重复头须拒绝或整组交给服务端检查。先验证代理和控制面，再上线工作台。测试时用两个合成主体交叉提交条件，确认均返回 412，再确认各自的有效请求只列出本人授权。

[V4 迁移](src/main/resources/db/migration/V4__study_disclosures.sql) 将报告摘要与接收人、登记和有效期绑定。Python 在受控目录 `managed/reports/<study_id>/` 冻结版本，包含当次执行、裁决与案例视图的摘要。每次读取均先由 Java 签发一次性请求，Python 回调兑换后复验整批 Artifact 和版本，Java 在返回前复查授权。缺少版本返回 422，越权或失效返回 403，受控内容失配返回 409。任一执行授权撤销或过期，整批已有披露也随即失效。独立撤销某一披露仅阻止该授权继续访问，不影响其余披露或已批准的执行。响应禁止缓存。事件订阅沿用披露边界，导出暂不开放。

运行时再次核验 Worker 健康、实际配置、索引来源与逐题用量。真实适配器在合成材料上也可能通过执行合规检查。执行资格 `CONFIRMATORY` 不能证明真实泛化或显著改善，合成材料仅作描述。模拟 Worker、追加批次和例外登记按探索性执行处理。盲评事件发生前不生成已完成的 `BlindProtocol`。

### 选择版本化研究协议

`POST /studies` 必填顶层 `protocol_version`，取值来自[共享协议表](../platform/src/rag_eval/managed/protocols.json)。服务端将完整定义写入 `analysis.protocol`，拒绝客户端提交该字段。登记、审批、执行、计量和报告复验使用冻结定义。缺少版本或协议不符时禁止下发。

| 协议 | `arm_codes` 和 `analysis.paired_comparison` | 对照约束 |
| --- | --- | --- |
| `native-context/1` | `["A","B"]` 可追加 C、D，`A:B` | 主对照只改变 `adapter.context_policy`。正式运行须启用 `share_index`。C、D 单列参考 |
| `hybrid-version/1` | `["baseline","candidate"]`，`baseline:candidate` | `share_index=false`，两套独立安装的 Hybrid 源码版本必须不同。仅允许 `system.system_config_digest` 作为处理因素，安装路径以外的启动控制项与算法配置固定，各自建库 |

运行 `./mvnw -f control-plane/pom.xml -Dtest=HybridVersionTest,StudyMeteringTest test` 可用合成资料验收双版本登记、审批、发布中断恢复、对账和报告冻结。测试让两个独立构建分别用集合交集和成员判断筛选查询词，固定分词器 `unicode-word-han-punctuation/1`、BM25 的 `k1=1.2` 与 `b=0.75`。平台另测候选把 `k1` 改为 1.5、两臂同时改 `b` 或分词器时均失去严格对照资格。每组两轮，核对四次正式回答、十六次实际调用和报告资格。此处的合成模型只检验流程。

### 预登记与报告版本

以下是 `POST /api/v1/studies` 的**双域合成示例**。请用已发布的 A/B/C 批次替换所有示意 UUID。参数仅供测试流程，不能用作 #13 的预登记依据。

```json
{
  "protocol_version": "native-context/1",
  "suite_ids": ["11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"],
  "plan_batches": {
    "11111111-1111-4111-8111-111111111111": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
    "22222222-2222-4222-8222-222222222222": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
  },
  "arm_codes": ["A", "B", "C"],
  "execution_policy": {
    "share_index": true,
    "concurrency": 1,
    "failure_policy": "fail",
    "allowed_models": ["mock/test-chat@r1", "mock/test-embed@r1"]
  },
  "analysis": {
    "primary_metric": "answer_pass_rate",
    "paired_comparison": "A:B",
    "scoring_rubric": "v1",
    "uncertainty": "document_bootstrap",
    "correction": "holm",
    "exclusions": [],
    "inference": {
      "version": "document-bootstrap/2",
      "data_kind": "SYNTHETIC",
      "confidence_level": 0.95,
      "resamples": 2000,
      "seed": 29,
      "primary_test": "hoeffding_guarded_bootstrap_greater",
      "correction_scope": "registered_domains",
      "missing_policy": "complete_pairs",
      "domains": {
        "qasper": {"minimum_documents": 20, "minimum_gain": 0.03, "minimum_evidence_observation_rate": 0.8},
        "tatqa": {"minimum_documents": 20, "minimum_gain": 0.03, "minimum_evidence_observation_rate": 0.8}
      }
    }
  }
}
```

若使用[从空目录准入](#从空目录准入)生成的单域双版本计划，只填该套件及其批次，`protocol_version` 改为 `hybrid-version/1`，`arm_codes` 改为 `["baseline","candidate"]`，`paired_comparison` 改为 `baseline:candidate`，`share_index` 设为 `false`，`domains` 只保留 `qasper`。仍须标为 `SYNTHETIC`。只有一份合成文档时也能演练审批和披露。

#### 预览与审批的材料核验

- 每个领域都要登记独立规则，键集合须与入选套件的领域完全一致。`minimum_documents` 取 2 至 1000000，`minimum_gain` 和 `minimum_evidence_observation_rate` 均取 0 至 1。置信水平为 0.90 至 0.99，重采样 1000 至 100000 次，种子为 0 至 2147483647 的整数。禁止事后排除、旧版全局 `thresholds` 或旧检验协议。
- [#35](https://github.com/SakuraWang6/rag-evaluation-system/issues/35) 的 `PUBLIC_HOLDOUT` 必须由受控来源证明材料真实，且使用真实 Worker、经核验的模型和两个独立来源。`qasper`、`papers`、`science` 归属 QASPER，`tatqa`、`finance` 归属 TAT-QA。未知或来源不符的领域返回 `409 UNVERIFIED_DOMAIN`，同一来源拆成两个领域返回 `409 DEPENDENT_DOMAINS`。修改标签无法升级合成材料。
- 同域多个套件按独立原文档家族合计。重复家族或额度池禁止入选。每份成员计划用 `primary_scope` 固定可答题数和逐题适用性摘要。各臂的题目、适用性和重复次数须完全一致。预览只展示总家族数 `family_count`、至少含一道可答题的家族数 `primary_family_count` 和仅拒答家族数 `refusal_only_family_count`。预览、登记和批准前按域核对主指标适用家族数，低于门槛返回 `409 INSUFFICIENT_DOCUMENTS_<大写领域名>`，不占用额度。达到门槛仍须在报告中复核实际完整配对数。

#### 审批重试与整批取消

等待远端审批材料核验时释放数据库连接，提交时重新核对登记与授权。整批取消锁定作业后批量写入事件，保留每个作业的审计和已占用额度。[合成验收与复跑步骤](../docs/research/CONTROL_PLANE.md) 列出同键重试期间的进度读取、四档取消耗时、聚合查询次数和混合状态验证范围。

#### 报告容量与复核

单批最多 16 个领域、12,000 篇文档、4 个实验组，所有组和重复合计最多 120,000 个执行题次。实验及题目标识限定 1 至 128 位 ASCII 字母、数字、下划线或连字符。规范化的登记 JSON 最多 128 MiB。预览、登记、授权与启动前核对同一矩阵。超限返回 `422 REPORT_CAPACITY_EXCEEDED`，标识不合格返回 `422 INVALID_REPORT_IDENTIFIER`。按真实完整矩阵另定预登记规模，避免事后截断分母。

Java 按原顺序向 `POST /internal/v1/plans/resolve-batch` 发送每批至多 2,048 个计划 ID。每批都必须同时提交本批 `experiment_ids` 和整项研究全部套件的 `manifest_digests`。`resolve-batch` 签名绑定请求正文，正文上限 2 MiB，响应上限 32 MiB。某个套件出现晚到冲突时，即使后续批次仅包含其他领域也须拒绝，审批不扣额度。引擎在同一请求内复用已核验的材料索引并在交付前复查变化。返回次序错误、缺项或重复时，Java 拒绝整批。

Java 向受控引擎提交的冻结正文上限为 48 MiB。读取完整报告和复验套件时的内部响应上限为 32 MiB，覆盖每篇 2 KiB 加每域 64 KiB 的投影预算。Java 随后用已核验检查点追加逐题索引。超出内部响应上限返回 `502 ENGINE_RESPONSE_TOO_LARGE`。单任务交接仍限制为 4 MiB、20 秒。计划批量复验、冻结和报告读取的单次内部调用允许 2 小时，[工作台](../webui/README.md#等待批量核验)对批准、冻结、报告和案例读取最多等待 125 分钟。报告超时返回 `504 REPORT_TIMEOUT`。部署方应为这些路由配置足够的代理时限。延长计算时限不延长授权，读取仍须兑换一次性凭证并在交付前复查有效期和撤销状态。

冻结时先核验整批并生成输入快照。等待 Python 期间不持有 PostgreSQL 连接和事务锁。发布时再次核验授权、分类、作业及计量摘要，期间撤权或输入变化会阻止发布。相同幂等键在同一实例内排队，跨实例可能重复计算，但数据库只提交一份结果。停止浏览器等待不会取消已经提交的操作，重试前先查审批决定或已冻结版本。

`./mvnw -f control-plane/pom.xml -Dtest=ReportTransportTest,St024Test test` 可从仓库根目录复核。其中前者以合成裁决代替真实作业和身份探测，通过签名 HTTP 请求执行冻结、授权回调、摘要校验、拒绝重放及撤销后读取。每域 5,110 篇、2,000 次重采样的两域结果超过 4 MiB，每域 1,789 篇另测 50,000 次重采样。后者用隔离数据库和模拟 Worker 验证实际审批、作业、披露与审计。两种测试都不访问正式封存材料。

需要同时核对文档数与重采样次数的上限时，运行 `./mvnw -f control-plane/pom.xml -Drageval.it.maxReport=true -Dtest=ReportTransportTest test`。额外场景在两个领域各放入 6,000 篇单题文档，设置 100,000 次重采样。检查所有配对都能读回、重试结果不变、重复凭证和已撤销授权均被拒绝。常规回归校验两端协议边界与报告所用的实际次数。[合成容量测量](../docs/research/HOLDOUT.md) 单列 50,000 次的历史耗时和 100,000 次的双上限耗时。

大批量验收可单独运行 `./mvnw -f control-plane/pom.xml -Dtest=PlanBatchTransportTest,StudyBatchIntegrityTest,StudyCapacityIT,StudyMeteringCapacityIT test`。前两项检查签名分批和错误矩阵拒绝。[StudyCapacityIT](src/test/java/io/rageval/controlplane/StudyCapacityIT.java) 经 Java HTTP 完成两域登记、审批、手动启动、冻结、授权、索引与末题读取、撤销和审计。分别检查每域 5,110 篇各一题、每域 6,000 篇各五题的 A/B 对照。另测审批过程中首批出现冲突时，后批被拒绝且不扣额度。

该测试关闭执行分派，使用合成计划并在临时 PostgreSQL 内填充完成记录和检查点。[Python 测试服务](../platform/tests/rag_eval_platform/report_delivery.py)提供模拟题次和裁决，仅在回环地址运行。授权兑换、摘要复验、HTTP 响应和审计走实际服务。模拟结果限于 `EXPLORATORY`，模型账本保持为空。

[账本容量测试](src/test/java/io/rageval/controlplane/jobs/StudyMeteringCapacityIT.java)单独构造两组数据库记录。一组有 20,440 个单题作业，另一组把 120,000 条查询集中在同一作业、同一轮次。每组先漏记一笔，核对报告指出的唯一缺口与尝试 ID，再补齐该笔并复验。后者用于检查对账查询的极端分布，不代表允许登记单作业的正式研究。

#### 判读报告

`managed-report/4` 将文档分母、配对统计、计算结果、支持度、诊断和已计量查询成本纳入冻结摘要。每次读取复验整批原始产物。历史报告保留原冻结内容。详见[文档等权分析](../docs/design/02-evaluation.md)和[合成校准记录](../docs/research/inference-calibration.json)。

- 每域的 `documents` 包含 `primary_documents` 和 `refusal_only_documents`。每篇文档的 `planned` 只计可答题的预定题次。整篇仅含拒答题时仍保留文档及拒答统计，增益为空，不计缺配对。若全域没有适用文档则显示 `NO_APPLICABLE_DOCUMENTS`。可答题任一侧缺判仍计入 `missing`。
- `answer_support` 按所有题次列明可复核数、明确裁决数和支持率。单题披露仅返回有效来源、裁决、修订号和不可复核原因，不返回审核笔记。没有上下文轨迹的题次不能贡献支持度裁决。控制面校验单题上下文状态、分母及原因计数。详见[支持度资格与审计](../docs/design/02-evaluation.md#回答支持度的裁决依据)。
- 各臂 `evidence_observation_rate` 是可判定上下文证据的题次占全部可答题次的比例。两主臂各自须达到预登记的 `minimum_evidence_observation_rate`。这是可观测性条件，命中率不参与资格判断。
- `evidence_complete_rate` 以可观测题次为分母。完整命中、部分命中和全缺次数分别记作 `evidence_complete`、`evidence_partial`、`evidence_missing`。不可观测次数单列，`evidence_unavailable_reasons` 只披露执行失败 `execution_failed`、上下文轨迹不可用 `no_trace` 和定位不确定 `unlocalized` 的计数。分母为零时比率为 `null`。历史第 2 版的 `evidence_coverage` 只表示可观测率，不反推命中。旧版按原始摘要只读。
- `classification` 表示执行资格，`inference.data_kind` 标记材料，`domains[].inference.status` 表示分域推断资格。仅对完整的主对照配对计算文档等权差。合成材料、探索执行、主对照缺判、独立文档不足或证据可观测率不足均限制推断。某一域的主对照缺判或可观测率不足只限制该域，C/D 参考组缺判不单独否定 A/B。差值仅有浮点舍入波动等退化情形标为 `DEGENERATE_RESAMPLING`，只作描述。
- `document-bootstrap/2` 在固定样本量、独立文档和文档通过率差位于 [−1, 1] 的前提下整篇重采样。输出 `inference.interval=bonferroni_basic_hoeffding`，同时区间包住基本 Bootstrap 区间和 Hoeffding 界，并截在 [−1, 1] 内。单侧原始 p 值取中心化 Bootstrap 与 Hoeffding 上界的较大值，再按登记的全部领域做 Holm 校正。不可估计域以 1 保留校正位置，对外不报告该域 p 值。
- 只有校正 p 值不大于 `1 − confidence_level` 且区间下界严格高于 `minimum_gain` 的领域才标记 `PRACTICAL_GAIN`。两个领域都满足条件才能得到 `BOTH_DOMAINS_IMPROVED`。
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

- `execution_policy` 必填且只含四项。`concurrency` 为正整数，正式时延必须为 1。`share_index` 遵守协议。`allowed_models` 列出各组所需 `provider/model@revision` 的无重复并集。`failure_policy` 取 `fail` 或 `unavailable`，后者在确证未执行且网关重试耗尽时保留核验过的失败案例。`formal_latency` 和 `warmup_queries` 由服务端读取冻结计划。
- 同索引对照由服务端在各成员的执行策略内写入 `index_snapshot`，包括 `group_id` 和有序 `experiment_ids`。Java 绑定同登记、同授权、同成员的来源任务，B 等待 A 完成。Python 重新计算快照内容摘要，按轮次核对构建输入、来源回执和版本，再复制到隔离目录。
- `POST /api/v1/jobs` 只接受 `{"admission_id":"<uuid>"}`。写入带 `Idempotency-Key`。同主体同操作的同键异文返回 `409 IDEMPOTENCY_CONFLICT`。通过 `GET /api/v1/jobs` 或 `GET /api/v1/jobs/{id}` 查看授权范围内的任务。研究者只可操作自己的开发任务。
- `POST /api/v1/jobs/{id}/cancel` 和 `/resume` 带 `reason`，并将查询返回的 ETag 放入 `If-Match`。已进入发布阶段禁止取消。过期租约由调度器接管，在途结果未明时进入 `NEEDS_REVIEW`。
- 审批者向 `POST /api/v1/jobs/{id}/resolve` 提交相同的版本头和 `attempt_id`、`evidence_digest`、`reason`、`disposition`。选择 `RECEIPT` 时 Python 须验明原尝试的受控回执与依据摘要相同。仅在核查证实未发出时才能选择 `NOT_DISPATCHED`，留存旧尝试审计并允许签发新 ID。正常恢复时，在全部待查尝试处理完后显式调用 `/resume`。已取消研究只保全结果并停止。选择 `TERMINATE` 则终止该任务。

[V11 迁移](src/main/resources/db/migration/V11__dispatch_retries.sql) 让 PostgreSQL 分别记录引擎交接和终态停止确认的连续失败次数与到期时间。调度器按到期时间领取，首次领取使用入队时间。两类请求连续失败后分别等待 1、2、4、8 秒，第五次失败暂停自动重试。

- [V12 迁移](src/main/resources/db/migration/V12__confirmed_handoff_epoch.sql) 用 `handoff_epoch` 记录最近一次确认交接的租约代次，历史记录初始为 0。控制面收到有效的派发响应、同代次查询结果或通过核验的心跳后，记录当前代次并清零失败次数。`admit` 预留的 Run 和上一代的确认都不能证明本代交接成功。
- 交接请求失联时先向引擎查询同一租约代次。若交接仍未确认，或确认前租约已到期，调度器先隔离已有待查题次或发布的任务，其余任务计入同一退避次数。迟到的响应不会重复计数。耗尽重试后任务显示 `INTERRUPTED / HANDOFF_RETRY_EXHAUSTED`，核查后通过 `/resume` 重置交接次数或通过 `/cancel` 结束。
- 已确认交接后租约到期，或引擎通过心跳报告 `INTERRUPTED` 时，调度器按数据库当前时间重新排队，不消耗交接重试次数。任务可立即接管，排在已到期的独立任务之后、新到任务之前。同一登记中若中断任务仍有在途或结果未明的题次，或已经开始发布，先安排接管对账，再领取该登记的新任务。其他登记按各自的到期时间参与调度，正式时延任务仍独占执行。
- 每个控制面副本最多同时处理 32 个终态停止确认。轮询和任务收尾共享这 32 个槽位，与 `JOBS_MAX_ACTIVE` 的执行槽独立。调度器按空闲数领取，无空位时把到期记录留给其他副本。单次 HTTP 请求限时 20 秒，数据库保留领取权 30 秒。超时可接管，迟到的确认不生效。
- 仅当 Job 为 `CANCELLED` 或 `FAILED`，且原 Run 仍未停止并已耗尽重试时，`GET /api/v1/jobs/{id}` 返回 `stop_review_version`。核查后向 `POST /api/v1/jobs/{id}/retry-stop` 提交 `{"reason":"…","stop_review_version":10}`，版本值取自该次查询。使用该 Job 的 ETag 作为 `If-Match`，另带 `Idempotency-Key`。缺少或不匹配的 ETag 分别返回 428 和 412。新请求引用过时的 Run 复核版本返回 409。
- 封存研究只允许非所有者的审批者重试停止，即使原执行授权已撤销或到期。开发任务沿用原任务权限。同键同文重放仍核验当前身份、角色和 Job 版本，不会再次重置次数。决定和停止确认均保留审计。Job 保持终态，重试不会续租、重发查询、补发布或授予披露权。

从仓库根目录运行 `./mvnw -f control-plane/pom.xml -Dtest=DispatchFairnessTest,ShortLeaseDispatchTest,StudyLifecycleTest,JobMigrationTest test` 可复核调度、停止确认和迁移。

- [短租约回归](src/test/java/io/rageval/controlplane/ShortLeaseDispatchTest.java) 只开放一个执行槽，租约为 1 秒。回环引擎对 A 的 PUT 延迟 2 秒后返回 503，GET 也返回 503。另一副本每 50 毫秒轮询。本机一次合成测试从首次调度起计，A 在第 11 毫秒收到首次派发，B 在第 1071 毫秒收到首次派发。日志中的 `Short lease` 一行给出当次测量值。
- [调度回归](src/test/java/io/rageval/controlplane/DispatchFairnessTest.java) 用回环服务挂起前 32 个停止请求。本机一次合成测试中，第一副本在轮询和任务收尾期间的在途峰值为 32，普通任务从触发调度到送达用时 4 毫秒。放行一个停止请求并返回 503 后，以 25 毫秒间隔并发轮询，第 33 项在 34 毫秒后送达。第二副本单独领取第 34 项。日志中的 `Terminal stops peak` 一行给出当次测量值，实际等待时间还受引擎响应和轮询周期影响。
- [封存回归](src/test/java/io/rageval/controlplane/StudyLifecycleTest.java) 使用隔离的合成 A/B 研究和真实 Python 引擎。引擎离线期间仅推进重试时钟，五次请求失败后分别模拟撤销和到期。重启引擎后核对 `STOP_ACK`、原 Run 的终态和查询次数。

[V7 迁移](src/main/resources/db/migration/V7__controlled_reviews.sql) 持久化研究取消和执行授权撤销决定。以下写操作也需要幂等键。

- 研究发起人向 `POST /api/v1/studies/{id}/cancel` 提交 `{"reason":"…"}`。在同一事务锁定整批并停止分派。已核验结果保留，在途结果不明或已进入发布的任务隔离待查。`GET /api/v1/studies/{id}` 的 `cancellation` 在待查期间为 `STOPPED_PENDING_REVIEW`，核查结束后为 `STOPPED`。所有者只见汇总。取消不恢复额度，核查结束也不能续跑。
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

研究所有者可从汇总快照分别读取作业进度 `status` 和执行审批 `approval_status`。后者区分 `UNREGISTERED`、`PENDING`、`APPROVED`、`REJECTED`、`REVOKED`、`EXPIRED` 和 `UNAVAILABLE`。仅当 `can_start=true` 时返回 `start_before`，取所有授权最早的到期时间。撤权、过期或授权不全时只能查看受限快照，不能继续订阅。

批准记录和可启动性分别核验。有效批准、尚未启动的研究若与现行冻结协议、推断计划或逐组配置冲突，保留 `approval_status=APPROVED`，返回 `can_start=false` 和 `start_conflict`，不返回截止时间。进度快照、事件和预览给出一致原因，预览的 `comparison.conflict` 也保留该原因。遇到 `INVALID_INFERENCE_PLAN` 等冲突，请重新核对设计并独立登记，保留原记录。审批不会自动创建作业。研究者显式启动时，控制面仍需重新核验完整登记、当前授权和执行环境。

| 视图 | 获取快照 | 订阅变化 |
| --- | --- | --- |
| 自己的开发任务 | `GET /api/v1/runs/{run_id}/progress` | `GET /api/v1/runs/{run_id}/events` |
| 自己的封存研究 | `GET /api/v1/studies/{id}` | `GET /api/v1/studies/{id}/events` |
| 已披露的单项运行 | 同开发接口，须附 `disclosure_id` 和 `report_digest` | 同开发接口及版本参数，仅返回已核验终态 |

1. 提交任务响应含 32 位 `run_id`。保存快照的 `cursor`，首次订阅传 `?after=<cursor>`，重连时优先使用 `Last-Event-ID`。缺省游标直接收到当前快照。每条数据的 `cursor` 与 SSE 的 `id` 相同。游标与主体、研究、运行和授权绑定，伪造或跨范围复用返回 403。
2. [版本 1 示例](../contracts/managed-progress-v1.json)中的游标签名仅作示意。`progress` 使用绝对计数覆盖，开发集 `transition` 区分准备、恢复、限流、回执和发布，只有开发集核验回执携带题号、轮次。封存流定期读取整批汇总，游标独立于逐题事件计数。执行授权撤销或到期会关闭流，重新订阅返回 403。披露范围变化后须重新读取授权快照。
3. `terminal` 后重新鉴权获取快照，已收到终态的游标返回 204。完成时可能仍是 `SEALED_PROGRESS_ONLY`。若研究快照为 `STOPPED_PENDING_REVIEW`，事件流结束后仍需刷新汇总直至 `STOPPED`，WebUI 每 4 秒查询一次。收到 `reset` 后丢弃旧游标、重取快照再订阅。心跳为 `:heartbeat` 注释。断流后复查授权，拒绝时清空受限内容。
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
| `/v1/embeddings` | 含 `model` 和 `input`，可选的 `dimensions` 须与冻结值相同 |
| `/v1/rerank` | 重排请求，含 `model`、`query`、`documents` |
| `/v1/unmetered-external` | 空请求体，必须带 `Idempotency-Key`。记录一次 `UNMETERED_EXTERNAL`，提供方、模型、耗时、用量和缓存状态均为 SQL NULL |

每次逻辑操作使用独立的 `Idempotency-Key`。同一授权范围、操作和键在重新鉴权后只返回原调用引用，内容不符返回 `409 IDEMPOTENCY_CONFLICT`。未提供键的模型请求各自计为新调用。**关闭 Worker 和 SDK 自动重试**，交由网关判定是否可重试。

`X-Trace-Id` 接受 `tr_` 加 4 至 64 个十六进制字符或 32 位十六进制标识，缺失或无效时自动生成。响应携带 `X-Trace-Id`、`X-Call-Id` 和 `Cache-Control: no-store`。错误正文只包含安全字段。

```json
{"code":"INDETERMINATE","message":"Execution could not be confirmed. Do not replay this call.","retryable":false,"indeterminate":true,"call_id":"7274ace1-e27c-4842-9713-97f662f65d02","trace_id":"tr_61ae"}
```

## 限流、计量与恢复

- [Lua](src/main/resources/lua/acquire.lua) 按提供方和模型原子扣减 RPS 与 TPM 令牌桶。预估量取两者较大值，即每个候选的最小预留量乘以候选数，或规范 JSON 字节数除以四向上取整再加各候选的输出上限。实际用量只采集上游报告的非负整数。Redis 无法确认额度时停止发送。并发槽和 Resilience4j 熔断器在单个 JVM 内生效。
- 默认最多三次尝试，共用 45 秒调用期限，连接超时 2 秒，读写超时 30 秒。仅本地可恢复拒绝、发出 HTTP 请求前的连接失败、带唯一 `X-Upstream-Executed: false` 证据的 429、502、503 可重试。使用指数退避和随机抖动，遵守 `Retry-After` 秒数或 HTTP 日期。若无法在期限内等完，直接结束。次数用尽或熔断时按登记的失败政策处理，保留原题次与额度。
- 只对明确选择 `DEV`、`OPT_IN_ENABLED` 且协议允许的确定性请求使用 Redis 响应缓存。聊天还要求显式零温度和整数种子。封存与 `FORMAL_LATENCY` 禁止读取和写入。缓存键覆盖提供方、模型及版本、嵌入维度、用途、授权范围、路径和完整规范请求。缓存默认保留 5 分钟。命中计为一次 `CACHE_HIT`，不访问上游。
- [V1 迁移](src/main/resources/db/migration/V1__init_llm_usage_ledger.sql) 以 `(call_id, attempt_no)` 唯一标识尝试。每次发送前先独立提交保守的 `INDETERMINATE` 行，完成后只允许结算一次。`finished_at IS NULL` 表示尚未结算，可能仍在执行。按 `ingestion`、`warmup`、`query`、`review` 汇总时，重试已计入阶段总量。日志与用量表不保存提示、回答、密钥或 Gold。
- 发送后超时、连接中断和缺少拒绝证据的错误均禁止重放。查询结果不明时网关发布 [ReviewRequired](src/main/java/io/rageval/controlplane/recovery/QueryRecovery.java)。Worker 在查询中失联且没有持久化核验回执时，Python 报告未知结果。任一路径都将数据库检查点变为 `UNKNOWN`、任务变为 `NEEDS_REVIEW`。模型调用成功本身不能证明整题回执已落盘。
- [托管模型传输](../platform/src/rag_eval/managed/gateway.py) 支持 OpenAI 格式聊天、嵌入和重排。原生 LightRAG 通过 [Worker 回环服务](../adapters/lightrag/src/rag_eval_lightrag_adapter/gateway_bridge.py) 接入聊天与嵌入。独立运行的 Ollama、外部直连服务和未经接入的目标进程不在计量范围内。部署方须另行限制 Worker 的出站网络。缺少可验证的版本或无法证明完整计量时，不应据此宣称正式对照成立或承诺硬性费用上限。

边界依据见[架构](../docs/design/03-architecture.md)、[数据模型](../docs/design/04-data.md)、[接口与故障处理](../docs/design/05-interfaces.md)及[验收矩阵](../docs/design/07-acceptance.md)。


## WebUI 托管入口

[审查台部署说明](../webui/README.md)与[关键 API 契约](../contracts/webui-critical-api.json)中的 `managed_operations` 共同约束浏览器边界。启用 `jobs.governance-enabled` 后，`GET /api/v1/session` 仅读取可信代理确认的主体和单一角色。`GET /api/v1/studies` 向研究者返回本人研究及有效分享的编号和归属标志。被分享的非所有者只能按版本读取获批内容，不能订阅所有者进度。`GET /api/v1/registration-history` 仅供审批者发现待审和已决登记。列表授权不替代单项授权。

运行 `./mvnw -Dtest=WorkspaceTest,St024Test,ProgressStreamTest,GrantServiceTest test` 可检查 Spring 路由、身份伪造、跨用户披露、撤权和进度恢复。
