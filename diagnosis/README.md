# 获准报告的只读诊断

[控制面](../control-plane/README.md#披露边界和正式资格)在收到独立披露批准后，可以按已冻结的裁决和阶段观测检查失败题次。默认关闭。普通评测、研究执行、报告和 WebUI 均可独立运行。诊断不会启动 Worker、重跑检索、调用模型、改分或解封材料。

## 本地验收

在仓库根目录按[控制面准备步骤](../control-plane/README.md#本地验证)安装 JDK 21、Docker 和平台测试环境。先用合成数据验证 HTTP 入口。

```sh
./mvnw -f control-plane/pom.xml test -Dtest=St024Test,DiagnosisViewsTest,WorkspaceTest
```

需要验证 MCP 时单独安装[官方 Python SDK](https://github.com/modelcontextprotocol/python-sdk)及客户端依赖。以下命令使用 uv 0.13.5 和独立的 [diagnosis/uv.lock](uv.lock)，不会把 MCP 安装进评测环境。

```sh
uv --directory diagnosis sync --locked --python 3.11.15
(cd diagnosis && .venv/bin/python -m unittest -v test_bridge)
./mvnw -f control-plane/pom.xml test -Dtest=St024Test -Drageval.it.diagnosis=true
```

[ST-024](../control-plane/src/test/java/io/rageval/controlplane/St024Test.java) 运行两个合成领域的 10 份文档、3 组、每份 5 题、每题 2 轮。共 30 个运行、300 个题次。[验收代码](../control-plane/src/test/java/io/rageval/controlplane/DiagnosisChecks.java)把输出与已发布的 Artifact 2.0 摘要及复验后的案例逐项比对。增长率样例 `F03-Q02` 在候选、排序、最终上下文三个阶段均可定位到第 2 行第 2、3 列。缺失位置的案例保留缺口标记。测试还检查文档中的恶意指令、跨接收人读取、篡改、写操作和撤销。启用 MCP 验收时，隔离的测试代理用同一接收人令牌检查撤销前后的结果。这个过程不会访问真实留出材料。

## 接入受控环境

1. 在隔离的控制面启用 `JOBS_GOVERNANCE_ENABLED=true` 和 `JOBS_DIAGNOSTICS_ENABLED=true`。配置[受信身份代理](../control-plane/README.md#启动与配置)，仅开放下表的 GET 路径。代理验证接收人凭据，清除外部身份头，再向内网控制面设置 `X-Principal-Id`、`X-Role` 和 `X-Proxy-Secret`。禁用缓存和包含路径、查询、认证头或正文的访问日志。
2. 保管员在整批核验后冻结报告。审批者独立批准接收人、报告摘要和有效期。执行授权或研究所有权本身均不足以读取结果。接收人以 `researcher` 身份从 `GET /api/v1/disclosures?study_id=…` 获取自己的有效披露版本。阶段诊断支持 `managed-report/2`、`managed-report/3` 和 `managed-report/4`。第 1 版披露保留原字段。
3. 通过同一代理访问 `/api/v1/studies/{study_id}/diagnostics`。每次只附加 `?disclosure_id={UUID}&report_digest={sha256摘要}`，各一次，不传请求体。摘要应按 URL 查询参数编码。页码和轮次从 1 开始，运行号为 32 位小写十六进制，题号仅允许 1 至 128 位英文字母、数字、下划线和连字符。

| 工具 | GET 相对路径 | 返回内容 |
| --- | --- | --- |
| `runs` | `/runs/{page}` | 每页至多 8 个运行，含领域、文档成员、组名、Artifact 摘要和分母。用 `next_page` 继续 |
| `compare` | `/compare/{left}/{right}` | 同文档的预登记主对照，顺序为 A、B 或 baseline、candidate。差值为右减左，缺判保留 `null`。C、D 只作参考 |
| `inspect` | `/runs/{run_id}/cases/{case_id}/{repetition}` | 一道题的指定轮次，含冻结裁决、阶段状态、有限坐标和缺口 |
| `failures` | `/runs/{run_id}/failures/{page}` | 按题号、轮次顺序每页核验至多 3 个题次，再按观测分组。保留正确及未决项供核对，`examined` 仅指当前页 |

每次交付都要通过[原有披露流程](../control-plane/src/main/java/io/rageval/controlplane/jobs/ReportDelivery.java)。每个案例单独兑换一次性读取许可，Python 逐次复验整批原件和冻结视图，Java 在返回前再次检查授权。任一题次失败，整页拒绝交付。过期或撤销后继续读取会收到 403，原件失配返回 409，额外参数和不支持的对照返回 422。审批者可以通过 `GET /api/v1/audit-logs` 按登记和 `diagnosis.<工具>.request` 或 `diagnosis.<工具>.read` 核查请求与交付，结合相同追踪号下的 `case.read`、`report.read` 和兑换记录核对。审计保留摘要和决定，避免记录案例正文。

## 如何读诊断

每条观察的 `citation` 包含 `artifact_digest`、`run_id`、`case_id`、`repetition`、`stage=answer` 及 `retrieval`。三个检索阶段保留观测状态与完整性。在已披露的前 5 项范围内，每阶段最多列 2 个有坐标的原排名，每个排名最多列 2 个数字位置。`item_count` 为该阶段实际观测项数。没有可披露坐标时记录 `no_disclosed_coordinates`。坐标只定位来源，不能直接证明证据充分。

- `CORRECT` 表示已判正确。`PENDING` 和 `UNAVAILABLE` 分别表示待复核和缺判，都不能计入判错。
- `INCORRECT_EMPTY_CONTEXT` 需要完整观测且最终上下文为空。`INCORRECT_WITH_CONTEXT` 表示最终上下文中观测到了条目。仅凭此信息无法断定生成失败。
- `INCORRECT_CONTEXT_UNAVAILABLE` 表示上下文不可观测，或观测不完整且没有可见条目。具体缺口见 `gaps`。跨文档推断和上游归因仍以[冻结的分域分析](../docs/research/HOLDOUT.md#报告怎样产生)为准。

## 可选 MCP 客户端配置

将本目录 `.venv/bin/python` 和 [bridge.py](bridge.py) 的绝对路径分别设为 MCP 宿主的命令及第一个参数，传输使用 stdio。由宿主在启动单个接收人进程时注入以下环境变量。不要把密钥写进代码、聊天、命令行或共享配置。

| 环境变量 | 来源 |
| --- | --- |
| `RAG_EVAL_DIAG_ORIGIN` | 仅含协议、主机和可选端口的 HTTPS 代理源地址。只有字面回环地址 `127.0.0.1`、`[::1]` 允许 HTTP |
| `RAG_EVAL_DIAG_TOKEN` | 受信代理签发给该接收人的短期 Bearer 凭据，只填令牌值。代理密钥仅留在代理和控制面 |
| `RAG_EVAL_DIAG_STUDY_ID`、`RAG_EVAL_DIAG_DISCLOSURE_ID` | 此次研究和有效披露的小写 UUID |
| `RAG_EVAL_DIAG_REPORT_DIGEST` | 与批准版本完全相同的 `sha256:` 加 64 位小写十六进制摘要 |

调用 `runs` 时传 `{"page":1}`，用返回的 `run_id` 调用 `failures`，从某条 `citation` 取出运行号、题号和轮次调用 `inspect`。工具不能选择主机、身份、路径或报告版本，也不能访问任意文件、提交任务或更改评测。每次向代理重发经过鉴权的 GET，不跟随重定向。MCP 再次核对报告和坐标，只转发[允许的结构字段](projection.py)，去掉自由文本。所有标识与结果均按不可信数据处理。

诊断服务的模型调用数和模型 Token 用量均为 0。HTTP 响应最多 16 KiB。每个 stdio 进程至多接受 12 次工具调用，计入无效参数。一次只发出一个工具请求，单次超时 45 秒，累计交付的诊断 JSON 最多 48 KiB。进程预算不能替代代理层的接收人限流。宿主应独立限制模型上下文、保留人工确认并禁用结果缓存。只在获准处理该报告的环境中使用。撤销会阻止后续读取，无法收回先前合法交付的内容。
