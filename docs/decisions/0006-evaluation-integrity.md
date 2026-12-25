# ADR 0006 · 评测输入、完成证明与可恢复发布

2026-12-25（北京时间） · 已采纳 · 适用范围为评测仓库和本地构建入口

本决策细化 [ADR 0002](0002-architecture-change-envelope.md) 的变更边界、[ADR 0004](0004-native-v2-only-convergence.md) 的原生观测规则和 [ADR 0005](0005-managed-evaluation.md) 的调度协议。基线为 `683a419`，相关反例和复验方法见[第六轮复审](../audit/REVIEW_68_86.md)。

## 需要改变的判断

工作区、模型、HTTP 客户端和调度器会在不同时间看到同一任务。读取最新文件无法说明操作者先前确认了什么，只有一段回答文本也无法说明生成是否结束。旧逻辑还可能在响应丢失后按另一批输入继续发布。平台需要保存可独立核对的决定，并把无法证明的观测留作未知。

## 所有权和提交点

| 负责组件 | 决定及持久记录 | 失败后如何判定 |
| --- | --- | --- |
| [制题存储](../../platform/src/rag_eval/authoring/storage.py)和[修订账本](../../platform/src/rag_eval/authoring/ledger.py) | 同一文档的变更使用跨进程写锁。人工决定进入[提交日志](../../platform/src/rag_eval/authoring/commit.py)，记录目标路径、原摘要和应写值。模型调用在锁外进行，保存时复核输入 | 已有日志按原决定续写，原件若与前后两种状态均不符则阻断。生成结果不得撤回人工修订、替代关系或归档 |
| [正式发布服务](../../platform/src/rag_eval/datasets/formal.py) | 先复核[已选成员](../../platform/src/rag_eval/authoring/publication.py)。同一版本固定原始父版本、选择、输入与结果摘要。在同一卷暂存并验证，通过硬链接安装不可变文件，最后原子移入目录记录 | 已有记录须复验，输入变化须换版本。中断后只清理可证明属于该次暂存的残留。归档与清单读取互不影响 |
| [产品服务](../../platform/src/rag_eval/service.py)与[任务仓库](../../platform/src/rag_eval/jobs.py) | 提交保存已确认的预览及计划引用。首次入队绑定草稿身份。取消与 Artifact 安装共用写入边界 | 重试返还原 Job。已有提交与原件按运行、计划和内容复核，恢复不再调用模型。取消先到则停止安装。活动索引只用于定位记录 |
| [Java 控制面](../../control-plane/README.md) | PostgreSQL 保存租约代次、已确认交接的代次、交接和停止确认的各自重试时间及次数。`admit` 预留 Run 以供取消 | 未确认交接必须对账，耗尽重试进入人工处置。终态停止重试只触达原 Run。正式时延独占、授权和未知题次的核查规则继续生效 |
| [WebUI](../../webui/src) | 按当前工作区、任务、修订和审核人显示回执，历史目录与活动轮询分开 | 短时断连保留编辑。更换审核人、修订或评估绑定后重新确认。迟到回执只能更新仍由该请求负责的项目 |

工作区锁与发布暂存依赖支持文件锁、同卷硬链接和原子替换的本地文件系统。重建位置索引会读取一次目录。后台读取使用原件及校验信息，不能依赖派生索引证明内容没有被替换。这里验证的是进程中断和请求失败，未验证断电、卷故障或原件与所有审计材料一起回滚。

## 版本与组件依赖

- 评分器 `canonical-unified-evidence` 从 2.0 升至 **2.1**。来源映射、可证明排名和同坐标多区间的计算直接影响数值与可用性。评分源码摘要覆盖[共享区间运算](../../platform/src/rag_eval/contracts/intervals.py)。新描述符进入 [2.0 目录下的导出 schema](../../platform/schemas/2.0)。`typed-answer` 保持 1.9。
- Direct Worker 2.0 和 Artifact 2.0 保持现有封装。一个原生项仍只占一个名次，映射到多个证据不会增加排名。缺映射、未知停止原因和截断分别表达，禁止把未知当作零或成功。详见[统一评分规则](../architecture/UNIFIED_EVALUATION_V2.md)。
- Worker 引用低层规范化、摘要、路由和[挂载验证](../../platform/src/rag_eval/worker/index_snapshots.py)。平台持有计划、[索引登记及发布](../../platform/src/rag_eval/runs/index_snapshots.py)和评分器。公开来源和正式发布共同依赖[投影验证策略](../../platform/src/rag_eval/datasets/projection_policy.py)。外部客户端不能通过 Worker 挂载得到 Gold 或审批材料。
- 单机 HTTP 契约随同一版本 WebUI 切换。手工创建和答题要求 `editor`，发布必须提供 `case_ids` 和 `selection_digest`，首次评测提交要求 `preview_digest`。历史列表使用分页对象。具体请求见[制题指南](../../platform/docs/BENCHMARK_AUTHORING.md)和[单机接口](../design/05-interfaces.md#单机工作台)。
- 控制面使用 [V11](../../control-plane/src/main/resources/db/migration/V11__dispatch_retries.sql) 和 [V12](../../control-plane/src/main/resources/db/migration/V12__confirmed_handoff_epoch.sql)。历史交接代次初始记为 0。原 Run 的存在不能证明最新租约已经交付。

## 切换、回滚和复验

1. 停止新提交，核对在途任务、待查调用和未完成发布。停写后成套备份工作目录、数据库、原版本包与清单。保管区、授权、额度、接触记录和审计必须随同核对。
2. 按当前清单部署匹配的 WebUI、控制面、平台和 Worker。运行迁移并核验实际能力。旧请求缺少确认字段时退回重新预览或制题，缺失的审批、证据与停止原因不从旧数据补造。保留历史发布和 Artifact 原始字节，按生成它们的版本只读查验。
3. 先用合成输入复核归档、恢复、预览、资格、版本摘要、重试与容器启动。若需回滚，先停写、保留升级后的变更和审计，隔离恢复配套版本并逐条对账。不能让旧调度器继续写入新版数据库，也不能通过还原备份重置额度或重发不确定调用。真实留出仍需独立授权和原报告家族核验。
