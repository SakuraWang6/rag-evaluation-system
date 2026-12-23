# 04 · 数据模型与表设计

[独立需求文档](../requirements/PRD.md) · [设计大纲](README.md) · [总体架构](03-architecture.md) · [接口与时序](05-interfaces.md)

## 4.1 数据归属与存储边界

**以下是托管模式的逻辑设计。** 当前单机模式继续用 [JobStore](../../platform/src/rag_eval/jobs.py) 和本地文件。现有 [Run 与 Artifact 协议](../architecture/RUN_ARTIFACT_V2.md) 仍然定义完成条件。托管时 Java 决定谁可以运行、哪项任务正在执行、谁可以查看。Python 决定本次测量实际产生了什么。

| 数据位置 | 唯一写入责任 | 保存内容 | 丢失或不一致时的行为 |
| --- | --- | --- | --- |
| PostgreSQL | Java 控制面 | 冻结登记、额度占用、任务租约、进度、受控内容引用、审计 | 暂停受管执行和披露，恢复账本并核对受控存储，不从缓存推算剩余额度 |
| 受控文件或对象存储 | Python 发布器 | 源文档、Release、Gold、运行计划、预构建索引快照、逐题核验结果、RunRecord、Artifact、复核及统计快照 | 校验失败时停止引用，隔离损坏对象。数据库摘要不能还原答案 |
| 受控登记存储 | Java 登记模块 | 只写一次的登记清单、分组依据、审批与披露范围快照，均按内容引用 | 缺少指定版本即拒绝授权、执行或读取 |
| Redis | 网关与事件模块 | 短期限流状态、开发缓存、事件提醒 | 进度回源数据库，限流采取保守策略。封存评测禁用响应缓存 |

部署时，单机数据目录与托管封存目录分开。Worker 只读本次获准的文档、问题和索引快照，不能挂载题库、Gold、检查点或 Artifact 目录。只给用户发经校验的视图，不发内部对象地址。受限内容的读取必须先通过授权与审计。

## 4.2 设计约定与基数

| 单位 | 对应关系 | ST-024 计划量 |
| --- | --- | ---: |
| 研究与登记 | 一项研究冻结一版登记，修改已登记内容需派生新研究 | 1 |
| 套件版本与授权 | 一个领域一个封存套件版本，每份套件有一个覆盖全部配置与重复的授权 | 2 |
| 成员与配置 | 每个成员引用一个文档 Release，配置 A、B、C 分开冻结 | 10 个成员，3 个配置 |
| Job 与 Run | 每个成员与每个配置组成一个 Job，Python 首次受理后绑定一个 Run | 30 个 Job，最多 30 个 Run |
| 轮次与检查点 | 轮次内逐题执行，检查点粒度为同一 Run、轮次和题目 | 60 轮，独立准备上限 60 次，300 个检查点 |

**读表约定**

- 下表首列列出表名及主键。除特别标注外，主键及其引用为 `uuid`。箭头指向被引用的表，省略目标列时引用该表主键。列名后 `?` 表示可空。逻辑唯一键和检查条件列在最右栏。
- 简记 `时间` 为 UTC 的 `timestamptz`，`摘要` 为校验格式的 `text`，`引用` 为存储服务签发的内部对象键 `text`。主体标识为认证服务返回的稳定 `text`。所有表均有创建时间，状态可变的表另有更新时间与乐观锁版本 `bigint`。冻结数据和审计历史默认禁止级联删除。
- 保留 [Python 计划](../../platform/src/rag_eval/runs/plans.py) 的原始标识和摘要语法。Release 摘要是 64 位小写十六进制，计划摘要携带 `sha256:` 前缀。跨语言核对同一序列化版本的字节，不让 Java 重新序列化 Python 模型后再算摘要。新清单固定编码、排序、数值表示及 schema 版本。
- 下文每张关系图只画本节核心关系。跨表字段清单还要求组合外键或等效的事务约束，以免把合法 ID 拼成错误的授权范围。
- V0.1 由已认证会话或可信身份头识别保管员 `custodian`、研究者 `researcher` 和审批者 `approver`。创建、审批与读取均按当前角色和资源范围校验，兼任角色也禁止自批。审批与撤销时保留当时主体、角色及理由，避免人员调整后丢失历史依据。

## 4.3 文档、套件与研究登记

### 套件先于研究冻结

```mermaid
erDiagram
    holdout_pools o|--o{ document_families : covers
    holdout_pools o|--o{ benchmark_suites : limits
    document_families ||--o{ suite_members : groups
    benchmark_suites ||--o{ suite_members : contains
    benchmark_suites ||--o{ registration_suites : pinned
    experiment_registrations ||--|{ registration_suites : selects
    eval_studies ||--o| experiment_registrations : freezes
    eval_studies ||--o{ study_arms : compares
```

| 表与主键 | 主要字段 | 约束与用途 |
| --- | --- | --- |
| **holdout_pools** · `pool_id` | `pool_key text`、`batch_limit int`、`arm_limit int`、`policy_digest 摘要` | 封存材料共享的额度账本。键唯一，两项上限默认 1，均须为正。受控审批调整须留痕 |
| **document_families** · `family_id` | `family_key text`、`split text`、`pool_id? → holdout_pools`、`grouping_digest 摘要` | 全局家族键唯一。`sealed_test` 必须有额度池，`dev` 无额度池。公开演示仅允许取自开发材料 |
| **benchmark_suites** · `suite_id` | `suite_key text`、`revision int`、`domain text`、`split text`、`pool_id? → holdout_pools`、`manifest_ref 引用`、`manifest_digest 摘要`、`frozen_at 时间` | 唯一 `(suite_key, revision)`。一行是一版已冻结套件。每版只含一个分区，封存版绑定一个额度池 |
| **suite_members** · `member_id` | `suite_id → benchmark_suites`、`family_id → document_families`、`document_id text`、`release_id text`、`release_digest 摘要`、`source_digest 摘要`、`mapping_digest 摘要` | `(suite_id, family_id)` 和 `(suite_id, release_id)` 分别唯一。成员与套件的分区、额度池必须一致。核对 Python Release 身份 |
| **eval_studies** · `study_id` | `study_code text`、`owner_id text`、`title text`、`parent_id? → eval_studies`、`draft_ref 引用`、`event_seq bigint` | `study_code` 唯一，如 ST-024。草稿修订用版本号防覆盖。登记后冻结业务内容，后台仍可推进事件高水位 |
| **study_arms** · `arm_id` | `study_id → eval_studies`、`arm_code text`、`role text`、`system_id text`、`profile_version text`、`target_identity text`、`config_ref 引用`、`config_digest 摘要` | 每项研究内配置代号、配置摘要分别唯一。A/B 可以共用系统和目标版本，策略参数不同 |
| **experiment_registrations** · `registration_id` | `study_id → eval_studies`、`registered_by text`、`registered_at 时间`、`manifest_ref 引用`、`registration_digest 摘要` | `study_id` 唯一。登记内容及其关系一经提交只读。清单固定全部计划、比较、评分、统计和披露规则 |
| **registration_suites** · `registration_suite_id` | `registration_id → experiment_registrations`、`suite_id → benchmark_suites`、`manifest_digest 摘要` | 唯一 `(registration_id, suite_id)`。引用版本与套件摘要一致。冻结时拒绝跨套件重复家族及开发与封存混用 |

**家族和额度池怎样防止换名重测？** 保管员在导入时将财报摘录、同源修订和近重复材料归到稳定家族。家族清单保留来源标识、内容指纹与人工复核依据。相似性未判清时不得写入正式套件。同一来源的重复条目先合并成一份可核验文档，不能合并时须排除或降级为探索。家族首次封存后固定到其额度池。复制、重命名、换版本或拆分套件均沿用原池。首版拒绝跨额度池混编和同一登记重复选择一个池。新研究不会重置既有消耗。

**登记固定哪些信息？** 受控清单逐项列出 `(suite_id, member_id, arm_id)` 对应的 Python `experiment_id`、计划引用和摘要。清单附目标版本、模型锁、解析与索引参数、快照共享范围、题目范围、种子、重复次数及[分析方案](02-evaluation.md)。配置摘要涵盖真正改变执行的内容，排除显示名、注册人、提交时间、Job ID 和凭据值。运行仍须核对完整原始计划，不能用该配置摘要替代。

## 4.4 授权、披露与审计

一条登记可同时引用论文和财报套件。整批执行只作一次审批决定。执行许可不会自动打开阅读权限，报告披露须另行审批。

```mermaid
erDiagram
    experiment_registrations ||--o| registration_decisions : receives
    registration_decisions ||--o{ sealed_test_grants : approves
    registration_suites ||--o| sealed_test_grants : permits
    holdout_pools ||--o{ sealed_test_grants : allocates
    sealed_test_grants ||--|{ grant_arms : includes
    study_arms ||--o{ grant_arms : limits
    experiment_registrations ||--o{ disclosures : scopes
    experiment_registrations o|--o{ audit_logs : records
    idempotency_records {
        uuid request_pk PK
        text principal_id
        text operation
        text key_digest
        text request_digest
        text result_ref
    }
```

| 表与主键 | 主要字段 | 约束与用途 |
| --- | --- | --- |
| **registration_decisions** · `registration_id → experiment_registrations` | `decision text`、`decided_by text`、`decided_at 时间`、`reason text`、`registration_digest 摘要` | 主键同时是外键。封存登记无决定行时待审。仅允许一次插入 `APPROVED` 或 `REJECTED`，理由必填，审批人不得是申请人。开发登记免审 |
| **sealed_test_grants** · `grant_id` | `registration_id → registration_decisions`、`(registration_id, suite_id) → registration_suites`、`pool_id → holdout_pools`、`batch_slot int`、`approved_by text`、`approved_at 时间`、`expires_at 时间`、`revoked_at? 时间`、`exception_reason? text` | 唯一 `(registration_id, suite_id)` 和 `(pool_id, batch_slot)`。只可引用已批准决定，审批人和时间须一致。过期和撤销只阻止继续使用，已占位置不自动返还 |
| **grant_arms** · `grant_arm_id` | `grant_id → sealed_test_grants`、`arm_id → study_arms`、`pool_id → holdout_pools`、`config_digest 摘要`、`arm_slot int` | 唯一 `(grant_id, arm_id)` 和 `(pool_id, config_digest, arm_slot)`。只能绑定该登记下的配置与原池。分别限制总批次和同一配置的次数 |
| **disclosures** · `disclosure_id` | `registration_id → experiment_registrations`、`subject_id text`、`scope text`、`report_digest? 摘要`、`manifest_ref? 引用`、`manifest_digest? 摘要`、`approved_by text`、`approved_at 时间`、`expires_at 时间`、`revoked_at? 时间` | V0.1 按主体、研究和报告摘要签发。V0.2 范围清单的引用与摘要成对必填，仅匿名复核授权可无报告摘要 |
| **audit_logs** · `audit_id` | `registration_id? → experiment_registrations`、`actor_id text`、`action text`、`resource_type text`、`resource_id text`、`decision text`、`reason_code text`、`request_id text`、`facts_ref? 引用`、`facts_digest? 摘要`、`occurred_at 时间` | 只追加。未知目标、拒绝、恢复、读取、导出、撤销和例外均留痕。受控凭证引用与摘要成对存在。按需记录计划及 Artifact 摘要，禁止写入题文、密钥或原始错误栈 |
| **idempotency_records** · `request_pk` | `principal_id text`、`operation text`、`key_digest 摘要`、`request_digest 摘要`、`result_ref 引用` | 唯一 `(principal_id, operation, key_digest)`。与业务更新同事务提交。结果只保存业务对象标识，重放前重新检查当前权限 |

**分配方式。** 把一次批次额度表示为池内的位置 `1…batch_limit`，每个获准配置再占用独立的 `1…arm_limit` 位置。上界由锁定池行的事务校验，应用账号不能绕过分配过程直接写入。默认两个领域分别占用各自的第 1 个位置，每个领域中的 A/B/C 分别占各自配置的第 1 个位置。改名、换操作者和重建 Job 都无法增加额度。

**V0.1 研究级披露。** 运行中或无有效披露授权时为 `SEALED_PROGRESS_ONLY`，研究者只见汇总进度。全批收尾后，Python 固定报告版本。审批者向指定主体签发 `DISCLOSED`，可读该版分域报告并按权限查看案例，不默认开放 Gold 或下载。逐次核对主体、登记、`report_digest` 和有效期，撤销或到期即收回相应权限。

**V0.2 披露清单。** 匿名复核范围 `review` 绑定已验证的 Artifact、案例摘要、轮次、临时别名与允许读取的字段。复核前尚无最终报告。裁决冻结后，汇总、案例、证据、导出分别绑定报告版本及允许的子集。清单自身的 `manifest_digest` 不可代替报告摘要。

**审计边界。** 业务成功与审计事件一起提交，包括审批者明确驳回申请的决定。越权、超额或并发冲突等被系统拒绝的请求回滚业务变更，在独立事务中写拒绝记录，不代替人工驳回。受限读取先提交审计再释放内容。若账本不可写，不执行受限操作，另报脱敏故障告警。只有受控维护角色可归档，应用账号没有审计表更新和删除权。

## 4.5 任务、运行与结果索引

### 只有完成且验真的 Run 可以建立结果索引

```mermaid
erDiagram
    registration_suites ||--o{ eval_jobs : schedules
    suite_members ||--o{ eval_jobs : specifies
    study_arms ||--o{ eval_jobs : configures
    sealed_test_grants o|--o{ eval_jobs : authorizes
    eval_jobs ||--o| eval_runs : binds
    eval_runs ||--o{ eval_case_checkpoints : resumes
    eval_runs ||--o{ eval_run_metrics_index : projects
    experiment_registrations ||--o{ llm_usage_ledger : accounts
    eval_jobs o|--o{ llm_usage_ledger : invokes
    eval_studies ||--o{ run_events : orders
    eval_jobs o|--o{ run_events : emits
```

| 表与主键 | 主要字段 | 约束与用途 |
| --- | --- | --- |
| **eval_jobs** · `job_id` | `(registration_id, suite_id) → registration_suites`、`member_id → suite_members`、`arm_id → study_arms`、`grant_id? → sealed_test_grants`、`experiment_id text`、`plan_ref 引用`、`plan_digest 摘要`、`status text`、`lease_owner? text`、`lease_epoch bigint`、`lease_until? 时间`、`reason_code? text` | 唯一 `(registration_id, member_id, arm_id)`。成员必须属于该套件，配置必须属于该研究，封存任务还须匹配授权和 `grant_arms`。任务只引用已登记计划 |
| **eval_runs** · `run_pk` | `job_id → eval_jobs`、`run_id text`、`record_ref 引用`、`record_state text`、`artifact_ref? 引用`、`artifact_digest? 摘要`、`verified_at? 时间` | `job_id` 与 Python `run_id` 各自唯一，限定一个托管存储命名空间。状态为 RunRecord 投影，引用与校验时间仅在完成时同时存在 |
| **eval_case_checkpoints** · `checkpoint_id` | `run_pk → eval_runs`、`repetition int`、`case_id text`、`seed bigint`、`attempt_id uuid`、`lease_epoch bigint`、`binding_digest 摘要`、`status text`、`receipt_ref? 引用`、`receipt_digest? 摘要`、`reason_code? text` | 唯一 `(run_pk, repetition, case_id)`，`attempt_id` 唯一。轮次从 1 开始。仅 `VERIFIED` 行持有核验回执和摘要。已验证行不可覆写 |
| **eval_run_metrics_index** · `metric_pk` | `run_pk → eval_runs`、`artifact_digest 摘要`、`metric_id text`、`descriptor_digest 摘要`、`status text`、`value? double precision`、`observed_count int`、`total_count int` | 唯一 `(run_pk, metric_id, descriptor_digest)`。只投影已发布摘要中可直接读取的指标。不可用时数值为空。观测数介于 0 和总数之间。索引失配时停用并重建 |
| **llm_usage_ledger** · `usage_id` | `registration_id → experiment_registrations`、`job_id? → eval_jobs`、`checkpoint_id? → eval_case_checkpoints`、`review_digest? 摘要`、`phase text`、`route? text`、`repetition? int`、`warmup_index? int`、`call_id uuid`、`attempt_no int`、`provider text`、`model text`、`model_revision text`、`latency_ms? bigint`、`input_tokens? bigint`、`output_tokens? bigint`、`cache_hit? boolean`、`outcome text` | 唯一 `(call_id, attempt_no)`。每次尝试单独计账，含本地拒绝。轮次和预热序号从 1 开始。[V5](../../control-plane/src/main/resources/db/migration/V5__metered_model_routes.sql) 之前的路由、轮次和预热序号留空。用量及耗时非负，未观测留空。未经过网关的处理另标覆盖缺口 |
| **run_events** · `event_id` | `study_id → eval_studies`、`job_id? → eval_jobs`、`seq bigint`、`event_type text`、`completed? int`、`total? int`、`visibility text`、`occurred_at 时间` | 唯一 `(study_id, seq)`，位于 `eval_studies.event_seq` 的高水位随对应事件事务递增。进度以计划内的题次计，范围为 0 至 total。仅白名单事件可出站，封存视图不发送逐题事件 |

**两种状态分别存放。** Java Job 取 `QUEUED`、`PREPARING`、`RUNNING`、`INTERRUPTED`、`RECOVERING`、`NEEDS_REVIEW`、`PUBLISHING`、`COMPLETED`、`FAILED` 或 `CANCELLED`。[RunRecordV2](../../platform/src/rag_eval/runs/records.py) 仍用 `pending`、`running`、`completed`、`failed`、`cancelled`。可恢复中断保留未终结的 Run，禁止把 Python 的终态改回运行。若 Python 已不可逆终结，本次任务停止，后续处理需重新判断是否有权重测。

**检查点绑定。** 受控回执关联计划摘要、Release 身份、运行时版本、模型与索引身份、题目、轮次、种子和该题已校验的结果。每轮核验准备结果，轮内复用索引。种子取基准种子加轮次减一。恢复时按相同绑定重新验证，不能证明可重现时暂停。已验证的失败案例也是一次有效执行记录，不能因低分或观测缺失而重试。

**预构建索引快照（Prepared Index Snapshot）。** Python 在受控存储按 `(source_sha256, index_build_config_digest)` 寻址。构建摘要覆盖影响建库的版本、模型、参数和种子，排除纯查询策略。相同输入仍可能构建出不同图谱。首次建库后按轮次或登记的共享组锁定 `index_artifact_digest`，保留原构建回执，不能按键取最新版本替换。

同轮恢复或登记允许的同索引 A/B 对照可免重建。Python 先核验授权，复算快照内容摘要并与锁定值核对，再只读挂载或复制到隔离暂存区。用 [`IngestionReceiptV2`](../../platform/src/rag_eval/contracts/native.py) 的 `index_artifact_digest` 证明索引一致，`IngestionReceiptV2.details` 记录快照键和构建或挂载方式，复用时附原构建回执摘要及来源轮次。缺少依据或摘要冲突时暂停核查，禁止直接换用新图谱或重复推理。

**调用计量（R07）。** `phase` 取建库 `ingestion`、预热 `warmup`、正式查询 `query`、复核 `review`。前三类必须绑定同一登记下的任务，正式查询还需绑定该任务的题次。批次结束后的独立复核用登记和受控复核请求摘要关联，允许不挂任务。每个逻辑请求从 `attempt_no = 1` 计，后续尝试保留原阶段和 `call_id`，按大于 1 的序号单列重试开销。阶段总计与其中的重试不能再次相加。

**结果边界。** Run 摘要和研究级结论分开。跨文档报告固定登记摘要、Artifact 摘要列表、评分与统计版本、复核快照摘要和统计结果。报告生成后按版本单独批准披露。后续复核以新报告版本追加，不能覆盖既有报告。查询结果索引时也要检查当前披露权限。

## 4.6 并发事务与异常恢复

### T1　冻结与登记

1. 数据保管员按稳定家族键排序加锁，核验来源、分区、额度池与正式准入。套件与全部成员同事务入库。并发导入相同家族由唯一键裁决，冲突时重新读取归属，跨分区时拒绝。
2. Python 固定各计划后，Java 对草稿版本加锁，重新比较成员数、配置数、清单摘要与所有计划项。只有集合完全相等，才一次写入登记、套件关系和审计。登记快照及关联配置此后不可修改。冻结过程不创建 RunRecord。
3. 各阶段写入均按主体、操作和幂等键争用唯一行。相同请求摘要返回已提交的对象标识。同键不同内容时拒绝。并发竞争失败的事务须读回原记录，不能另行分配额度。

### T2　审批和开始分成两个事务

- **决定。** 批准与人工驳回都先锁同一登记行，核对摘要、审批资格、申请人和既有决定。对不同请求，先提交的决定生效，后到者收到冲突。数据库禁止应用账号更新或删除决定。人工驳回同事务写 `REJECTED`、理由、幂等结果和审计，不占额度。要重新申请须派生新研究。
- **批准。** 继续按 `pool_id` 排序锁定全部额度池，再按配置摘要顺序核对额度、有效期、占用和例外依据。一次写入 `APPROVED`、所有 grant、配置占位、幂等结果和审计。提交时以数据库延迟约束触发器核验审批人与申请人不同、登记摘要一致、批准的套件及配置完整匹配、驳回时没有授权。任一条件不满足则全部回滚，包括批准决定。
- **开始。** 锁定登记与授权。封存登记须有批准决定，再查实际版本、撤销、有效期及清单摘要。对清单中的成员和配置逐项落 Job，在同一事务登记首个进度事件。提交后调度器方可领取。重复开始返回原任务集合，不能增加任务。
- **撤销或到期。** 任一套件的授权失效，整项正式登记停止新派发、续租和恢复，在途请求转入核查。授权仍有效的正常恢复沿用原授权与原 Run。已暴露后改变策略或例外重测须另行审批并标为探索。

### T3　领取、执行与恢复

- 领取方以短事务锁定可执行任务，跳过已被锁定的行，写入租约所属者、到期时间并递增 `lease_epoch`。领取、续租、写检查点、交付发布和完成回写均需核验当前状态与有效代次。数据库事务不跨越模型调用。
- Python 以 `job_id` 及计划摘要幂等受理。首次成功返回 `run_id`，若持久化绑定前回执丢失，先按原键查询并对账，禁止创建第二个 Run。旧代次回调不得推进状态。
- 准备阶段已可能发送文档，首次读入原文前就要校验授权并记录访问。逐题外部请求发出前，再校验授权并提交 `IN_FLIGHT` 行。收到经 Python 校验并持久化的回执后，在同一事务写 `VERIFIED`、进度和事件。重放相同回执不重复计数，冲突回执隔离待查。
- **确证未执行。** 本地网关令牌桶等待或拒绝、发送前 TCP `ConnectTimeout`、上游明确拒绝执行的 HTTP 429 / 502 / 503 均自动重试。仅凭状态码不能推定未执行。每次先复查授权和租约，按有上限的指数退避加抖动，遵守 `Retry-After`。保留题次 `attempt_id`，在 `llm_usage_ledger` 同一 `call_id` 下递增 `attempt_no`，以 `outcome` 区分拒绝原因。耗尽重试预算按登记的失败规则处理，不转 `UNKNOWN` 或 `NEEDS_REVIEW`。
- **在途结果不明。** 请求体发出后发生 `ReadTimeout`，或 Worker / Python 在查询中崩溃且无持久化核验回执，检查点标为 `UNKNOWN`，Job 转 `NEEDS_REVIEW`，禁止自动补发。中断后复验并跳过已验证项，能取回同一尝试的持久回执则对账。核查者须记录原尝试 ID、依据摘要、处置和理由。仅在确证未发出时，才允许原授权下以新尝试 ID 替换待查尝试并留存旧尝试审计。确认曝光却无可用结果时按登记规则终止，或由 Python 发布核验过的不可用记录。

### T4　发布、对账与事件

Java 确认预期集合和已核验集合完全相同后进入 `PUBLISHING`。Python 以 Run 为单写入边界，验证当前发布许可，校验暂存内容及计划绑定后原子发布。相同目的地已存在时，仅允许同一已验证内容，字节冲突须隔离。Java 收到完成记录并核验成功后，事务写入完成投影、结果索引与完成事件。

文件发布与数据库提交分属两个系统。若发布成功但数据库写入失败，恢复程序先核验同一份 RunRecord 和 Artifact，再补写投影。若只有暂存文件或缺失完成记录，须持有效执行授权和当期租约，由 Python 对账并完成校验。不能依据目录存在就判断成功，也不能直接重做推理。

**失效后的只读对账。** 授权撤销或到期后，旧租约无法提交完成回执。V0.1 隔离未决记录，保留审计供人工核查。V0.2 独立只读对账服务可凭专用许可读取已存在的发布凭据。仅当受信记录证明同一计划的 RunRecord 已完成且 Artifact 在失效前已原子发布，Java 才可幂等修复内部完成投影和索引，记录审计。不能证明先后、内容不全或摘要冲突时隔离待查。此路径不续租、不改源内容、不补推理、不重新发布，也不授予披露权。

事件在状态事务内分配研究序号，提交后通知 Redis。重连时校验订阅权限与游标范围，按序补读。过期游标改取有权限的进度快照，按快照序号继续。

## 4.7 访问路径、迁移和保留

### 索引按访问路径建设

主键与唯一键已经覆盖按幂等键、登记成员、批次占用、题次及事件游标查找。下面是首轮建议增加的索引，实际保留哪些由开发集查询计划和压测决定。

| 场景 | 表与建议索引 | 排序和过滤 |
| --- | --- | --- |
| 研究列表 | `eval_studies(owner_id, created_at, study_id)` | 同一权限范围按时间和 ID 倒序游标翻页 |
| 调度领取 | `eval_jobs(created_at, job_id)` | 仅覆盖排队行，稳定顺序领取 |
| 租约到期 | `eval_jobs(lease_until, job_id)` | 仅覆盖有租约的活动行，定期分段扫描 |
| 恢复核对 | `eval_case_checkpoints(run_pk, status, repetition)` | 先定位在途和未知尝试，再校验已完成集合 |
| 授权核验 | `disclosures(registration_id, subject_id, scope, expires_at)` | 优先未撤销行，每次仍检查当前时间和清单范围 |
| 受控审计 | `audit_logs(registration_id, occurred_at, audit_id)` | 按登记追溯，另按请求 ID 关联同一次操作 |
| 网关用量 | `llm_usage_ledger(registration_id, phase, created_at)` | 按登记与阶段查询时间段内的调用明细 |

### 上线、回退与清理

1. **分步迁移。** 以 Flyway 依次建立登记与权限、调度与检查点、事件与索引。先装约束、角色和权限，再接入合成开发任务。用空库安装、跨版升级和备份还原三条路径验证。保留原单机目录，不主动导入历史 Run 或追授封存资格。
2. **回退。** 停止新派发，使未完成租约失效，核对外部调用、发布目录和预算。回退只切到兼容数据版本。不可将未完成封存任务改派到单机模式。若恢复出的数据库可能遗漏已发生的暴露，先冻结相关额度池，依据独立备份和审计记录人工对账。
3. **保留。** 已登记的清单、版本、授权占位、复核快照、审计和最终结果在研究保留期内共同保存。不得通过清理幂等键、删任务或归档结果释放额度。封存材料实际保留与删除期限需在正式使用前由保管员确认。
4. **清理。** 事件按回放窗口裁剪，保留研究序号高水位。先验证最终 Artifact、结束恢复与争议窗口，再回收不再被引用的临时回执和索引快照。孤立暂存对象先隔离，经两次引用核对且无活跃发布或租约后清理。记录清理范围和决定依据。

## 4.8 样例对账与验收

以下为 ST-024 的**预期计数**，用于开发环境的合成数据演练。正式调用次数由实际模型路由决定，不能由案例数直接推导。

| 时点或注入故障 | 可检查的结果 |
| --- | --- |
| 一个财报家族同时出现在开发和封存材料 | 冻结被拒绝，有拒绝审计。不存在半套成员或可执行登记 |
| 审批者对同一登记并发批准与驳回 | 只有 1 条决定。批准时完整占位，驳回时无占位。失败请求只写冲突审计 |
| 已批准，尚未启动 | 1 个冻结登记，2 条登记与套件关系，2 个批次占位和 6 个配置占位。没有 Job 或 Run |
| 两份新登记并发竞争最后一份财报池额度 | 只有一份登记获完整授权，不出现只有论文授权的半批次。被拒登记无新增占位、无 RunRecord |
| 开始接口在响应丢失后重放 | 仍为 30 个 Job。每个 Job 至多对应一个 Python Run。旧租约写入被拒绝 |
| 登记 A/B 共享构建，随后同轮中断恢复 | 两组与恢复回执可追溯到同一构建，内容摘要一致，无重复建图。替换同键快照后拒绝复用 |
| 上游明确拒绝执行并返回 429，随后成功 | 同一调用的尝试序号为 1、2，检查点只验证一次，进度只加 1，无待查项 |
| 第 204 个题次验证后，在下一个题次调用中失联 | 串行演练下保留 204 个已验证项、1 个待查项和 95 个未发起项。核查完成前，恢复不会把已知进度推进到 205 |
| 正常收尾，完成通知重复送达 | 30 个已验证 Run 和 300 个已验证检查点。每轮独立 `prepare` 时，无缓存上限为 60 次，按登记复用快照不改变题次。每个 Run 只关联一份正式 Artifact |
| 批准研究级披露，随后撤销 | 获批前只见汇总进度，获批后可读指定版本的分域报告并按权限查看 F03-Q02。撤销后原报告、案例及历史游标均不能继续使用，保留审计 |

[接口与故障时序](05-interfaces.md) · [验收矩阵](07-acceptance.md)
