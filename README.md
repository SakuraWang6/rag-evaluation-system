# RAG Evaluation System

一个独立的 RAG 评测平台。用同一份文档、同一组问题和同一套参考证据，比较不同系统或同一系统的不同版本。除了回答是否正确，还能检查证据在哪一步丢失，以及哪些结论有足够的观测数据支持。

[快速开始](platform/docs/QUICK_START.md) · [编制基准](platform/docs/BENCHMARK_AUTHORING.md) · [接入新系统](adapters/README.md) · [架构与协议](docs/architecture/README.md) · [评分规则](docs/architecture/UNIFIED_EVALUATION_V2.md) · [研究状态](docs/research/HOLDOUT.md) · [后端压测](benchmarks/README.md) · [原计划与 Issue](docs/ROADMAP.md)

**平台负责测量，目标仓库负责改进。** 平台管理基准、任务、评分、复核和对比。每个被测系统由适配器接入，在独立的 Worker 进程或容器中执行。平台可以单独安装、启动和测试，无需克隆任何被测项目。

## 一键查看托管评测

需要 Python 3.11+ 和带 BuildKit、Compose v2.24+ 的 Docker。建议至少 4 核、6 GiB 内存和 10 GiB 可用磁盘。首次构建需要联网，在仓库根目录执行以下命令。

```bash
python3 demo/quick_demo.py
python3 demo/summary.py --check
```

打开 [本机演示](http://127.0.0.1:4179)。Java 调度 Hybrid Worker，Python 校验两份 Artifact，界面用 SSE 显示进度。演示使用合成素材和确定性模拟模型，不需要模型密钥。预期看到以下验收信息。

```text
PASS · 10/10 synthetic cases · 2 verified Artifacts
PASS · verified demo progress, evidence, metrics and ledger
```

**10/10 指题次完成数。** 两域各完成 5 题。模拟生成器固定回复，合计 5 题判错、5 题待复核。[进度、表格证据和质量与用量示例](demo/README.md#核对进度证据和模拟用量)可从两份原件和 22 行账本重新生成。`docker compose down` 停止服务并保留数据。确认仅有可丢弃的演示数据后，用 `docker compose down --volumes` 删除本项目的卷。详见[演示环境、复验与清理](demo/README.md)。

## 先跑一次完整评测

需要 Git、[uv](https://docs.astral.sh/uv/) 和可用的本机回环端口。在 Bash 或 zsh 中运行下面的命令。已有工作副本可以直接从安装步骤开始。

```bash
git clone --branch codex/organize-rag-evaluation https://github.com/SakuraWang6/rag-evaluation-system.git
cd rag-evaluation-system
uv sync --locked --python 3.12.12 --package rag-eval-platform --extra test

.venv/bin/python -m pytest -q -rs \
  platform/tests/rag_eval_platform/test_adapter_manifests.py::test_demo_manifest_runs_through_product_api_without_model_or_engine
```

预期为 `1 passed`。测试在临时目录生成合成基准，通过 API 保存并测试连接、创建评测、启动 Worker，最后校验 Artifact。它使用[演示适配器](platform/src/rag_eval/adapters/fake.py)，不调用模型，不读取私有材料。演示结果只用于验证评测流程。若显示 `skipped`，请检查运行环境是否允许绑定 `127.0.0.1`。

### 启动界面

安装 Node.js 24.12.0 和 npm，在同一目录执行以下命令。

```bash
npm ci --prefix webui
export RAG_EVAL_ADAPTER_MANIFEST_DIR="$PWD/platform/examples/adapters"
./platform/scripts/start-local.sh
```

打开 [WebUI](http://127.0.0.1:4178) 或 [API 文档](http://127.0.0.1:8765/docs)。在系统连接页选择 **Demo · Synthetic Worker**，保存并测试。首次启动没有已配置的连接。示例测试的数据不会写进日常工作区，界面中执行评测需要先发布自己的基准。按 Ctrl+C 停止前后端。

演示选项来自一份[外部声明](platform/examples/adapters/fake.json)。执行 `unset RAG_EVAL_ADAPTER_MANIFEST_DIR` 后重启即可取消加载。正式接入请按[操作指南](platform/docs/QUICK_START.md)为所选系统准备 Worker。平台本身不需要安装全部适配器。

## 如何比较改进前后的版本

1. **固定基准。** 上传一份 DOCX，核对段落、表格和证据位置。审核问题、可接受答案和各条充分证据路径，发布不可变的 Benchmark Release。
2. **建立基线。** 为目标仓库的提交 A 准备独立环境或镜像。保存连接并测试，执行评测，记录 Run ID，核对结果中的运行时版本。
3. **定位问题。** 从失败案例回看候选、排序、最终上下文和回答。先排除观测缺失，再决定应调整检索、上下文组织还是生成逻辑。
4. **在目标仓库改进。** 将改动提交为 B，在另一个环境安装 B。为 B 保存独立的 `connection_id` 并测试连接，保留 A 的绑定。保持平台、适配器、基准和无关参数一致，再创建新评测。
5. **按题复测。** 复用原题集、种子、重复次数和模型配置。检查运行时身份与指标可用性，比较同题得失。用独立的保留文档验证收益，避免把针对已知题库的调优当成普遍改善。

**复核时分开判断正确性和支持度。** 例如回答为 `42 ms`，但本次生成所用的上下文没有记录。人工仍可对照标准答案复核数值。只有完整记录了非空上下文，且每一项正文可读，才能判断这次回答是否有依据。参见[工作台与复核接口](platform/docs/QUICK_START.md#回答复核)和[报告分母](docs/design/02-evaluation.md#回答支持度的裁决依据)。

LightRAG 与 RAG-Anything 适配器会在安装包提供 Git 提交元数据时记录完整提交号。普通发行包可能只有版本号，已有服务的远端版本和索引也可能无法核实。请保留部署记录、镜像摘要或安装清单。平台不会扫描目标仓库的分支、工作树或未提交修改。详见[版本复测指南](platform/docs/QUICK_START.md#按提交复测)。

## 架构与边界

```mermaid
flowchart TD
    D[原始 DOCX 与审核后的基准] --> F[不可变 Release 和运行计划]
    L[单机 API] --> P[Python 执行器]
    F --> P
    R[受信入口与托管 WebUI] --> J[Java 准入、审批与调度]
    J -->|SSE| R
    J <--> DB[(PostgreSQL 队列、额度、事件和账本)]
    J <--> K[(Redis 通知、限流与开发缓存)]
    J <-->|签名派发与回执| P
    P <-->|原文、配置与查询| W[独立适配器 Worker]
    W <-->|原生调用| T[目标仓库或服务]
    W -->|托管模型许可| G[Java 网关]
    G --> M[生成与嵌入服务]
    G --> DB
    W -->|同次回答与阶段观测| E[Python 核验与评分]
    F -->|Gold 仅在平台使用| E
    E -->|原子发布| A[Artifact 2.0]
    A --> V[核验后的单机视图或受控报告]
    V -->|托管披露复查| J
```

| 边界 | 负责的内容 |
| --- | --- |
| 基准 | Canonical 为原文建立稳定的证据坐标，Gold 保存参考答案与标准证据。Gold 只在平台侧使用 |
| 调度 | 冻结 `ResolvedRunPlanV2`，启动 Worker，校验系统身份和协议。运行状态由 `RunRecordV2` 保存 |
| 执行 | 适配器实现 `prepare` 与 `query`。托管系统自行解析、切分、建索引、检索和生成。直连已有服务只查询已有索引 |
| 观测 | `AdapterRunResultV2` 记录同次执行的回答与 `UnifiedTrace`，明确阶段缺失和来源映射限制 |
| 评分与结果 | 统一评分器核验来源和证据，发布带完整性校验的 Artifact 2.0。人工与模型复核单独保存，保留原始结果 |

每份运行计划以**单份原始 DOCX** 为输入。多文档套件按成员绑定多个 Release。单机和托管各用独立目录。托管路径由保管员核定原文档家族。相同套件可追加多批成员计划。研究者选定批次，和独立审批者分别核对每组部署版本、模型、受控差异、运行种子、重复次数与预算。

审批前逐域校验样本量。只有至少含一道可回答题的独立文档家族计入主指标下限。仅含拒答题的文档仍须执行，结果单独统计。换批需要重新审批，沿用同一额度池。取消或撤销保留已分配额度。

审批通过后，研究者可查看授权期限并手动启动。任务接管从已核验检查点继续，调用结果不明时进入复核。执行授权只允许查看封存汇总进度，报告与案例须另获披露批准。见[控制面操作](control-plane/README.md)、[架构图](docs/architecture/CURRENT_ARCHITECTURE.md)和[决策记录](docs/decisions/0005-managed-evaluation.md)。

平台支持接入遵循 Direct Worker 2.0 的系统。普通 HTTP 问答接口也需要适配器，把请求、身份和可观测范围转换为统一协议。

### 已有适配器

| 适配器 | 接入方式 | 观测边界 |
| --- | --- | --- |
| [LightRAG](adapters/lightrag/README.md) | 托管 Worker，或本地桥接已有服务 | 1.1.0 配置支持 `naive/local/global/hybrid/mix`。图谱模式需目标提供同次查询观测，可登记同索引的原生与原文保护对照。直连仅在有明确完整性标记时能评回答 |
| [RAG-Anything](adapters/rag-anything/README.md) | 托管 Worker | 原生 Office 解析依赖 LibreOffice 和 MinerU。文本检索观测受查询模式、视觉处理和重排配置限制。固定版只返回纯文本时，无法证明回答完整，答案仅供诊断 |
| [C · Hybrid](adapters/hybrid-rag/README.md) | 托管 Worker | 无图 BM25 与向量融合、可选重排、原文和合并单元格映射，支持离线复现 |
| [D · Closed-Book](adapters/closed-book/README.md) | 托管 Worker | 只核验文档身份，生成模型仅接收指令和问题，七项检索指标均不可用 |
| [演示适配器](platform/examples/adapters/fake.json) | 显式加载的本地 Worker | 无需模型，用于检验接入流程和结果完整性 |

### 如何读分数

假设一道题需要“适用对象”和“有效期限”两条等权证据。第 1 项覆盖对象，第 2 项重复同一段原文，第 3 项补齐期限。若来源映射完整，Top-1 覆盖率为 0.5，Top-3 完整证据召回为 1，首次凑齐证据的倒数排名为 1/3。重复原文只计算一次。

| 核心指标 | 回答的问题 |
| --- | --- |
| `ranked_evidence_coverage@1/3/5` | 前 K 项覆盖了多少标准证据？ |
| `ranked_complete_evidence_recall@1/3/5` | 前 K 项是否凑齐至少一条充分证据路径？ |
| `ranked_complete_evidence_mrr@5` | 前五项首次凑齐完整路径的倒数排名，跨题平均是多少？ |

**零分与不可用要分开看。** `observed` 且值为 0 表示可以确认未命中。`unavailable` 表示观测不足，无法认定命中或未命中。只有能证明完整证据已进入最终上下文，才有依据将错误回答归为生成失败。比较前先检查指标定义和覆盖范围。

## 验证结果与研究边界

**两域留出对照仍在等待前置条件。** [#13 研究状态](docs/research/HOLDOUT.md)记录 QASPER 与 TAT-QA 的分母、配对规则、整文档重采样、有界均值保护和 Holm 校正方案。财报原件映射与独立授权尚未就绪，保持封存。当前没有可报告的两域效应、区间或机制结论。

- [公开开发预览](docs/research/PUBLIC_DEV.md)在 QASPER 的 1,005 题中保留 320 题，在 TAT-QA 的 1,668 题中保留 411 题。财报的 278 个上下文均缺已核实的原报告身份。这些开发数据不能计入留出分母。
- [合成校准](docs/research/HOLDOUT.md#合成校准与功效限制)在两个零均值、每域 8 文档且存在罕见大幅下降的模拟领域中复现了旧方法的误判。400 批里有 73 批被判为两域都改善。新方法在这 400 批中没有误判，代价是小样本下检出改善更难。
- [早期回顾性实验](adapters/lightrag/docs/historical-experiments.md)在一份已知文档的 42 道可回答题上观察到 +7.14 个百分点。经过事后 Gold 清理，四项比较经 Holm 校正后的 p 值均为 1。
- [原生验收](docs/ROADMAP.md#2026-12-24-开发验收记录)使用 LightRAG `27c656d4`、合成文档和模拟上游，核对索引共享、两种向量维度和调用账本。当前锁定镜像只覆盖 `naive` 模式。[本机 BGE-M3 验收](control-plane/README.md#本机-bge-m3-集成验收)另行记录。
- [#16 后端实测](benchmarks/README.md)在 Apple M4、10 vCPU、11.73 GiB 的 Linux 容器环境运行，每次模拟调用增加 150 ms。4 任务共 20 题次，3 轮冷缓存批次耗时中位数从串行 19.639 秒降到并发 8.493 秒（2.312 倍）。[独立复跑](benchmarks/reproduction.json)提速 2.915 倍。两轮共 6 次中断恢复均无已完成题次重放，每次另有两次建库嵌入。用 `python3 benchmarks/report.py` 复算[原始测量汇总](benchmarks/measurements.json)，用 `python3 benchmarks/run.py` 独立重跑。结果仅适用于本机模拟负载。

## 代码导航

| 目录 | 修改入口 |
| --- | --- |
| [platform/](platform/README.md) | Python 包、FastAPI、CLI、任务调度、存储与平台测试 |
| [control-plane/](control-plane/README.md) · [managed/](platform/src/rag_eval/managed/) | Java 托管队列、模型网关、Python 内部执行、检查点恢复与发布对账 |
| [authoring/](platform/src/rag_eval/authoring/) · [canonical/](platform/src/rag_eval/canonical/) · [datasets/](platform/src/rag_eval/datasets/) | 制题、证据坐标、基准准入与发布 |
| [adapters/](adapters/README.md) | 各被测系统的适配器包、独立安装清单、镜像、观测说明和测试 |
| [平台侧适配器契约](platform/src/rag_eval/adapters/) · [worker/](platform/src/rag_eval/worker/) | 声明注册、协议一致性检查、演示实现和进程通信 |
| [execution.py](platform/src/rag_eval/execution.py) · [runs/](platform/src/rag_eval/runs/) · [evaluation/unified/](platform/src/rag_eval/evaluation/unified/) | 执行、运行计划、统一评分与结果发布 |
| [webui/](webui/README.md) | React 界面、系统连接、基准编制、文档阅读和结果分析 |
| [diagnosis/](diagnosis/README.md) | 获准报告的只读诊断、原件和阶段引用、可选的 MCP 接入与撤权验收 |
| [contracts/](contracts/) · [schemas/](platform/schemas/2.0/) | WebUI 关键 API 清单和可导出的数据契约 |
| [docs/architecture/](docs/architecture/README.md) · [docs/decisions/](docs/decisions/) | 当前架构与设计决策 |
| [ci/](ci/) · [工作流](.github/workflows/required.yml) | 必过用例、打包检查与 Worker 生命周期验证 |

## 数据和命令行

默认数据目录为 `~/.rag_eval_platform`。可在启动前用 `RAG_EVAL_HOME` 指定其他目录。UI 和 CLI 要使用同一个数据目录。原文、题库、提示、回答和日志可能包含私有内容，请保存在仓库外。升级已有安装时请先阅读[数据目录说明](platform/docs/QUICK_START.md#数据目录与升级)。

将下方的运行 ID 和文件名替换为实际值。

```bash
.venv/bin/rag-eval --help
.venv/bin/rag-eval verify-run RUN_ID
.venv/bin/rag-eval compare task_comparable RUN_A RUN_B
.venv/bin/rag-eval compare strict_controlled RUN_A RUN_B --spec comparison.json
```

`task_comparable` 检查基准、题集、种子和重复次数等任务条件。严格对照要求每个正式实验各有一个独立的已完成运行。两边须在执行前冻结同一份 [ComparisonSpec](platform/examples/comparison-spec.strict.example.json)，示例中的 ID 和摘要需替换为实际值。平台复核实验、计划、模型锁、分析和时延协议，检查控制因素、处理因素及主指标定义与覆盖率。缺少已核实的观测不能按零分比较。仍需人工核对两套运行环境实际改变了什么。

## 开发与验证

只开发平台时，使用开头的单机安装命令即可。跨进程回归需要相应的适配器，运行全部套件前请同步完整工作区。以下命令从仓库根目录执行。

```bash
uv lock --check
npm ci --prefix webui
npm test --prefix webui
npm run build --prefix webui
npm run build:managed --prefix webui

# 同步适配器开发依赖，执行 Python 套件和独立的 CI 工具检查
uv sync --locked --python 3.12.12 --all-packages --extra test
.venv/bin/python -m pytest -q -rs platform/tests adapters
uv run --no-project --python 3.11.15 --with pytest==9.1.1 --with pyyaml==6.0.3 pytest -q ci/tests

# 分别安装和核验平台与四个 Worker 的发行包
bash ci/package_smoke.sh

# 检查公开 Schema
check_dir="$(mktemp -d)"
.venv/bin/rag-eval --home "$check_dir/home" export-schemas "$check_dir/schemas"
diff -ru platform/schemas/2.0 "$check_dir/schemas"
```

Java 与跨语言回归需要 JDK 21 和 Docker，见[控制面验证](control-plane/README.md#本地验证)。共享开发环境服务于测试。正式 Worker 各自安装指定的目标版本。CI 使用 Python 3.11.15 和 Node.js 24.12.0，另检查 Ruff 增量、独立安装包和 Linux ARM64 Worker。[必过工作流](.github/workflows/required.yml)同时核验实际执行的控制面单测与集成用例，并构建普通和托管两套 WebUI。详见[检查基线](ci/known-baseline.yaml)和[#68 至 #86 验收记录](docs/audit/REVIEW_68_86.md)。

许可见 [Platform LICENSE](platform/LICENSE)、[Adapters LICENSE](adapters/LICENSE) 和 [WebUI LICENSE](webui/LICENSE)。第三方运行时、解析器和模型分别遵循各自的许可。
