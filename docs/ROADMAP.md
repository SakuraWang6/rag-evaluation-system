# 两周计划 · 用独立文档检验 RAG 改进

评审材料　[独立产品需求文档](requirements/PRD.md) · [技术设计总览](design/README.md) · [前端设计稿](design/studio.pdf)

**本轮要检验的问题**

在相同模型、检索配置和上下文预算下，Protected Text + KG 相比同版本 LightRAG 的 Native Mix，能否在未用于调参的论文和财报上提高回答通过率？如果分数发生变化，能否从同一次查询的观测中找到证据？

[历史实验](../adapters/lightrag/docs/historical-experiments.md)在一份已知文档的 42 道可回答题上，两种回答模型分别多通过 3 题（+7.14 个百分点）。这是经过事后 Gold 清理的离线结果，四项比较经 Holm 校正后的 p 值均为 1。它提供了待检验的假设。后续报告应将开发回归、留出验证和后端性能分开。

本文保留原排期和验收标准。2026-12-24 已复验[合成托管演示](../demo/README.md)、[公开开发预览](research/PUBLIC_DEV.md)和[后端压测](../benchmarks/README.md)。[两域留出验证](research/HOLDOUT.md)等待原报告映射和独立授权，保持封存。可运行能力见[项目首页](../README.md)，各项进度见 [GitHub Issues](https://github.com/SakuraWang6/rag-evaluation-system/issues)。

## 2026-12-23 历史变更复审

复审范围为 `4727497..49bdeba` 的 22 笔提交，涉及 369 个文件。按数据进入平台、任务获准、结果发布和研究结论生成的顺序复查。规划、开发、回归测试与独立复审分工进行。以下是影响现有使用者的变更和复验依据。

| 复查入口 | 旧实现的风险 | 本轮处理与验收依据 |
| --- | --- | --- |
| `fac9129`、`c2329bb`、`79bd9e0`、`49bdeba` | 排除记录或未入选材料仍可连接不同家族。数值有相同数字时，金额、比例、每股数和界限可能混淆 | #18、#19、#20、#34。建集、重验和托管准入核对历次导入证据。公开投影绑定来源、题目、答案和证据。检查[家族历史](../platform/tests/rag_eval_platform/test_suite_history.py)、[量纲与证据](../platform/tests/rag_eval_platform/test_amount_witnesses.py)和[公开开发预览](research/PUBLIC_DEV.md) |
| `737324c`、`edfdd55`、`b6b81d4`、`f53d401`、`87ead14`、`beea0c8` | 缺省嵌入维度或配置字段可能改变模型绑定和运行身份。原始注册或更改查询参数能绕过目标能力检查 | 固定向量维度与完整 Worker 配置。内置适配器须使用[版本化连接](../platform/docs/QUICK_START.md#选择一个-worker)。[预检、实验创建和入队](../platform/tests/rag_eval_platform/test_system_routing_and_readiness.py)核对最终策略。恢复后及发送前核验路由。用[原生 A/B/C/D](../control-plane/src/test/java/io/rageval/controlplane/NativeLightRagGatewayIT.java)核对原文保护、共享索引、网关转发、计量和异常回执 |
| `0d4a515`、`21f628f`、`e0e8d42` | 计划直接绑死在套件上，重新冻结会冲突。仅凭域名无法判断是否有足够多的独立文档 | #21、#35。保留套件与额度池，按整批计划追加并独立审批。授权前按来源和家族检查下限。审批页直接读取执行计划的候选数、最终上下文条数和 token 上限。校验[批次行为](../control-plane/src/test/java/io/rageval/controlplane/SuiteBatchTest.java)和[数据库升级](../control-plane/src/test/java/io/rageval/controlplane/jobs/RegistrationMigrationTest.java) |
| `cc40372`、`b1287fe`、`deed586`、`e774d5f` | 浮点误差、参考组缺失和小样本偏态可能改变结论。待复核任务结束后界面可能停留在旧状态 | #27、#31、#33、#36、#37。主对照按域判断资格，保留全局完整性门槛。分别检查[严格比较](../platform/tests/rag_eval_platform/test_comparison.py)、[统计校准](research/HOLDOUT.md#合成校准与功效限制)、[双角色核对和进度恢复](../webui/README.md)、[只读诊断](../diagnosis/README.md) |
| `da748b6`、`ba7a596`、`8165d29`、`0ac174f`、`4c243db` | 投影身份变化使旧演示样本、压测记录和文档失去对应关系 | 用[同一份样本摘要](../demo/fixtures.json)绑定演示、测量与发布示例。独立复验构建、演示、压测和文档 |

**额外发现的准入问题**　旧版只检查已保存的连接。草稿把 `naive` 改为 `mix`、高级实验换掉直连地址，或用 `register-system` 注册内置工厂，都可能避开实际能力检查。现将内置 Worker 绑定到版本化配置，创建和入队核对最终参数、服务地址与计划。目标要求变化时重新探测，不发送文档。旧内置注册不能启动，独立自定义 Worker 仍可[正常注册](../platform/tests/rag_eval_platform/test_cli_system_registration.py)。

**升级边界**　先停止接收新任务，用原版本处理完在途任务，再停机升级。新任务只接受当前投影、套件、计划和模型配置。缺少来源或未冻结的旧记录不能补默认值继续执行。保留历史证据、原判分、已用额度和接触记录。新研究需要重新冻结和审批。操作见[单机数据目录](../platform/docs/QUICK_START.md#数据目录与升级)和[控制面升级](../control-plane/README.md)。

**历史资料**　[旧版基准蓝图和协议](../platform/src/rag_eval/resources/benchmark-v0/)内有 15 处指向旧工作站的失效链接。[旧版组合基准](../platform/src/rag_eval/datasets/portfolio.py)对这两份文件本身和两个 CSV 计算摘要，不会读取链接目标。本次保留原文件以便复核历史，当前编制请使用[编制规范](../platform/docs/BENCHMARK_AUTHORING.md)。

## 2026-12-24 第三轮复审

本轮从 `39035e1` 复现 11 个问题，分开执行规划、开发、回归测试和独立复核。回看 `49bdeba..39035e1` 的七笔提交，重点核对了以下流程。

- 从 `2e04ee3` 的来源与判分规则追到实际发布的 Gold 和初始裁决。重新导入时要核对原套件发布后出现的关联证据。
- 从 `5af4dae`、`1adb9d9` 和 `46e164a` 的计划与配置追到执行回执。配置不同但发出的模型请求相同时，不能据此判胜。
- 从 `adb9fd8` 和 `4ea56f4` 的统计与界面追到获批报告。新研究按可回答题冻结主指标分母。历史报告按自己的版本和摘要核验，证据不足时不补推结论。
- 复验 `39035e1` 的合成样本锁定流程。投影版本变化后，同步更新演示、压测和发布示例中的套件摘要。

| 问题 | 已验证的行为 | 复验入口 |
| --- | --- | --- |
| #18 | 空导入、损坏原件和事后发现的同源证据可以隔离已登记家族。撤销误关联后恢复资格，不改历史或额度。跨域分批时每一批都核验所有套件 | [晚到关联](../platform/tests/rag_eval_platform/test_excluded_family_links.py) · [整批拒收](../platform/tests/rag_eval_platform/test_question_batch_integrity.py) · [跨批复验](../platform/tests/rag_eval_platform/test_batch_membership.py) |
| #19、#20、#34、#40、#43 | 导入和判分核对金额、量级、分母、方向、业务指标、百分点、基点及计数对象。拒答须针对题目，请求失败不计成功。版本和算例已同步 | [财报投影](../platform/tests/rag_eval_platform/test_financial_projection.py) · [判分语义](../platform/tests/rag_eval_platform/test_financial_semantics.py) · [拒答和题目范围](../platform/tests/rag_eval_platform/test_answer_scope.py) · [评分规则](design/02-evaluation.md) |
| #38 | 比对冻结请求和逐题实际策略。两组相同、缺失或调换均不能严格判胜 | [执行回执](../platform/tests/rag_eval_platform/test_observed_policy.py)、[实际请求与默认值](../platform/tests/rag_eval_platform/test_policy_value_types.py) |
| #35、#42 | 授权前只统计含可答题的主指标家族。报告区分拒答、不适用、缺失和未观测，另列可观测题次中的完整、部分、全缺证据 | [托管报告](../platform/tests/rag_eval_platform/test_managed_reports.py) |
| #39、#41 | 发起人能区分审批决定和任务状态。审批通过后须显式启动。大批量准入、报告冻结和交付按授权分步复验 | [审批状态](../control-plane/src/test/java/io/rageval/controlplane/OwnerApprovalTest.java) · [容量边界](research/HOLDOUT.md#规模核验的边界) |

## 2026-12-24 第四轮复审

本轮从 `f3b4606` 回看 7 个重开问题和 9 个新问题。规划、修复、测试和独立复核分别进行。复验从原始反例出发，增加并发提交、重启回读、不同裁决顺序和正常对照。历史材料仍可核查，新的严格结论必须满足当前协议。

| 问题 | 复验结果 | 复验入口 |
| --- | --- | --- |
| #18 | 补报已封存家族的接触会阻断复验、新旧计划和严格比较。误关联逐条裁决，保留独立来源、有效别名及原池。恢复时交叉核对登记库、校验记录和已有发布。整套一致回滚仍需独立审计 | [接触与计划](../platform/tests/rag_eval_platform/test_family_isolation.py) · [交叉别名](../platform/tests/rag_eval_platform/test_exposure_paths.py) · [恢复](../platform/tests/rag_eval_platform/test_registry_restore.py) |
| #19、#20、#34、#46 | 导入、手工发布和判分核对指标全称、计数对象、币种和量级。经营费用与非经营费用分开，人民币不退化为无单位文本，等价金额别名不扩大数值容差 | [财报发布](../platform/tests/rag_eval_platform/test_financial_release_claims.py) · [数值判断](../platform/tests/rag_eval_platform/test_numeric_judgments.py) |
| #40、#45、#49 | 按提问对象判断拒答，核对引文之后是否有更正或相反主张。来源行本身不能答题。向量点积与叉积分别判定 | [答案与引文](../platform/tests/rag_eval_platform/test_answer_claims.py) · [判分说明](design/02-evaluation.md) |
| #38 | 对照预登记与每道题的实测请求，逐项验证 Hybrid 的固定配置。处理因素缺失、恒定或未生效均不能判胜。策略冲突保留原回答，报告区分无效配对与仅缺检索观测 | [执行证据](../platform/tests/rag_eval_platform/test_strict_execution.py) · [托管资格](../platform/tests/rag_eval_platform/test_managed_qualification.py) |
| #47、#48 | 同题并发写入获得独立修订号。人工裁决优先，迟到的冲突模型写入返回 409。执行失败、截断和无可见回答的题次不能靠复核改成成功，历史原件不变 | [并发写入](../platform/tests/rag_eval_platform/test_review_concurrency.py) · [复核资格](../platform/tests/rag_eval_platform/test_review_eligibility.py) |
| #41、#52 | 预览、进度和启动都检查已冻结方案。披露读取失败时先隐藏内容，短暂故障后自动重查权限。相同摘要下的不同授权分别处理 | [启动冲突](../control-plane/src/test/java/io/rageval/controlplane/ProgressStreamTest.java) · [披露恢复](../webui/src/managed/access.test.ts) |
| #50、#51 | 10 个同键审批请求等待核验时，三次进度请求均返回 200。取消 3,600 个排队作业的研究级聚合从 7,201 次降到 2 次，三次取消耗时中位数从 23,939 毫秒降到 244 毫秒 | [测量环境、原始读数与复跑方法](research/CONTROL_PLANE.md) |
| #53 | 每域 6,000 篇、每篇一题、两组对照和 100,000 次重采样同时达到边界。冻结后逐域读回配对，验证摘要、重新授权、凭证重放与撤销。超限输入在计算前拒绝 | [容量边界](research/HOLDOUT.md#规模核验的边界) · [报告传输](../control-plane/src/test/java/io/rageval/controlplane/jobs/ReportTransportTest.java) |

## 2026-12-24 第五轮复审

从 `d664c50` 复核 5 个重开问题、13 个新增问题和 1 项产品决策。按来源、执行、复核和报告分组，规划、修复、反例验证与发布复查分别进行。以下检查使用合成案例。公开开发划分仅作[导入预览](research/PUBLIC_DEV.md)，#13 继续封存。

| 问题 | 验收口径 | 复验入口 |
| --- | --- | --- |
| #18 | 删除共享附录、改写分段或改套件名都不能消除已接触原件的身份。重复补报保留同一待审集合。误关联按来源解除，新增接触继续登记 | [原件与摘录](../platform/tests/rag_eval_platform/test_contact_identity.py) · [历史与重启](../platform/tests/rag_eval_platform/test_suite_history.py) |
| #20、#54、#55 | 按选中行、列和表级声明判断金额例外与计数量级。有冲突的题保留来源位置并隔离。整批先校验，再写账本和可读目录。校验失败后可纠正重试，已有版本不变 | [单位与计数](../platform/tests/rag_eval_platform/test_source_dimensions.py) · [发布顺序与故障](../platform/tests/rag_eval_platform/test_public_batch.py) |
| #56 | 制题、编辑、批准和冻结核对规范答案及可独立得分的别名。旧的通过记录不能放行泄露答案的题干，正常的日期、单位和短数字重合有对照 | [题干泄露](../platform/tests/rag_eval_platform/test_answer_disclosure.py) · [正式修订与重新复核](../platform/tests/rag_eval_platform/test_formal_reassessment.py) |
| #19、#40、#57、#58 | 区分总额与部门金额。礼貌前缀和纯引用不改变明确陈述。分类标签按题意与拒答区分。公式保留分组，`x_{12}` 与 `x_12` 不自动互认 | [发布到判分](../platform/tests/rag_eval_platform/test_financial_release_claims.py) · [语境](../platform/tests/rag_eval_platform/test_claim_context.py) · [公式](../platform/tests/rag_eval_platform/test_formula_groups.py) |
| #38 | 两组各自核对预登记采样参数、实际请求与持久化回执。同时偏离或同时缺少证据也不能取得严格对照资格 | [冻结与实测](../platform/tests/rag_eval_platform/test_generation_receipts.py) · [托管复验](../platform/tests/rag_eval_platform/test_managed_qualification.py) |
| #59、#60、#61 | 每个运行的正确性和支持度分别协调。重复提交只读回当前批次。异常响应逐题记录，失败或取消后显式指定原批次重试。执行者退出后不自动重发结果未知的调用。复核目标地址在入队和发送前分别检查 | [多进程与恢复](../platform/tests/rag_eval_platform/test_semantic_batches.py) · [请求与目的地](../platform/tests/rag_eval_platform/test_review_transport.py) · [接口约定](../platform/docs/QUICK_START.md#回答复核) |
| #62 | 等待模型期间切换运行、题目或轮次，旧响应不能覆盖当前选择。索引、详情和汇总反映同一有效裁决，原始规则初裁单列 | [进度接口](../platform/tests/rag_eval_platform/test_review_progress.py) · [页面同步](../webui/src/artifacts/ReviewSync.test.tsx) |
| #63、#64、#65 | 慢复验时同键等待不占用数据库连接。先检查授权，提交前再次核对。撤权按研究和清理轮次聚合，1,440 个排队作业的聚合由 2,880 次降至 15 次 | [占用、审计和撤权实测](research/CONTROL_PLANE.md#慢复验时的套件创建登记和启动) · [审批与启动](../control-plane/src/test/java/io/rageval/controlplane/StudyLifecycleTest.java) |
| #66 | 首次和复用目录各运行两组演示，按每个运行的实际修订号校验套件及结果。演示和压测使用同一份[清单](../demo/fixtures.json) | [快速入门](../platform/docs/QUICK_START.md#先跑十道开发演示题) · [发布示例](../ci/tests/test_published_examples.py) |
| #67 | `42 ms` 回答完整但本次最终上下文缺失时，可以复核正确性。人工和模型都不能判定支持度。缺失、截断和空上下文按原因计入覆盖统计，历史不合格裁决仅供审计 | [资格与分母](design/02-evaluation.md#回答支持度的裁决依据) · [单题与汇总](../platform/tests/rag_eval_platform/test_support_eligibility.py) · [托管报告核对](../control-plane/src/test/java/io/rageval/controlplane/jobs/ReportTransportTest.java) |

## 2026-12-25 第六轮复审

以 `683a419` 为基线复现 #68 至 #86，分别执行规划、测试、开发和独立复核。接口与数据切换见 [ADR 0006](decisions/0006-evaluation-integrity.md)，[验收记录](audit/REVIEW_68_86.md)列出逐项证据、性能代价和复测命令。

| 问题 | 已验证的行为 | 入口 |
| --- | --- | --- |
| #68、#69、#71、#75、#77、#80 | 发现、修订、独立审批和发布使用当前版本。中断后按已选清单恢复。远程错误保留来源，读取不会撤销归档 | [制题与发布](../platform/docs/BENCHMARK_AUTHORING.md#confirm-the-selected-questions) |
| #70、#73、#74、#78 | 区分未观测和真实缺失。统一排名前缀、区间并集、回答停止证据与可复核范围 | [评分协议](design/02-evaluation.md#24-分开判定回答证据与归因--r09) |
| #72、#76、#79、#83 | 预览绑定入队版本，取消和重启按原件对账。单机断连不清空表单。托管交接和停止分别退避 | [本地接口](design/05-interfaces.md#单机工作台) · [托管恢复](../control-plane/README.md) |
| #81、#82 | 批量质评复用输入并复核改版，稀疏表映射与收据逐项对照，历史按页加载，每次请求重验原件 | [测量与限制](audit/REVIEW_68_86.md#optimization) |
| #84、#85、#86 | 四类 Worker 独立安装与导入，构建入口核对上下文。必过汇总包含 JDK 21、控制面集成、普通及托管 WebUI | [工作流](../.github/workflows/required.yml) · [镜像入口](../scripts/build-adapters) |

#13 保持封存。财报原报告家族映射和独立授权仍待落实。这里的工程验收不支持任何真实留出上的质量结论。

## 2026-12-24 开发验收记录

以下结果来自本地开发验收。公开开发数据只进行转换和复验。执行、故障注入与披露测试使用合成材料。各行有交叉覆盖，不能相加作为独立用例总数。

| 复验范围 | 本次结果 | 复现入口 |
| --- | --- | --- |
| 数据、判分与计划 | Python 3.11.15 平台 2,789 项通过，38 份 Schema 一致。CI 新增 81 项指定用例，保留原先的 262 项和 12 项 CI 专用用例。启用 `typed-answer` 1.9、`formal-dataset-validator/2.2`、`public-docx-projection/6` 和 `benchmark-suite/2`。已冻结的实验和判分保留原记录 | [判分规则](../platform/docs/BENCHMARK_AUTHORING.md#reserve-families-before-development) · [单机升级](../platform/docs/QUICK_START.md#数据目录与升级) · [基线配置](../ci/known-baseline.yaml) |
| 适配器及网关 | 5 组适配器测试共 248 项通过。原生 LightRAG、Hybrid 和 Closed-Book 经 Java 网关对账。本轮使用模拟上游。`beea0c8` 中另有本机 BGE-M3 1024 维嵌入验收 | [网关与原生 Worker](../control-plane/README.md#本地验证) · [嵌入验收](../control-plane/README.md#本机-bge-m3-集成验收) |
| 调度、审批和披露 | Java 21 启用最大报告场景后共 421 项通过，无跳过，含原生集成、恢复、SSE、ST-024、大批量披露和账本核对。合成研究有 30 个运行、300 个题次。可选 MCP 桥接另有 10 项通过 | [从空目录准入](../control-plane/README.md#从空目录准入) · [只读诊断](../diagnosis/README.md#本地验收) |
| 报告与 WebUI | Node 24.12.0 和 24.22.1 各通过 349 项测试与两种构建。在浏览器连接独立 API 和模拟复核服务，核对批次完成前后的索引、详情、汇总、应用内刷新及整页重载。另用缺少上下文的 `42 ms` 合成回答核对支持度禁用和正确性可复核 | [WebUI](../webui/README.md) · [分域推断与归因](research/HOLDOUT.md#报告怎样产生) |
| 演示与性能 | 干净副本中 10 题完成、2 份原件核验通过、22 次模拟调用。Redis 停止时就绪检查失败，重启重放未重复调用。两个独立压测项目的冷缓存并发提速分别为 2.312 倍和 2.915 倍，6 次中断均无已完成题次重放 | [Compose 验收](../demo/README.md#本地验收) · [耗时与故障恢复](../benchmarks/README.md#复现) |

**原生验收范围**　LightRAG 的包版本同为 1.5.7，能力取决于源码。此次使用本机目标 `27c656d4` 的 169 个 Python 文件，按[适配器方法](../adapters/lightrag/README.md#本地开发与同索引对照)核对源码摘要 `sha256:bb267436f9343fb6733dca4f0dff4516111874c2ef6cecda697dbf15ba4ad00e`。在 1,024 和 1,536 维模拟嵌入下分别验证同一套件。A/B/C 与 A/B/C/D 分别转发 38 次和 40 次。本次 1,024 维验收中，A/B/C 和 A/B/C/D 分别记录 44 行和 46 行账本。1,536 维分别记录 44 行和 42 行。多出的行记录的是本地并发限制，按相同调用标识核对，未额外转发。账本行数会随调度变化。现有[镜像锁](../ci/worker-runtime-lock.yaml)的 `6eff0064` 只覆盖 `naive` 模式，不能用于原生 Mix 研究。

另在隔离的原生 Worker 环境运行[单机开发对照](../adapters/lightrag/tests/managed_development.py)，7 项通过。12 份计划全部绑定 `lightrag@1.1.0`，覆盖 `naive`、四种图谱模式、1,120 token 的 Mix 预算和首题完成后中断恢复。60 个完成题次各有一次原生查询，推理端点为随机回环端口上的模拟服务。

Python 3.12.12 合跑平台与适配器，3,037 项全部通过。15 组参数共 6,000 批[统计校准](research/inference-calibration.json)逐字节复现。CI 工具和发布示例 37 项通过，演示和压测另有 5 项、6 项离线检查通过。用 uv 0.9.18 独立构建了平台和四个适配器的源码包与 wheel。分别在空环境中核验依赖、命令行、资源及各 Worker 的工厂加载和包隔离。Ruff 对比仓库基线，原有问题从 144 个降至 133 个，无新增。托管版主包 466.33 kB，单机版主包 630.44 kB，构建时提示超过 500 kB，Python 测试仍有 Starlette 引用旧版 AnyIO 别名的弃用警告。

[候选镜像](../ci/workers/Dockerfile.candidate)在离线替换项目 wheel 后，按两个安装包的声明重新解析依赖。首次检查发现 LightRAG 基础镜像缺少当时新增的 `filelock`，常规启动没有导入该模块。复核账本改用标准库 SQLite 逐条协调写入。写入进程在原子替换前或替换后退出，新进程都按已落盘的修订号接续。两个锁定的 ARM 镜像重新验证了模块导入和依赖解析，LightRAG 1.5.7 和 RAG-Anything 1.3.1 均通过[无模型生命周期检查](../ci/run_worker_smoke.py)。

另对整个环境运行 `pip check`。LightRAG 通过。RAG-Anything 的锁定镜像和候选镜像均报告 `nvidia-cusparselt-cu13 0.8.1` 不支持当前 Linux ARM 平台。已核对 CPU 张量运算，未验证 GPU 或真实模型推理。

在仓库根目录按[控制面](../control-plane/README.md#本地验证)准备全套开发依赖后，可按下列顺序复验。Java 集成命令额外需要独立 LightRAG Worker、分词器缓存和[诊断测试环境](../diagnosis/README.md#本地验收)。常规演示无需这些可选依赖。

```bash
.venv/bin/python -m pytest -q platform/tests adapters
(cd diagnosis && .venv/bin/python -m unittest -v test_bridge)
python3 -m unittest discover -s demo
python3 -m unittest discover -s benchmarks
uv run --no-project --python 3.11.15 --with pytest==9.1.1 --with pyyaml==6.0.3 pytest -q ci/tests
bash ci/package_smoke.sh
(cd webui && npm ci && npm test && npm run build && npm run build:managed)
python3 demo/acceptance.py
./mvnw -f control-plane/pom.xml clean test -Drageval.it.diagnosis=true -Drageval.it.embedding1024=true -Drageval.it.maxReport=true -Dtest='*Test,NativeLightRagGatewayIT,StudyCapacityIT,StudyMeteringCapacityIT,StudyCancellationIT'
./mvnw -f control-plane/pom.xml test -Dtest=NativeLightRagGatewayIT
.venv/bin/python platform/scripts/calibrate_inference.py --check docs/research/inference-calibration.json
```

[正式研究](research/HOLDOUT.md)仍待保管员核验财报身份、独立授权及冻结研究参数。上述验收无法估计两域回答通过率的变化，也没有测量真实生成模型的费用。

## V0.1 两周 MVP 交付边界

**治理必交项（P0）**　[访问治理 #15](https://github.com/SakuraWang6/rag-evaluation-system/issues/15) 和[结果展示 #11](https://github.com/SakuraWang6/rag-evaluation-system/issues/11) 共用以下规则。完整界面可分期交付，已开放入口必须通过[封存演练](design/07-acceptance.md)。

- 本地演练和托管入口通过轻量认证会话或受信身份头识别保管员 `custodian`、研究者 `researcher`、审批者 `approver`。严禁自批。真实封存材料仅限托管环境。
- `experiment_registrations` 固定不可变登记。审批事务按序锁定 `holdout_pools` 行，以 `sealed_test_grants` 和 `grant_arms` 分配批次与配置额度。允许、拒绝、恢复和撤销均写入只追加的 `audit_logs`。
- 内部任务用限定用途的 HMAC/Bearer 令牌，绑定 `(job_id, plan_digest, lease_epoch)`。研究按两档披露。执行中及待批时仅见汇总进度（`SEALED_PROGRESS_ONLY`），全批核验并另获披露批准后才可读分域报告、核查获准案例（`DISCLOSED`）。

**V0.2 · 治理扩展**　[接口蓝图](design/05-interfaces.md)保留逐案例、逐字段的披露清单、匿名复核临时别名路由、四类非对称签名短期令牌及撤权后独立只读对账服务。两周内先阻断失效权限，隔离待查结果并保留审计。

## 两条主线如何汇合

| 阶段 | 工作范围 | 完成标志 |
| --- | --- | --- |
| 1 · 数据 | [#5](https://github.com/SakuraWang6/rag-evaluation-system/issues/5) 导入 [QASPER](https://huggingface.co/datasets/allenai/qasper) 和 [TAT-QA](https://nextplusplus.github.io/TAT-QA/)，按原始文档分组 | 可重建的分区清单、一文档一份 Release、开发演示集和隔离检查 |
| 2 · 被测系统 | [#4](https://github.com/SakuraWang6/rag-evaluation-system/issues/4) 纯文本 Hybrid 与可选闭卷参考，[#3](https://github.com/SakuraWang6/rag-evaluation-system/issues/3) LightRAG 模式与目标版本核验 | A/B/C 在开发数据上跑通，同题同预算，可核验来源和版本 |
| 3 · Java 控制面 | [#8](https://github.com/SakuraWang6/rag-evaluation-system/issues/8) 模型网关 → [#9](https://github.com/SakuraWang6/rag-evaluation-system/issues/9) 任务调度与断点恢复 → [#15](https://github.com/SakuraWang6/rag-evaluation-system/issues/15) 访问治理、[#10](https://github.com/SakuraWang6/rag-evaluation-system/issues/10) 进度流 | 并发提交、进程中断、越权访问和重连测试通过，保留 Python 评分与发布权 |
| 4 · 独立验证 | [#13](https://github.com/SakuraWang6/rag-evaluation-system/issues/13) 两个领域分别做配对比较，[#11](https://github.com/SakuraWang6/rag-evaluation-system/issues/11) 展示进度、依据和成本 | 按登记方案给出结论及局限。验证可独立于界面交付 |
| 5 · 交付 | [#12](https://github.com/SakuraWang6/rag-evaluation-system/issues/12) Docker 演示 → [#16](https://github.com/SakuraWang6/rag-evaluation-system/issues/16) 开发集压测 → [#14](https://github.com/SakuraWang6/rag-evaluation-system/issues/14) README 和架构决策 | 新环境可以复现演示、性能数字与公开报告，封存材料不会随交付分发 |

### 建议排期

两周按十个工作日安排，数据和工程可以并行。优先交付可验证的最小流程，时间不足时顺延正式验证和展示工作。

| 时间 | 评测与数据 | 控制面与交付 |
| --- | --- | --- |
| 第 1–2 天 | 核对源版本、使用条件、可用标注和文档标识。先用合成样本验证导入 | 定义 Java 与 Python 的调用和权限边界，打通网关与模拟上游 |
| 第 3–5 天 | 冻结分组、转换和排除规则。在开发集验证 Hybrid、Native Mix 和候选版本 | 落地任务幂等、并发上限和断点校验，注入一次中断 |
| 第 6–7 天 | 用开发数据演练从登记到报告的全过程，核对指标、模型与预算 | 用模拟封存套件验证审批、并发扣额、重试、审计、SSE 断线续传及脱敏 |
| 第 8–9 天 | 仅在下列条件通过后执行登记批次，逐域分析。未达标则记录阻塞并保持封存 | 完成只读结果展示、Docker 演示及开发集压测，可与验证并行 |
| 第 10 天 | 复核结论边界，记录未完成项和下一次所需的新留出材料 | 复现公开命令、交叉检查报告与审计摘要，更新 README 和架构决策 |

## 何时允许正式验证

由数据保管者和评测负责人分别核对。[#13](https://github.com/SakuraWang6/rag-evaluation-system/issues/13) 的执行依赖 [#3](https://github.com/SakuraWang6/rag-evaluation-system/issues/3)、[#4](https://github.com/SakuraWang6/rag-evaluation-system/issues/4)、[#5](https://github.com/SakuraWang6/rag-evaluation-system/issues/5) 和 [#15](https://github.com/SakuraWang6/rag-evaluation-system/issues/15)，不依赖页面、Docker 演示或压测。

1. **文档没有交叉。** 本轮只用 S2A2G2 做策略调参和内部回归，独立的公开开发材料仅用于接口验证、演示与压测。相同论文、同一财报的多个片段、修订版及近重复内容必须同组。无法还原原报告分组时，隔离相关条目或明确降级为上下文级探索。不可把按题随机切分称为文档留出。
2. **输入和答案可追溯。** 现有正式运行一次使用一份 DOCX。转换时保留原段落、表格单元格、数值单位及证据对照，记录损失和拒收原因。套件清单将多个 Release 组合起来。若官方测试划分缺少可核验的答案，先从未参与调参的有标注材料中划出内部留出集，公开说明区别。仅发布允许分发的代码、演示和摘要。
3. **比较对象已冻结。** 在目标 RAG 仓库完成策略实现并提交，适配器调用实际版本。主比较仅改变上下文策略。A/B 可预登记共用[已核验的索引快照](design/02-evaluation.md)。若实现还改变检索或索引，报告完整配置差异并限制归因。冻结提交或镜像摘要、模型、提示、分词器、索引构建参数、预算、题目范围、种子和重复次数。
4. **结论规则先于结果。** 预登记两个领域各自的主比较、回答评分规则与通过判据、最小实用提升、证据可观测率下限、缺失与失败处理、文档数要求和多重比较规则。回答通过率单独评分，不能用七项检索指标替代。按题配对，先汇总同题重复，再按文档和领域报告。使用独立的文档级分析方案估计不确定性。现有 [AnalysisContract](../platform/src/rag_eval/contracts/research.py) 以题为单位，不能直接推断跨文档效果。
5. **封存路径已经受控。** 每个领域的封存套件默认仅授权一个登记批次，覆盖清单内所有文档、配置和重复。并发申请、改名重提或恢复任务均不得增加机会。中断后已暴露的材料不退额度。受控执行期间只给开发者汇总进度，限制 API、CLI、日志、缓存、结果和导出。保留授权、拒绝、恢复、揭盲和例外记录。

若资格或预算检查失败，停止正式执行。已经查看结果再修改策略的复测归入探索，下一次确认性评测需使用独立留出材料。公开数据上的封存仅约束本次开发流程，不能排除预训练接触。

## 报告怎样回答问题

- **逐域报告。** 逐份文档列出样本量、可比较比例、胜负持平、回答通过率差和不确定性，再汇总领域。分开报告改善、退化、未达到阈值和证据不足。数据量不支持推断时保留描述性结果。
- **参考组单列。** 除 C · Hybrid 外，可预登记轻量的 D · Closed-Book 适配器。只向同一生成模型提问，不检索文档。检索阶段标为 `unsupported`，检索指标为 `UNAVAILABLE`。按域报告闭卷回答通过率，估计 QASPER、TAT-QA 上可能的预训练记忆影响，不能据此判定记忆来源。C、D 均不进入两域 A/B 主检验的多重比较校正。
- **解释变化。** 对照同次查询的候选、排序和最终上下文，检查充分证据在哪一步丢失。缺少可核验映射时标为不可用，并给出分母。某领域未复现时，不能据此断定某种文档结构是原因。
- **留存依据。** 关联登记摘要、实际执行版本、Run ID、Artifact 摘要与审计记录。获得披露许可后再展示案例。后端并发、缓存和故障恢复单独在开发集测量。

## 本轮边界

- 平台维护基准、调度、核验和报告。目标系统的算法改动留在各自仓库。沿用手动 API、CLI 和 WebUI 入口，保留已有仓库自检，不新增目标仓库监听、CI/CD 触发评测或发布门禁。
- [#6](https://github.com/SakuraWang6/rag-evaluation-system/issues/6) 多步轨迹契约、[#7](https://github.com/SakuraWang6/rag-evaluation-system/issues/7) Agentic RAG Worker 本轮关闭。自动改进、自动提 PR 不纳入平台。
- [#17](https://github.com/SakuraWang6/rag-evaluation-system/issues/17) [只读诊断与可选 MCP](../diagnosis/README.md) 已在合成研究中验证。入口默认关闭，仅检查获准披露的结果，不参与评分，也不成为执行依赖。
