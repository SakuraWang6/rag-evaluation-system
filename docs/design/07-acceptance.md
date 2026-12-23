# 07 · 验收矩阵与交付顺序

[设计大纲](README.md) · [产品需求](../requirements/PRD.md) · [两周路线图](../ROADMAP.md)

## 7.1 验收范围与证据

**评审稿，以下用例全部未执行。** 表中数字为合成演练的预期值。每次验收固定平台提交、适配器和目标版本、模拟上游、输入及判分规则。每个用例留存「编号、执行人、版本、预期、实测、证据引用、判定、复验记录」。只提供脱敏摘要，原始材料按授权保管。

- **通过**要求能从保存的证据复核结果。拒绝场景须同时证明无越权内容、无额外执行或扣额，并能查到拒绝记录。
- **失败**指实测与约定不符。缺少前置能力、决策或证据时记为**阻塞**，不得以演示成功替代。修复后复验相关用例和受影响的上下游。
- **V0.1 两周交付。** P0 在模拟封存环境验收。P1 的页面和演示可分期交付。首次受控用数前，所有已开放入口均须通过 T11。
- **V0.2 扩展。** 保留第 7.3 节的细粒度披露、匿名复核、四类令牌和独立对账演练，均不作为 V0.1 的签收条件。

## 7.2 从需求到可核查的结果

章节索引　[02 实验协议](02-evaluation.md) · [03 架构](03-architecture.md) · [04 数据](04-data.md) · [05 接口](05-interfaces.md) · [06 界面](06-interface-design.md)

| 需求与用例 | 设计章节 · Issue | 操作与对照 | 通过证据 |
| --- | --- | --- | --- |
| R01 · T01 · P0 | 2.2、4.3 · [#5](https://github.com/SakuraWang6/rag-evaluation-system/issues/5) | 分别导入自有 DOCX、论文、表文问答的开发样本。再次导入同源版本，另构造缺单位、缺 Gold 和证据错位的样本 | 重建清单和坐标摘要一致。核对原段落与逻辑单元格。异常条目有待审或排除原因，未静默发布 |
| R02 · T02 · P0 | 2.2、4.3 · [#5](https://github.com/SakuraWang6/rag-evaluation-system/issues/5) | 将同一财报两张表、修订稿及近重复样本跨区分配。再加入来源不明条目。修正后发布，再改一题 | 冲突时无部分写入。新版本与旧版摘要可分别核验。换名或拆分不改变原额度池 |
| R03 · T03 · P0 | 2.1、3.2、5.4 · [#3](https://github.com/SakuraWang6/rag-evaluation-system/issues/3)、[#4](https://github.com/SakuraWang6/rag-evaluation-system/issues/4) | 独立保存同目标 A/B 和 C，重启后逐一核验。替换目标版本、关闭所需能力，再尝试只返回答案的外部服务 | 实测身份与登记逐项相符才能正式执行。漂移时无正式提问。外部服务只显示已证实的能力，不推断索引或证据 |
| R04 · T04 · P0 | 2.3、4.3、5.2 · [#9](https://github.com/SakuraWang6/rag-evaluation-system/issues/9)、[#15](https://github.com/SakuraWang6/rag-evaluation-system/issues/15)、[#13](https://github.com/SakuraWang6/rag-evaluation-system/issues/13) | 预览 ST-024，删去主指标或改变预算后用旧摘要登记。完整登记后尝试覆写 | 预览显示 30 个 Run、独立准备上限 60 次、300 次正式查询及配置差异，不触发推理。缺项或漂移被拒，`experiment_registrations` 与 30 份计划摘要不变。变更另建研究 |
| R05 · T05 · P0 | 4.4、4.6、5.2 · [#15](https://github.com/SakuraWang6/rag-evaluation-system/issues/15) | 在本地演练与托管入口用轻量认证会话或受信身份头验证 `custodian`、`researcher`、`approver` 三角色。模拟伪造身份、自批执行或披露、跨域余额不足、竞争最后额度和换名重提 | 冒用和自批一律拒绝。按 `holdout_pools` 行锁整批占位，一域不足则全不占。足额竞争仅一项获批，写入 2 条 `sealed_test_grants`、6 条 `grant_arms`。批准前无运行 |
| R06 · T06 · P0 | 4.5–4.6、5.4–5.5 · [#9](https://github.com/SakuraWang6/rag-evaluation-system/issues/9)、[#15](https://github.com/SakuraWang6/rag-evaluation-system/issues/15) | 重放启动、同键换内容、接管后提交旧回执。分别在调用中、结果落盘后、发布确认前中断，再演练取消 | 同键同内容只有一组任务，冲突返回 409。旧代次被拒，已核验题重复推理为 0，未知调用不自动补发。取消不退已占用额度 |
| R07 · T07 · P0 | 4.5、5.7 · [#8](https://github.com/SakuraWang6/rag-evaluation-system/issues/8)、[#9](https://github.com/SakuraWang6/rag-evaluation-system/issues/9) | 限制并发与费用，模拟限流、熔断、超时和计量缺口。对照模拟上游请求日志 | 并发峰值不超配置，费用上限无法核实时拒绝硬限额任务，不擅换模型。建库、预热、提问、复核和重试可对账。未计量项显示未知 |
| R08 · T08 · P1 | 5.6、06 · [#10](https://github.com/SakuraWang6/rag-evaluation-system/issues/10)、[#11](https://github.com/SakuraWang6/rag-evaluation-system/issues/11) | 断网重连、重复事件、丢失通知、过期游标及刷新。键盘完成操作 | 以持久快照为准，过期重取，重复不累加。状态有文字，错误说明原因、保留内容及下一步。越权检查见 T11 |
| R09 · T09 · P0 | 2.4、5.2 · [#5](https://github.com/SakuraWang6/rag-evaluation-system/issues/5)、[#13](https://github.com/SakuraWang6/rag-evaluation-system/issues/13) | 输入数值、单位歧义、拒答、答对但缺支持的样例。追加相反裁决并回读旧报告 | 核对规则结果、裁决版本、支持性与证据状态。旧报告仍用原快照，Artifact 摘要不变 |
| R10 · T10 · P0 | 2.4–2.6、06 · [#13](https://github.com/SakuraWang6/rag-evaluation-system/issues/13)、[#11](https://github.com/SakuraWang6/rag-evaluation-system/issues/11) | 复算两文档例，移除一侧重复、损坏来源映射或改变指标定义。另设两域方向相反的样本 | 文档等权得 +12.5 个百分点。缺失显式计数，未知不填零，不兼容不排名。分域列出成本、可比范围、区间或无法估计的理由 |
| R11 · T11 · P0 | 4.4、5.1–5.2、5.6 · [#15](https://github.com/SakuraWang6/rag-evaluation-system/issues/15)、[#10](https://github.com/SakuraWang6/rag-evaluation-system/issues/10)、[#11](https://github.com/SakuraWang6/rag-evaluation-system/issues/11) | 分别验证执行与研究级披露。换主体、换报告版本，撤销或到期后重放旧链接、游标和请求 | 仅获执行权看不到结果，披露失效后无新增受限响应。`audit_logs` 只追加，含拒绝、例外和已交付记录，应用角色不能改删 |
| R12 · T12 · P1 | 3.4、5.7、7.5 · [#12](https://github.com/SakuraWang6/rag-evaluation-system/issues/12)、[#16](https://github.com/SakuraWang6/rag-evaluation-system/issues/16)、[#14](https://github.com/SakuraWang6/rag-evaluation-system/issues/14) | 从干净环境运行演示并独立复测性能，检查公开说明、命令和图表 | 无私有材料或真实密钥也能核验 10 道开发演示题。报告数字可追溯，演示与压测均未消耗封存额度 |

## 7.3 封存前的联调演练

**ST-024 只用合成数据与可计数的模拟上游。** 正常、故障、取消和撤销采用独立的模拟环境。禁止为了重复演练重置正式额度。

1. **入口隔离。** 先验证原单机模式可独立跑开发任务，检查离线迁移与恢复后托管和单机目录仍隔离。向合成文档、题目、Gold 及凭据植入不同识别串。用未获权身份检查单机目录、CLI、Python 直连、API、事件补发、历史页、导出、日志和指标。检查响应字段白名单与识别串，不能只看界面是否隐藏。撤销授权后重放相同请求，再核对接口与重新订阅的事件。Worker 的输入不得包含 Gold 或判分规则。
2. **对账。** 按 T05 批准后、启动前应有 2 个批次占位和 0 个 Job。正常结束应有 30 个 Job、30 个 Run 和 300 个已核验题次。无缓存且逐轮独立建库时，完整 `prepare` 上限为 60 次。预登记允许同轮 A/B 共用索引快照时，分别核对建库与挂载次数。两种路径均另计 60 次预热。每个 Run 恰有一份可核验原始结果。进度包含合规失败记录，不能直接当作答对题数。
3. **注入故障。** 串行执行到 204/300，第 205 次查询发出请求体后发生 `ReadTimeout`，或 Worker / Python 在查询中崩溃且无持久化有效回执。检查点转 `UNKNOWN`，Job 转 `NEEDS_REVIEW`。核对 204 个已验证、1 个待查和 95 个未发起。找回并核验原回执后才能据此推进进度，不能自动补发。另测授权有效时发布成功但通知丢失，只恢复索引。
4. **研究级两档披露。** 运行中及完成待批时均为 `SEALED_PROGRESS_ONLY`，只见汇总进度。审批者批准后，指定主体才进入 `DISCLOSED`，可读指定版本的分域报告并核查案例。用 F03-Q02 复算由 120 万元增至 150 万元的增幅 25%。仅在同次观测充分时确认 A 的上下文丢失。Gold、全文和下载不随披露开放。撤销披露后报告和案例均不可读。另测撤销执行授权时整批停止新分派。

### V0.1 跨模块验收

| 关联用例 | 操作 | 核验依据 |
| --- | --- | --- |
| T05 · 审批竞争 | 两名审批者对同一登记并发批准、驳回。分别让两种决定先提交，再用原幂等键重放 | 只有一条决定。胜方重放返回原决定，另一方收到 `409 DECISION_CONFLICT`。批准时额度完整占用，驳回时无占位且无法启动。另测余额不足只产生拒绝审计 |
| T04、T11 · 服务鉴权 | 以限定用途的 HMAC/Bearer 任务令牌逐项替换 `(job_id, plan_digest, lease_epoch)`，并测试跨用途和旧租约重放 | 均被拒绝且有审计。登记前解析和收尾生成报告无需虚构任务租约，也不能借此提问或披露 |
| T03、T06 · 索引复用 | 声明 A/B 共享，以相同 `(source_sha256, index_build_config_digest)` 挂载只读或隔离副本，再模拟同轮恢复和快照损坏 | 复用前重验 `index_artifact_digest`，在 `IngestionReceiptV2.details` 核对来源与摘要。匹配时不重建图谱，不匹配时阻止复用，不能证明一致则暂停严格对照 |
| T06、T07 · 未执行重试 | 模拟令牌桶等待或拒绝、可证未执行的 HTTP 429/502/503、发送前 `ConnectTimeout`，另测执行结果不明的 502 | 前者遵守 `Retry-After`，有界指数退避并加抖动。`llm_usage_ledger` 沿用 `call_id`、递增 `attempt_no`，不进入 `UNKNOWN` 或 `NEEDS_REVIEW`。后者按第 3 步暂停核查 |
| T09、T11 · 报告选版 | 生成报告甲并授权。追加裁决生成乙。用甲的授权分别请求甲、乙及未指定版本的报告，再单独批准乙并撤销甲 | 甲保持原裁决快照，甲的权限不能读乙，缺 `report_digest` 返回 422。撤销甲后甲不可读，乙仍可读。篡改乙的受控内容后停止交付，不自动降级到甲 |
| T06、T11 · 执行权失效 | 在原始结果发布后丢弃通知，随后撤销执行权或使其过期 | 拒绝旧回调，隔离待查并留存凭据与审计。不得续租、补推理、补发布或新增披露 |

**可选参考。** T03、T10 另用开发样本验证 D · Closed-Book。用同一生成模型回答，不检索文档，检索阶段为 `unsupported`，检索指标为 `UNAVAILABLE`，单列回答通过率。不改变 A/B 主比较族和 ST-024 计数。

### V0.2 扩展验收

- **T09、T11。** 按逐题、逐字段清单先仅开放汇总，再授权 F03-Q02 的证据。撤销该题后汇总仍可读。匿名复核仅凭临时别名访问获分配材料，不能还原组别。
- **T04、T11。** 交叉替换解析、执行、复核与报告、只读对账四类非对称签名短期凭证，越权与过期请求均被拒绝。
- **T06、T11。** 独立只读对账进程仅在证实失效前已完整发布时通知控制面幂等修复内部投影。只有暂存文件、无法证明先后或摘要冲突时保持隔离，不扩大执行和披露权限。

## 7.4 停止、隔离与恢复

| 触发点 | 停止范围 | 允许恢复的证据 |
| --- | --- | --- |
| 家族重叠、登记漂移、预算不足或授权已失效 | 阻止整批启动或后续分派，保留已发生的访问 | 保管员核验新清单，审批者核对有效登记及全部授权。发生暴露后不自动退额 |
| 在途结果不明、旧租约写入或回执冲突 | 暂停受影响的任务，隔离冲突结果 | 核验原回执，或证明未发出后按原授权调度。无法判断时依登记规则终止或标记缺失 |
| 权限或审计不可用、发现泄露、恢复备份可能遗漏曝光 | 暂停相关受限读写、执行和披露，冻结有风险的额度池 | 运维和审批者对账，查明暴露范围并复验 T05、T11。留出独立性受损时取消确认性资格 |
| 结果摘要损坏、计划绑定错误 | 隔离受影响的结果、派生对比与导出 | 找回可核验的原始结果，再重建索引。无法恢复则保留故障证据，禁止用缓存替代 |

**证据不足与系统故障分开处理。** 样本不足、两域方向相反、未观察到提升，均可通过产品验收。若报告隐去缺失项或超出证据断言效果，则 T10 失败。

## 7.5 工作包和签收顺序

| 顺序 | 负责人及前置条件 | 签收结果 |
| --- | --- | --- |
| 1 · 开发联调 | 保管员推进 [#5](https://github.com/SakuraWang6/rag-evaluation-system/issues/5)，适配器负责人推进 [#3](https://github.com/SakuraWang6/rag-evaluation-system/issues/3)、[#4](https://github.com/SakuraWang6/rag-evaluation-system/issues/4)。后端并行完成 [#8](https://github.com/SakuraWang6/rag-evaluation-system/issues/8) 再做 [#9](https://github.com/SakuraWang6/rag-evaluation-system/issues/9) | T01–T04、T06、T07 在开发环境可复现。空库、升级、备份恢复和单机兼容有记录 |
| 2 · 模拟封存 | [#5](https://github.com/SakuraWang6/rag-evaluation-system/issues/5)、[#9](https://github.com/SakuraWang6/rag-evaluation-system/issues/9) 完成后接入 [#15](https://github.com/SakuraWang6/rag-evaluation-system/issues/15)。评测负责人组织全套 P0 演练，按 [#13](https://github.com/SakuraWang6/rag-evaluation-system/issues/13) 的分析方案复算合成结果 | P0 全部通过，访问隔离覆盖所有开放渠道。首次真实材料入库前先验证存储隔离和保管权限 |
| 3 · 正式研究 | [#13](https://github.com/SakuraWang6/rag-evaluation-system/issues/13) 的前置为 [#3](https://github.com/SakuraWang6/rag-evaluation-system/issues/3)、[#4](https://github.com/SakuraWang6/rag-evaluation-system/issues/4)、[#5](https://github.com/SakuraWang6/rag-evaluation-system/issues/5)、[#15](https://github.com/SakuraWang6/rag-evaluation-system/issues/15)。负责人完成需求第 7 节的来源、统计、审批、保留及成本决策 | 审批者核对证据及两域有效授权后方可正式执行。缺一项继续封存。无须等待完整界面和演示栈 |
| 4 · 体验与交付 | [#9](https://github.com/SakuraWang6/rag-evaluation-system/issues/9) 后开展 [#10](https://github.com/SakuraWang6/rag-evaluation-system/issues/10)，与 [#15](https://github.com/SakuraWang6/rag-evaluation-system/issues/15) 汇合至 [#11](https://github.com/SakuraWang6/rag-evaluation-system/issues/11)。结合 [#4](https://github.com/SakuraWang6/rag-evaluation-system/issues/4)、[#5](https://github.com/SakuraWang6/rag-evaluation-system/issues/5) 完成 [#12](https://github.com/SakuraWang6/rag-evaluation-system/issues/12)，再做 [#16](https://github.com/SakuraWang6/rag-evaluation-system/issues/16)。[#14](https://github.com/SakuraWang6/rag-evaluation-system/issues/14) 汇总研究和工程报告 | T08、T12 通过，新入口复验 T11。文档只记录可重现命令和实测结果，未完成研究标为待验证 |

压测仅用固定硬件、开发集与模拟上游。对照串行与限并发、冷与热缓存，记录排队、吞吐、延迟分位数、资源用量及中断恢复时间。注入可证未执行的 429 和结果不明的 504，分别核对退避与待查状态，检查熔断和重复调用。保留环境版本、重复次数、脱敏测量与汇总步骤。性能目标在基线测量后确定，未确认前不承诺提速幅度。
