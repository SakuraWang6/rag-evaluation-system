# 两周计划 · 用独立文档检验 RAG 改进

**本轮要检验的问题**

在相同模型、检索配置和上下文预算下，Protected Text + KG 相比同版本 LightRAG 的 Native Mix，能否在未用于调参的论文和财报上提高回答通过率？如果分数发生变化，能否从同一次查询的观测中找到证据？

[历史实验](../adapters/lightrag/docs/historical-experiments.md)在一份已知文档的 42 道可回答题上，两种回答模型分别多通过 3 题（+7.14 个百分点）。这是经过事后 Gold 清理的离线结果，四项比较经 Holm 校正后的 p 值均为 1。它提供了待检验的假设。后续报告应将开发回归、留出验证和后端性能分开。

本文记录下一阶段的工作。当前可运行能力见[项目首页](../README.md)，各项进度以 [GitHub Issues](https://github.com/SakuraWang6/rag-evaluation-system/issues) 为准。

## 两条主线如何汇合

| 阶段 | 工作范围 | 完成标志 |
| --- | --- | --- |
| 1 · 数据 | [#5](https://github.com/SakuraWang6/rag-evaluation-system/issues/5) 导入 [QASPER](https://huggingface.co/datasets/allenai/qasper) 和 [TAT-QA](https://nextplusplus.github.io/TAT-QA/)，按原始文档分组 | 可重建的分区清单、一文档一份 Release、开发演示集和隔离检查 |
| 2 · 被测系统 | [#4](https://github.com/SakuraWang6/rag-evaluation-system/issues/4) 纯文本 Hybrid 基线，[#3](https://github.com/SakuraWang6/rag-evaluation-system/issues/3) LightRAG 模式与目标版本核验 | 三个配置在开发数据上跑通，同题同预算，可核验来源和版本 |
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
3. **比较对象已冻结。** 在目标 RAG 仓库完成策略实现并提交，适配器调用实际版本。主比较仅改变上下文策略。若实现还改变检索或索引，报告完整配置差异并限制归因。Hybrid 为独立参考。冻结提交或镜像摘要、模型、提示、分词器、索引构建参数、预算、题目范围、种子和重复次数。
4. **结论规则先于结果。** 预登记两个领域各自的主比较、回答评分规则与通过判据、最小实用提升、证据覆盖下限、缺失与失败处理、文档数要求和多重比较规则。回答通过率单独评分，不能用七项检索指标替代。按题配对，先汇总同题重复，再按文档和领域报告。使用独立的文档级分析方案估计不确定性。现有 [AnalysisContract](../platform/src/rag_eval/contracts/research.py) 以题为单位，不能直接推断跨文档效果。
5. **封存路径已经受控。** 每个领域的封存套件默认仅授权一个登记批次，覆盖清单内所有文档、配置和重复。并发申请、改名重提或恢复任务均不得增加机会。中断后已暴露的材料不退额度。受控执行期间只给开发者汇总进度，限制 API、CLI、日志、缓存、结果和导出。保留授权、拒绝、恢复、揭盲和例外记录。

若资格或预算检查失败，停止正式执行。已经查看结果再修改策略的复测归入探索，下一次确认性评测需使用独立留出材料。公开数据上的封存仅约束本次开发流程，不能排除预训练接触。

## 报告怎样回答问题

- **逐域报告。** 逐份文档列出样本量、可比较比例、胜负持平、回答通过率差和不确定性，再汇总领域。分开报告改善、退化、未达到阈值和证据不足。数据量不支持推断时保留描述性结果。
- **解释变化。** 对照同次查询的候选、排序和最终上下文，检查充分证据在哪一步丢失。缺少可核验映射时标为不可用，并给出分母。某领域未复现时，不能据此断定某种文档结构是原因。
- **留存依据。** 关联登记摘要、实际执行版本、Run ID、Artifact 摘要与审计记录。获得披露许可后再展示案例。后端并发、缓存和故障恢复单独在开发集测量。

## 本轮边界

- 平台维护基准、调度、核验和报告。目标系统的算法改动留在各自仓库。沿用手动 API、CLI 和 WebUI 入口，保留已有仓库自检，不新增目标仓库监听、CI/CD 触发评测或发布门禁。
- [#6](https://github.com/SakuraWang6/rag-evaluation-system/issues/6) 多步轨迹契约、[#7](https://github.com/SakuraWang6/rag-evaluation-system/issues/7) Agentic RAG Worker 本轮关闭。自动改进、自动提 PR 不纳入平台。
- [#17](https://github.com/SakuraWang6/rag-evaluation-system/issues/17) 只读诊断与可选 MCP 保留在 Backlog。它只能读取获准披露的结果，不占本轮排期，也不成为主线依赖。
