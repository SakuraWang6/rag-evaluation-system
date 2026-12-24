# 05 · 接口、时序与故障处理

[独立需求文档](../requirements/PRD.md) · [设计大纲](README.md) · [总体架构](03-architecture.md) · [表与事务](04-data.md) · [交互设计](06-interface-design.md)

**需求对应。** 5.2–5.3 定义套件与配置、研究登记、封存授权和结果披露（R02–R05、R09–R11）。5.4–5.7 定义调度恢复、进度和用量管理（R06–R08）。导入格式与判分口径见[实验协议](02-evaluation.md)。

## 5.1 单机入口与托管入口

### 单机工作台

单机 WebUI 使用 Python [FastAPI 路由](../../platform/src/rag_eval/api.py)。下表省略 `/api/v1` 前缀。

| 接口 | 当前职责 |
| --- | --- |
| `GET /product/profiles`、`GET /product/systems` | 分别列出适配器能力和已保存的连接 |
| `GET /product/evaluation-drafts/{draft_id}/preview`、`POST /product/evaluation-drafts/{draft_id}/finalize` | 预览和提交一份评测草稿，按请求决定是否入队 |
| `POST /experiments/{experiment_id}/runs` | 通过准入后返回 Job 并通知本地调度器 |
| `GET /jobs`、`GET /runs` | 按 `limit`（1 至 100，默认 100）和可选 `cursor` 翻页，返回 `items` 和 `next_cursor`。游标只在同一类目录使用 |
| `GET /jobs/active`、`GET /jobs/{job_id}`、`POST /jobs/{job_id}/cancel` | 轮询活跃任务，按编号补读状态或请求取消。取消响应中的状态以发布核验结果为准 |
| `GET /runs/{run_id}/summary`、`GET /runs/{run_id}/cases/{case_id}`、`GET /runs/{run_id}/artifacts/verify` | 读取已发布的结果或校验信息 |

**先预览，再提交。** 保存草稿后核对 `draft_digest`。预览返回实验、`preview_digest`、`remote_confirmation_required` 和已提交状态。预览摘要同时绑定草稿内容、已测试连接版本、运行计划和远程确认要求。提交时携带原值，例如以下本地任务。将占位值替换为刚刚核对的预览摘要。

```json
{"preview_digest":"<preview_digest>","queue":true,"confirm_remote":false}
```

首次入队时，如涉及远程模型，须核对本次配置并显式设置 `confirm_remote=true`。另一页改稿、连接重测或解析计划变化会让旧预览返回 409。重读后重新确认。若存储暂不可用返回 503，先重读同一草稿。重试使用原摘要和相同 `queue`，已受理时返回 `replayed=true` 及原 Job 当前状态，已取消也不重跑。重跑须创建新草稿。见[双页和恢复验收](../../platform/tests/rag_eval_platform/test_draft_preview.py)。

**本地发布与取消。** [RunExecutor](../../platform/src/rag_eval/execution.py) 每轮启动 Worker，准备完成后逐题处理。取消先于原子发布生效时，暂存内容不能变成已完成结果。发布后，[JobStore](../../platform/src/rag_eval/jobs.py) 核验同一运行、计划和原件，再让 Run 与 Job 收敛到完成。重启时同样复核，原件冲突或损坏会被隔离。恢复不触发模型补跑。见[发布窗口测试](../../platform/tests/rag_eval_platform/test_job_publication.py)。

**目录与结果。** 首屏读取任务和运行各自的第一页，另查活动任务。任务从活动列表消失时按 ID 查终态，按需补读新绑定、刚结束或已加载但与任务状态矛盾的运行。列表使用本地可重建索引。案例、报告和比较在单次请求内共用已验原件，每次新请求重新验证。制题的版本、选题请求和归档约束见[编制规范](../../platform/docs/BENCHMARK_AUTHORING.md#6-publish-and-use-a-release)。

以下为托管协议。已实现的接口和本地验收步骤见[控制面说明](../../control-plane/README.md)。

### 托管入口的共同规则

- **V0.1 两周必交（P0）。** 本地演练与托管入口从轻量认证会话或受信代理核验的身份头识别 `custodian`、`researcher`、`approver`。丢弃客户端自报的身份头。按主体拒绝自批执行或披露，兼任角色也不例外。服务身份独立于人员角色。
- 浏览器和 CLI 只访问 Java。Python 托管实例不启动本地队列，内部服务与封存存储仅接受受限服务身份。单机环境无封存挂载或读取凭据。旧的直接入队、数据集下载、复核、运行列表与导出路径不能绕过托管授权。
- 路径中的 `{id}` 指相应资源的 UUID。`ST-024` 是展示编号。已有 Python 的 `release_id`、`run_id` 和 `case_id` 等按原始字符串传递。JSON 使用 UTF-8，时间为带 UTC 时区的 ISO 8601，新登记与运行计划摘要使用 `sha256:` 加 64 位小写十六进制。已有 Release 摘要沿用无前缀的 64 位格式。列表返回 `items`、`next_cursor`，先验权再分页。
- 所有写操作带 `Idempotency-Key`。按主体、操作和键定位记录，摘要覆盖方法、规范路径和规范请求体。重新鉴权后，同键同内容返回首次受理的资源引用，不重做副作用。同键异内容返回 `409 IDEMPOTENCY_CONFLICT`。换键仍须通过登记唯一性、预算及任务自然键检查。
- 编辑草稿及对既有对象作状态变更时，用 `If-Match` 携带该对象的强 ETag。缺少版本返回 428，版本过期返回 412。已成功提交的同键重放先做幂等查询，避免重试被新版 ETag 拒绝。冻结后变更必须另建研究。
- 客户端只提交已授权资源引用。角色、操作者、实际版本、可用额度和最终分数取自服务端。权限变更、审批、读取、拒绝、撤销与恢复写入只追加的 `audit_logs`。敏感响应使用 `Cache-Control: no-store`。
- **V0.2 扩展。** 本章保留逐案例与字段的披露清单、匿名复核临时别名路由、四类非对称签名短期令牌和撤权后独立只读对账服务。两周验收不依赖这些接口。

## 5.2 从登记到披露的公开接口

下列路径同样省略 `/api/v1`。默认读取成功为 200，资源创建返回 201 和 `Location`，排队受理返回 202。研究者只能操作自己有权访问的研究。执行服务没有披露权。

**V0.1 研究级两档披露。** 按接收主体和研究判定。执行中、已完成待批或无有效披露授权时为 `SEALED_PROGRESS_ONLY`，研究者只见汇总进度。全批核验后另获批准才转为 `DISCLOSED`，可读指定版本的分域报告并核查获准案例。授权不默认开放 Gold、原文全文或下载。

| 调用与主体 | 输入 | 成功结果与关键检查 |
| --- | --- | --- |
| 保管员 `POST /suites` | 受控导入清单引用、领域、分区、源版本和转换摘要 | 审核文档家族与证据映射后生成不可变套件。跨分区重复或分组不明时拒绝正式冻结 |
| 研究者 `GET /suites`、`GET /suites/{id}` | 可按领域、分区过滤 | 返回可选版本、领域和获准公开的规模。封存成员清单只对有权的保管员可见 |
| 研究者 `POST /studies`、`PATCH /studies/{id}` | 名称、套件版本、各组配置与角色、重复、种子、预算和分析方案 | 返回草稿、版本与未满足的条件。开发与封存材料不可混作正式批次 |
| 研究者 `POST /studies/{id}/arms`、`POST /studies/{id}/arms/{arm_id}/test` | 对照代号、适配器与连接版本引用、策略及模型配置 | 分别保存各组配置并核验真实身份。只返回可披露的检查结果，不触碰封存文档。草稿改配置后，原检查失效 |
| 研究者 `GET /studies/{id}/preview` | 草稿版本 | 返回比较资格、规模估计、差异和阻塞原因。逐套件区分总家族、主指标适用家族和仅拒答家族，不发起原生查询、不创建 Run |
| 研究者 `POST /registrations` | `study_id`、已确认的预览摘要 | 解析全部计划，核对版本、模型、索引共享范围、判分与统计口径。与预览一致才写入不可变的 `experiment_registrations`，返回 `registration_id` 和 `registration_digest`。涉及封存时同时提出整批审批请求 |
| 审批者 `GET /registrations`、`GET /registrations/{id}`、`POST /registrations/{id}/reject` | 范围过滤、登记 ID、登记摘要和驳回理由 | 查询待审清单、脱敏登记、决定与各套件剩余额度。人工驳回写入唯一的 `REJECTED` 决定和审计，不分配许可 |
| 审批者 `POST /grants` | 登记 ID、摘要、审批理由、有效期 | 按 `pool_id` 顺序锁定登记涉及的 `holdout_pools` 行，同事务写入 `APPROVED`、批次占位 `sealed_test_grants` 与配置占位 `grant_arms`，每套件返回一个 `grant_id`。任一不足整批回滚，独立留存失败审计 |
| 审批者 `POST /grants/{id}/revoke` | 授权 ID、撤销原因、授权版本 | 200 返回撤销时间和停止范围。该授权所属正式登记失去整批执行资格，撤销不触发退额 |
| 独立审批者 `GET /grants/{id}/revocation` | 授权 ID | 仅授权核查可见撤销操作者、时间、范围和理由。普通进度与审计列表不返回理由原文 |
| 研究者 `POST /development-admissions`、`POST /jobs` | 本人开发计划 ID 及摘要，随后提交返回的准入 ID | 准入及入队均核对身份、版本与分区。无封存额度或授权 |
| 研究发起人 `POST /studies/{id}/cancel` | 原因和幂等键 | 停止全批新分派，在途和已进入发布的任务仅允许核查，保留已有结果和额度占用。返回汇总停止状态 |
| 研究者 `POST /studies/{id}/start` | 登记 ID 和摘要 | 校验版本及全部授权，单事务建立所有 Job 与初始事件，返回研究引用和计划任务数。开发批次可免封存授权 |
| 研究者 `GET /studies`、`GET /studies/{id}`、`GET /studies/{id}/events` | 研究 ID、可选事件游标 | 研究列表、汇总快照或增量进度。所有者快照分别给出 `approval_status` 和作业 `status`，仅当 `can_start` 为真时给出最早到期时间 `start_before`。批准后须手动启动。未披露的封存研究不返回任务、文档、题目或各配置运行明细 |
| 具备任务权限者 `GET /jobs`、`GET /jobs/{id}`、`POST /jobs/{id}/cancel`、`POST /jobs/{id}/resume` | 列表过滤或任务 ID，变更另带原因 | 开发任务可按授权管理。封存运行中的研究者只能通过研究级 `POST /studies/{id}/cancel` 请求整批停止。恢复由执行服务或获授权的审批者发起 |
| 独立审批者 `GET /jobs/{id}/review`、`POST /jobs/{id}/publication` | 查询待查尝试与发布状态，补录须携原摘要、ETag 与理由 | 逐题证明和发布证明独立。发布可选复验原件并补录或隔离终止，禁止启动新推理 |
| 审批者 `POST /jobs/{id}/resolve` | 不确定尝试 ID、核验依据摘要、处置和理由 | 只接受已核验结果、确证未发出或终止。普通重试无法覆盖不确定调用 |
| 审批者 `GET /grants/{id}`、`GET /disclosures/{id}` | 授权 ID | 返回范围、有效期、撤销状态和 ETag，不能凭审批身份直接查看授权内的内容 |
| 保管员 `POST /reports`、审批者 `GET /registrations/{id}/reports` | 登记 ID，冻结另传登记摘要和幂等键 | 保管员冻结获准且已完成的整批，审批者查看版本摘要。两者都不会因此获得报告读取权 |
| 审批者 `POST /disclosures`、`POST /disclosures/{id}/revoke` | 登记、接收主体、报告摘要、时限或撤销理由 | 签发研究级授权并返回 `disclosure_id`，或撤销该授权。内容变更需重新授权 |
| 获授权者 `GET /disclosures?study_id=…` | 当前主体可访问的研究 | 仅列本人当前有效的授权 ID、用途、适用的报告摘要和有效期 |
| 研究者 `GET /studies/{id}/report?disclosure_id=…&report_digest=…` | 研究、有效披露授权和指定报告摘要 | 校验主体、研究及版本，返回分域报告。新报告分别给出证据可观测率（分母为可答题次）和完整命中率（分母为可观测题次）。分母为零返回空值 |
| 研究者 `GET /runs/{run_id}/cases/{case_id}?repetition=1&disclosure_id=…&report_digest=…` | 同一研究授权及版本、案例与轮次 | 核对 Run、题次与该报告的对应关系，只返回获准的案例视图和证据 |
| 获审计权限者 `GET /audit-logs` | 登记、事件类型、时间段、游标 | 返回主体、操作、时间、结果、原因码和受限摘要。审计权限本身不授予内容访问 |

**V0.2 扩展接口。** 签发披露时另传用途、范围和清单摘要。汇总、指定案例、证据和导出可分开授权，逐次核对清单中的案例及字段。匿名复核只列获分配材料的临时别名，服务端通过别名路由到真实运行和题次，隐藏组别。

| 调用与主体 | 输入 | 成功结果与关键检查 |
| --- | --- | --- |
| 复核员 `GET /runs/{run_alias}/cases/{case_alias}?repetition=1&disclosure_id=…` | 临时别名和复核授权 | 仅交付清单内的匿名材料，无须最终报告摘要 |
| 复核员 `POST /runs/{run_alias}/cases/{case_alias}/review` | 复核授权 ID、轮次、案例摘要、判定和依据 | 依据匿名材料清单在 Python 追加复核记录，返回裁决版本，不改原始成绩。已发布报告继续引用原裁决快照 |
| 获导出许可者 `GET /disclosures/{id}/export` | 当前主体的有效导出授权 ID | 返回经清单校验的脱敏导出内容。每次下载重新鉴权和审计，不提供可复用的裸存储地址 |

### 审批与报告版本

1. **一次审批只有一个决定。** 批准和人工驳回都以冻结的登记摘要为前提，按同一登记串行裁决。二者创建独立的决定记录，不修改登记版本。相同幂等请求返回原决定，另一请求竞争已决定的登记时返回 `409 DECISION_CONFLICT`。已驳回登记不可启动。余额不足或请求无权只产生拒绝审计，不代替审批者作决定。
2. **先冻结裁决，再披露报告。** 全批收尾后按登记规则固定裁决快照，由 Python 生成不可变报告，再按版本签发披露授权。V0.2 可在冻结裁决前用已核验的 Artifact 和案例摘要制作匿名材料清单，单独授权复核。
3. **读取时精确选版。** 对托管报告校验当前主体、研究与登记、披露范围和有效期。请求中的 `report_digest` 必须匹配授权、实际报告及适用的披露清单。缺必填参数返回 422，超出授权范围返回 403 或 404，已授权对象校验失败返回 `409 ARTIFACT_INVALID`。不自动改取最新版。新裁决生成新报告后，原授权在有效期内仍只对应原版本。

### 撤销的生效边界

| 事件 | 从撤销事务提交或到期时起 | 已完成或正在途中的操作 |
| --- | --- | --- |
| 执行授权撤销或到期 | 整批停止分派、恢复、续租和新模型调用。失效代次无法提交新工作。执行服务停止 Worker，关停申请记入审计 | 已送出的请求无法撤回。未明尝试标记 `UNKNOWN`，未决结果隔离待查。不覆盖已发布 Artifact，已占预算不自动返还。同一登记下所有既有披露立即失效，旧链接和重放均不能继续读取报告或案例 |
| 披露授权撤销或到期 | 阻止该授权覆盖的后续报告、案例读取和导出，断开相应事件流，WebUI 清空受限视图。刷新、续传、旧链接和幂等重放均需重新授权 | 不影响已批准的执行任务和预算。已交付的字节无法远程收回，保留接收主体、内容版本、时间及导出审计 |

控制面在每次发放许可、受限读取、增量传输和发布前核对权限，不能仅在页面加载时检查。撤销请求与上述动作按事务顺序确定先后。保全证据不得重新发起任务、补发请求或扩大披露范围。

### 正式启动报文

下例为 ST-024 的启动请求，假设已获两份套件授权。服务端从会话识别操作者，客户端不能选择其中一份套件先看结果。

```http
POST /api/v1/studies/2ea726bb-69ea-4056-932a-e367361aac90/start HTTP/1.1
Content-Type: application/json
Idempotency-Key: 673a12ba-509d-4bbf-9c0b-ab8b13eb3a41
If-Match: "study-v7"

{
  "registration_id": "41da6bc0-3e06-4de1-b213-ba87a883f915",
  "registration_digest": "sha256:92b1d0b9ec38311340a3dd799b2f109ef303a923c7319ff138cf46487ecb1a01"
}
```

```http
HTTP/1.1 202 Accepted
Location: /api/v1/studies/2ea726bb-69ea-4056-932a-e367361aac90
Content-Type: application/json

{"study_code":"ST-024","jobs_total":30,"completed":0,"total":300}
```

`completed` 是已核验的计划查询数，包含已按协议形成有效失败记录的查询。它不表示答对题数。重发事件和已验证的重复回执不会增加该值。

## 5.3 一次正式研究的时序

在 ST-024 中，每套件有 5 个文档版本，A/B/C 合计 15 个任务。两套件一起启动。每个任务的两轮重复归入同一个 Run。逐轮独立建库时，60 次完整 `prepare` 是无缓存上限。登记允许 A/B 共用同轮构建时，挂载快照不改变 60 次预热与 300 次正式查询。

```mermaid
sequenceDiagram
    participant R as 研究者
    participant A as 审批者
    participant J as Java 控制面
    participant D as PostgreSQL
    participant P as Python 引擎
    participant W as 隔离 Worker
    R->>J: 确认预览并提交登记
    J->>P: 受控解析版本与冻结计划
    P-->>J: 计划摘要和比较资格
    J->>D: 保存不可变登记
    A->>J: 批准同一登记的两个套件
    J->>D: 锁定登记和预算，写入决定、两份授权和审计
    R->>J: 启动 ST-024
    J->>D: 整批校验并提交 30 个任务
    J-->>R: 202 与研究引用
    J->>P: 按可用并发槽派发一个任务
    P-->>J: 绑定 run_id
    loop 每轮核验准备结果
        P->>W: 核验身份，按原文建库或挂载已核验快照
        loop 每个计划问题
            P->>J: 登记尝试并核验租约
            J-->>P: 返回该次执行许可
            P->>W: 一次原生查询
            W-->>P: 回答与同次观测
            P->>P: 校验证据、评分、持久化
            P->>J: 提交检查点摘要
            J->>D: 确认检查点并追加进度事件
        end
        P->>W: 关闭本轮资源
    end
    P->>J: 申请发布并校验计划完整性
    J-->>P: 返回限定发布许可
    P->>P: 发布并回读校验 Artifact
    P-->>J: 回传结果引用和摘要
    J->>D: 对账并完成该任务
    opt V0.2 匿名复核
        A->>J: 全批收尾后按需授权匿名复核
    end
    J->>P: 使用冻结裁决与分析方案生成报告
    P-->>J: 受控报告引用与摘要
    A->>J: 批准指定主体读取该研究的报告版本
    R->>J: 读取分域报告并核查获准案例
```

PostgreSQL 事务不跨越模型调用或整次评测。预算预占与任务派发分别提交。第二步失败时，重试启动使用原有有效授权，不重复扣额。首次接触封存文档之前再次检查授权，准备阶段也可能向模型发送原文，不能把首次曝光推迟到第一道题。

## 5.4 Java 与 Python 的交接

以下均在私有网络的 `/internal/v1` 下。服务双向认证，凭证限时、限定接收方和操作，只在受保护请求头传递。浏览器不能持有服务凭证、存储位置、模型密钥或 Worker 启动命令。

**V0.1 服务鉴权。** 内部任务使用限定用途的 HMAC/Bearer 令牌，绑定 `(job_id, plan_digest, lease_epoch)`。派发、回执、模型调用和发布逐次核对绑定与当前许可，旧代次或跨用途调用均拒绝。登记前解析和收尾生成报告只授权相应资源与操作，无需虚构任务租约。

**V0.2 服务凭证。** 下表列出四类非对称签名短期令牌，独立只读对账进程仅持最后一类。

| 凭证用途 | 必须绑定 | 许可边界 |
| --- | --- | --- |
| 登记前解析 | 研究草稿版本、套件与配置摘要、解析范围 | 只读必要元数据并生成计划。此时尚无登记、执行授权或任务租约 |
| 任务执行 | 冻结登记、适用的套件授权、任务、计划摘要与有效 `lease_epoch` | 执行和回执按当前代次核验。开发任务免封存授权。停止命令另用限定任务的控制权限，允许撤权后停机 |
| 复核与生成报告 | 登记、用途、受控输入清单与版本摘要 | 复核另验接收主体和复核授权。生成报告绑定发布集合、裁决快照与统计方案。两者均不复用已结束的任务租约，均不自动授予结果披露权 |
| 只读对账 | 登记、原任务、Run、计划摘要、核查理由 | 无需续租，仅核验已存在的发布凭据。不能写入 Python、派发任务或读取逐题正文 |

**服务间请求。** 接收方先校验凭证用途与资源绑定，再按以下接口处理。即使主体相同，跨用途复用凭证也必须拒绝。

| 调用方 → 接收方 | 方法与资源 | 关键字段与约束 |
| --- | --- | --- |
| Java → Python | `POST /suites/resolve`、`POST /plans/resolve` | 按套件键、版本与摘要核验成员，或按实验 ID 解析单份计划元数据。省略原文、题干和 Gold |
| Java → Python | `POST /plans/resolve-batch` | 每次签名提交有序的 `experiment_ids` 和完整的 `manifest_digests`。每批复验所有套件的资格，按请求顺序返回整批计划。单批上限和错误处理见[控制面说明](../../control-plane/README.md#报告容量与复核) |
| Java → Python | `PUT /executions/{job_id}` | 传授权引用、计划引用与摘要、期限、代次、恢复清单。按任务持久化受理映射，首次返回 202 与 `run_id`，同代重发回读已有执行。高代次在接管确认后沿用同一 Run |
| Java → Python | `GET /executions/{job_id}`、`POST /executions/{job_id}/stop` | 查验受理结果、执行阶段、检查点与发布摘要，或请求停止。上一次响应丢失先查询，不能据此另开 Run |
| Python → Java | `POST /jobs/{id}/heartbeat` | 带 `run_id`、代次、执行阶段及运行时身份摘要。续租成功返回新期限，过期或被撤销时停止接收新工作 |
| Python → Java | `POST /jobs/{id}/attempts` | 按轮次、题目、种子、索引与配置身份申请单次许可。事务写入 `IN_FLIGHT` 再返回 `attempt_id`。同次请求重放仅可查状态，不授予再次推理 |
| Python → Java | `PUT /jobs/{id}/attempts/{attempt_id}/receipt` | 交付受控对象引用、`receipt_digest` 及校验状态。匹配当前租约和冻结身份才可确认。相同回执只记一次，冲突回执隔离核查 |
| Python → Java | `POST /jobs/{id}/publish`、`PUT /jobs/{id}/artifact` | 先核对完整检查点集合并取得发布许可，再返回最终清单摘要、Run 绑定与回读记录。旧代次不能替换已认可的发布版本 |
| Java → Python | `POST /reports/freeze` | 校验登记、发布清单集合、复核快照和统计协议。相同输入复用同一快照。输入变化生成新版本，须重新审批披露。Java 在发布前复核输入摘要和授权 |
| Java → Python | `POST /reports/read` | 按报告摘要读取报告或指定题次。Python 回调 Java 兑换一次性读取许可，复验已冻结原件。Java 交付前再次核对披露授权 |
| V0.2 对账服务 → Python | `GET /executions/{job_id}/publication-receipt` | 只读核验既有 RunRecord、Artifact 与计划绑定。返回已确认的发布状态、可信时间及摘要，未完成时不得触发补发布 |

**执行边界。** 同一任务只有一个活跃执行者。Java 管分派上限，Python 管该任务内的轮次、题序及 Worker。[Worker 接口](../../platform/src/rag_eval/worker/app.py) 继续使用 `GET /health`、`POST /prepare`、`POST /query`、`POST /close`。Worker 只接收本轮获准的输入，查询中不含标准答案、评分政策或其他组输出。实际模型、索引、适配器或预算与冻结配置不符时暂停，不自动改用可用的另一版本。

**预构建索引快照（Prepared Index Snapshot）。** 每轮仍走准备和身份校验。Python 在受控存储按 `(source_sha256, index_build_config_digest)` 寻址，首次建库后锁定实际 `index_artifact_digest`。同轮检查点恢复或登记声明同索引的 A · Native Mix 与 B · Protected Text + KG 可免重建图谱。先验授权，复算快照内容摘要并与原构建回执及锁定值比对，匹配后才只读挂载或复制到隔离暂存区。

[`IngestionReceiptV2`](../../platform/src/rag_eval/contracts/native.py) 保留实际 `index_artifact_digest`。`IngestionReceiptV2.details` 记录快照键及构建或挂载方式，复用时附原构建回执摘要和来源轮次。校验新回执的 `receipt_digest` 时一并核验这些信息。不能仅凭键相同认定索引一致，缺证或摘要冲突时暂停相关恢复与严格对照。查询结果不得共享。

**发布顺序。** Python 把逐题结果写入受控存储并校验后，再通知 Java。发布器只接受当前许可，按 Run 暂存、校验和一次性提交，保留原始 Artifact 2.0。Java 只在确认计划绑定和发布回执后写入索引、完成任务。研究报告另以冻结分析和获准复核快照为输入，不能由浏览器或 Java 重算指标。

## 5.5 任务中断、恢复与发布

交接与终态停止确认使用各自的到期时间、失败计数和人工处置入口。`admit` 只预留 Run，本代交接需经同租约响应、对账查询或心跳确认。连续五次失败后，交接暂停，停止确认则等待有权人员核查 `stop_review_version` 后用 `POST /api/v1/jobs/{id}/retry-stop` 单独重试。后者不续约，也不推理。详见[调度与停止回归](../../control-plane/README.md)和[版本决策](../decisions/0006-evaluation-integrity.md)。

正常路径为 `QUEUED → PREPARING → RUNNING → PUBLISHING → COMPLETED`。准备、执行或发布失联时进入 `INTERRUPTED`。接管时提升代次并进入 `RECOVERING`，对账后回到必要阶段。在途调用结果不明则进入 `NEEDS_REVIEW`。确认不可恢复时进入 `FAILED`，取消已生效时进入 `CANCELLED`。终态不可借恢复接口重跑。

```mermaid
sequenceDiagram
    participant J as Java 调度器
    participant P as Python 执行器
    participant S as 受控存储
    participant A as 审批者
    P->>J: 登记本题尝试并获取许可
    P->>P: 外部调用后失联
    J->>J: 租约失效，阻断旧代次
    J->>P: 核对原任务和 Run 的受理记录
    P->>S: 查找原尝试对应的持久化回执
    alt 存在完备且匹配的回执
        P-->>J: 提交恢复核验依据
        J->>J: 标记 VERIFIED，跳过本题
    else 无法确认外部调用结果
        P-->>J: 标记 UNKNOWN
        J->>A: NEEDS_REVIEW，限制后续执行
        A-->>J: 提供核验依据或终止
    end
```

| 中断点 | 恢复动作 | 禁止行为 |
| --- | --- | --- |
| 排队事务提交后响应丢失 | 携原键查询或重放启动，返回同一研究和任务 | 换研究编号重新获取额度 |
| 模型调用被明确拒绝，确证未执行 | 网关在同一题次尝试内按 5.7 退避重试，校验通过后只计一次进度 | 重发整题、增加封存额度或转入人工核查 |
| 校验结果已落盘，回执未送达 | 重新验证原尝试的计划、轮次、种子、索引及摘要，通过恢复通道补记 | 接受旧执行者的普通写入或再次推理 |
| 请求体发出后 `ReadTimeout`，或查询中 Worker / Python 崩溃且无已校验的持久回执 | 检查点标记 `UNKNOWN`，Job 转 `NEEDS_REVIEW`。只有核查证实原题次从未发出并留存裁决后，才可在原有效授权下签发新尝试。已曝光且无结果时按登记的缺失规则处理或终止 | 把超时等同于未调用、退还额度或自动补跑 |
| 完成通知丢失，执行授权已经失效 | V0.1 隔离并保留凭据和审计供人工核查。V0.2 由独立只读对账服务核实同一计划的原 RunRecord 已完成且 Artifact 在失效前已原子发布，Java 方可修复内部投影与索引。缺证仍隔离 | 接受旧租约回调、续租、补发布、重新推理或新增披露权限 |
| 完成通知丢失，执行授权仍有效 | 先校验同一 Run 的发布清单再恢复索引。需要补办发布时核验当前执行许可及租约，摘要冲突则隔离 | 覆写已发布结果或再生成一份正式成绩 |
| 取消与发布并发 | 事务决定先后。取消先提交则阻止发布并停止新尝试。进入发布后返回 409，先查验发布状态 | 通过取消删除已暴露的尝试和审计记录 |

模型调用的物理执行无法仅靠数据库保证恰好一次。验收承诺限于已核验题目不再推理、未知结果不自动重试、同一个 Run 至多认可一份正式发布。

## 5.6 实时进度与断线恢复

研究页先从 `GET /api/v1/studies/{id}` 获取同一事务视图下的汇总和事件游标，再用 `GET /api/v1/studies/{id}/events` 订阅。开发或已授权运行的单项视图使用 `GET /api/v1/runs/{run_id}/events`，封存中禁止研究者订阅单项明细。浏览器使用同源会话或可携带认证头的流式客户端，访问凭证不能放入 URL。

```text
id: ev1_0000000000000000207_PPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPP
event: progress
data: {"schema_version":1,"visibility":"SEALED_PROGRESS_ONLY","study_id":"10000000-0000-4000-8000-000000000024","completed":204,"total":300,"status":"NEEDS_REVIEW","cursor":"ev1_0000000000000000207_PPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPP"}

```

[版本 1 快照和事件样例](../../contracts/managed-progress-v1.json)使用示意签名。开发任务快照走 `GET /api/v1/runs/{run_id}/progress`。已披露单项视图的快照与订阅均需 `disclosure_id` 和 `report_digest`。

1. PostgreSQL 以研究为单位单调分配事件序号，业务变更与事件同事务提交。Redis 只提醒订阅者拉取，通知丢失时定期从持久层追赶。
2. `id` 为不透明游标，绑定主体、研究、可选 Run、授权范围及序号。首次订阅可带 `?after=<cursor>`，重连优先使用 `Last-Event-ID`。服务端按序补发，客户端按事件 ID 去重、按绝对计数覆盖。
3. 游标超出保留窗口时发送 `reset` 后断流，客户端丢弃旧快照重新获取。心跳使用 SSE 注释。每次补发和实时推送都按当前权限过滤，撤权即停止下发并关闭连接。
4. 运行中封存流仅定期发送批次汇总，不含题号、逐题成败、原文、分数、调用参数或按组拆分的成本。收到终态事件后重新鉴权取快照。执行完成不自动开放报告。

## 5.7 模型网关与故障验收

受控原生 LightRAG 子进程只连接 [Worker 回环服务](../../adapters/lightrag/src/rag_eval_lightrag_adapter/gateway_bridge.py)。抽取、关键词与回答共用登记的聊天模型，向量请求使用登记的嵌入模型。Worker 按轮次、预热序号或题次绑定许可，只转发聊天和嵌入。挂载快照时禁止模型请求。

支持显式路由的 Worker 使用网关的 `POST /v1/chat/completions`、`POST /v1/embeddings` 和 `POST /v1/rerank`。这些是模型代理路径，与控制面的 `/api/v1` 分开。按提供方与模型核算请求和 Token，入站验证任务凭证，出站由网关注入模型密钥。独立模型复核需核验复核范围和输入许可，按冻结的复核版本计量，不能借用原 Worker 的执行凭证。封存与正式延迟测量禁用响应缓存。直连服务无法核实的耗时、用量和模型身份应显示未知。

**确证未执行才自动重试。** 本地网关令牌桶等待或拒绝、请求发出前的 TCP `ConnectTimeout`、有上游拒绝执行凭据的 HTTP 429 / 502 / 503，按有界指数退避加随机抖动重试，遵守 `Retry-After`。每次重试前复查授权、租约与预算。用尽次数或时限按登记的失败规则处理，不将检查点置为 `UNKNOWN`，Job 不进 `NEEDS_REVIEW`。仅凭状态码无法确认是否执行时，按 5.5 隔离核查。

**逐次计量。** 网关重试保留题次的 `attempt_id`。`llm_usage_ledger` 在同一逻辑调用的 `call_id` 下从 1 递增 `attempt_no`，逐次记录阶段、模型版本、用量与结局，包括本地拒绝。建库、预热、正式查询、复核分列。任一题可能触发多次模型调用，不能由 300 次正式查询直接推算网关次数或费用。若登记要求硬性费用上限，计量范围或价格版本无法核实时应拒绝该项承诺。

接口错误示例为 `{"code":"BUDGET_EXHAUSTED","retryable":false,"trace_id":"tr_61ae"}`。使用 `X-Trace-Id` 关联服务调用。外部错误只给稳定原因码和可安全执行的动作。内部审计保留定位依据，不落提示词、题目、密钥或原始上游响应。

| 条件 | 预期行为与检查 |
| --- | --- |
| 未登录、越权访问、对象不可见 | 分别返回 401、403 或隐藏存在性的 404。撤权后，旧游标、详情链接与导出均不可继续读取 |
| 预登记内容不完整或分区冲突 | 返回 422，修正后重新预览。不可把未满足条件的配置送入模型 |
| 登记摘要漂移、预算耗尽、租约落后 | 返回 409，区分 `PLAN_DRIFT`、`BUDGET_EXHAUSTED`、`STALE_LEASE`。拒绝生效，记录审计 |
| 网关限流、熔断、上游超时 | 返回 429、503 或 504。限流带 `Retry-After`。用模拟上游分别核对明确拒绝和在途超时的尝试明细、进度及核查状态 |
| 政策库不可用、结果校验失败 | 返回 503 或 `409 ARTIFACT_INVALID`，暂停准入或披露。恢复后先对账，不以缓存结果替代 |

走查时用合成套件同时提交两个竞争登记，分别注入限流和第 205 个题次失联，断开并恢复进度流。正常批次撤销研究披露后，原报告和案例均不可读。按[验收矩阵](07-acceptance.md)核对额度、审计轨迹、检查点和可见字段。
