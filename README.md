# RAG Evaluation System

一个独立的 RAG 评测平台。用同一份文档、同一组问题和同一套参考证据，比较不同系统或同一系统的不同版本。除了回答是否正确，还能检查证据在哪一步丢失，以及哪些结论有足够的观测数据支持。

[快速开始](platform/docs/QUICK_START.md) · [编制基准](platform/docs/BENCHMARK_AUTHORING.md) · [接入新系统](adapters/README.md) · [架构与协议](docs/architecture/README.md) · [评分规则](docs/architecture/UNIFIED_EVALUATION_V2.md) · [两周计划与 Issue](docs/ROADMAP.md)

**平台负责测量，目标仓库负责改进。** 平台管理基准、任务、评分、复核和对比。每个被测系统由适配器接入，在独立的 Worker 进程或容器中执行。平台可以单独安装、启动和测试，无需克隆任何被测项目。

## 一键查看托管评测

在仓库根目录运行 `python3 demo/quick_demo.py`，打开 [本机演示](http://127.0.0.1:4179)。Docker Compose 会启动 Java、Python、Hybrid Worker、PostgreSQL、Redis 和界面，使用模拟模型完成两域共 10 道合成开发题，自动校验两份产物。详见[演示环境、复验与清理](demo/README.md)。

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
4. **在目标仓库改进。** 将改动提交为 B，在另一个环境安装 B。保持平台、适配器、基准和无关参数一致。切换解释器后重启平台，重新保存和测试连接，再创建新评测。
5. **按题复测。** 复用原题集、种子、重复次数和模型配置。检查运行时身份与指标可用性，比较同题得失。用独立的保留文档验证收益，避免把针对已知题库的调优当成普遍改善。

两个内置适配器会在安装包提供 Git 提交元数据时记录完整提交号。普通发行包可能只有版本号，已有服务的远端版本和索引也可能无法核实。请保留部署记录、镜像摘要或安装清单。平台不会扫描目标仓库的分支、工作树或未提交修改。详见[版本复测指南](platform/docs/QUICK_START.md#按提交复测)。

## 架构与边界

```mermaid
flowchart TD
    D[原始 DOCX] --> C[原文坐标与制题审核]
    C --> B[不可变 Benchmark Release]
    B --> P[运行计划与任务队列]
    M[适配器声明和已保存连接] --> P
    P -->|原文、查询与运行配置| W[独立 Worker]
    W --> A[适配器]
    A <-->|原生接口| T[被测系统或已有服务]
    A --> R[回答与 UnifiedTrace]
    B -->|标准答案和证据| E[证据核验与统一评分]
    R --> E
    E --> F[Artifact 2.0]
    F --> V[结果查看、复核与比较]
```

| 边界 | 负责的内容 |
| --- | --- |
| 基准 | Canonical 为原文建立稳定的证据坐标，Gold 保存参考答案与标准证据。Gold 只在平台侧使用 |
| 调度 | 冻结 `ResolvedRunPlanV2`，启动 Worker，校验系统身份和协议。运行状态由 `RunRecordV2` 保存 |
| 执行 | 适配器实现 `prepare` 与 `query`。托管系统自行解析、切分、建索引、检索和生成。直连已有服务只查询已有索引 |
| 观测 | `AdapterRunResultV2` 记录同次执行的回答与 `UnifiedTrace`，明确阶段缺失和来源映射限制 |
| 评分与结果 | 统一评分器核验来源和证据，发布带完整性校验的 Artifact 2.0。人工与模型复核单独保存，保留原始结果 |

当前正式评测以**单份原始 DOCX** 为输入。平台支持接入遵循 Direct Worker 2.0 的系统。普通 HTTP 问答接口也需要适配器，把请求、身份和可观测范围转换为统一协议。

### 已有适配器

| 适配器 | 接入方式 | 观测边界 |
| --- | --- | --- |
| [LightRAG](adapters/lightrag/README.md) | 托管 Worker，或本地桥接已有服务 | 1.1.0 配置支持 `naive/local/global/hybrid/mix`。图谱模式需目标提供同次查询观测，可登记同索引的原生与原文保护对照。直连仅评回答 |
| [RAG-Anything](adapters/rag-anything/README.md) | 托管 Worker | 原生 Office 解析依赖 LibreOffice 和 MinerU。文本检索观测受查询模式、视觉处理和重排配置限制 |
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

`task_comparable` 检查基准、题集、种子和重复次数等任务条件。严格对照另需预先登记实验 ID、控制因素、处理因素、主指标和协议摘要。[ComparisonSpec 示例](platform/examples/comparison-spec.strict.example.json)含占位值。比较工具检查已冻结的字段，仍需人工核对两套运行环境实际改变了什么。

## 开发与验证

只开发平台时，使用开头的安装命令即可。运行两个适配器的测试时才需要同步完整工作区。以下命令从仓库根目录执行。

```bash
uv lock --check
.venv/bin/python -m pytest -q -rs platform/tests
npm test --prefix webui
npm run build --prefix webui

# 同步适配器开发依赖，执行全仓库测试
uv sync --locked --python 3.12.12 --all-packages --extra test
.venv/bin/python -m pytest -q -rs

# 检查公开 Schema
check_dir="$(mktemp -d)"
.venv/bin/rag-eval --home "$check_dir/home" export-schemas "$check_dir/schemas"
diff -ru platform/schemas/2.0 "$check_dir/schemas"
```

共享开发环境服务于测试。正式 Worker 各自安装指定的目标版本。CI 使用 Python 3.11.15 和 Node.js 24.12.0，另检查 Ruff 增量、独立安装包和 Linux ARM64 Worker。详见[检查基线](ci/known-baseline.yaml)。

许可见 [Platform LICENSE](platform/LICENSE)、[Adapters LICENSE](adapters/LICENSE) 和 [WebUI LICENSE](webui/LICENSE)。第三方运行时、解析器和模型分别遵循各自的许可。
