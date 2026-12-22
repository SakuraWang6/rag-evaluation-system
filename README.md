# RAG Evaluation System

用同一份 DOCX、同一组问题和同一套参考证据，比较 **LightRAG** 与 **RAG-Anything** 的原生问答流程。除了检查答案，平台还会记录证据从候选召回、排序到最终上下文的变化，帮助判断问题出在检索、上下文组织还是回答生成。

[快速开始](platform/docs/QUICK_START.md) · [编制基准](platform/docs/BENCHMARK_AUTHORING.md) · [架构与协议](docs/architecture/README.md) · [LightRAG 优化实验](docs/research/lightrag.md)

项目起初用于横向比较两套 RAG，后续重点研究 LightRAG 的重排、知识图谱和原文保留策略。仓库提供评测平台、适配器、合成测试和实验汇总。正式评测使用自己的原始文档和模型服务。

## 快速体验

### 先跑一次无需模型的评测

准备 Git、[uv](https://docs.astral.sh/uv/) 和可用的本机回环端口。以下命令适用于 Bash 或 zsh。已有本分支的工作副本时，直接从仓库根目录运行安装命令。

```bash
git clone --branch codex/organize-rag-evaluation https://github.com/SakuraWang6/rag-evaluation-system.git
cd rag-evaluation-system

uv sync --locked --python 3.12.12 --package rag-eval-platform --extra test
.venv/bin/python -m pytest -q -rs platform/tests/rag_eval_platform/test_executor_integration.py
```

预期为 `2 passed`。[这两个用例](platform/tests/rag_eval_platform/test_executor_integration.py)在临时目录创建合成基准，启动独立的模拟 Worker，检查运行记录、结果校验和协议错误处理。它们不调用模型，也不需要私有题库。若显示 `skipped`，请检查运行环境能否绑定 `127.0.0.1`。

### 启动 WebUI 和 API

本地开发使用 Python 3.12.12、Node.js 24.12.0 和 npm。以下命令安装三个 Python 包和前端依赖。第一次同步会下载 RAG 与文档解析依赖，耗时比上面的合成测试长。

```bash
uv sync --locked --python 3.12.12 --all-packages --extra test
npm ci --prefix webui
export RAG_EVAL_HOME="$HOME/.rag_eval_platform"
./platform/scripts/start-local.sh
```

打开 [WebUI](http://127.0.0.1:4178)、[API 文档](http://127.0.0.1:8765/docs) 或 [健康检查](http://127.0.0.1:8765/api/v1/health)。启动成功时健康检查返回 `"status":"ok"`。按 Ctrl+C 关闭前后端。已有外层工作区时，保留它设置的 `RAG_EVAL_HOME` 即可。

## 用自己的文档做评测

1. **准备 Worker 和模型。** 按[安装指南](platform/docs/QUICK_START.md)选择下面的接入方式。配置生成模型和嵌入模型，确认服务可用。对外发送文档内容前，核对服务地址及材料的使用权限。
2. **编制基准。** 上传一份 DOCX，检查平台识别的段落和表格。选择已准入的目标生成问题，核对参考答案、可接受的别名和所有能独立支持答案的证据。人工审核通过后发布不可变的 Benchmark Release。
3. **在同一基准上运行。** 添加并测试系统连接，选择已发布版本、题目范围和查询参数。确认设置后运行。比较两个系统时复用同一版本、题集、种子和重复次数。
4. **从案例定位差异。** 先看指标是否可用，再看候选、排序、最终上下文和回答。能验证来源的条目可以跳回原文。人工与模型复核单独保存，保留原始运行结果。

| 接入方式 | 适合回答的问题 | 观测边界 |
| --- | --- | --- |
| [LightRAG 托管 Worker](adapters/lightrag/README.md) | 原文是否进入索引，证据在哪个阶段丢失 | 独立环境使用固定的 1.5.7 源码，当前适配器校验 `naive` 模式。可验证段落、文本区间及具备结构信息的表格证据 |
| LightRAG 已有服务 | 已部署的索引能否答对问题 | 本地桥接已有服务，测试只访问外部 `/health`。评测不上传文档或改写索引，只按答案级结果解读 |
| [RAG-Anything Worker](adapters/rag-anything/README.md) | 原生 Office 解析与问答效果如何 | 1.3.1 使用 LibreOffice 和 MinerU 处理 DOCX。`naive`、非 VLM、关闭重排时可观测文本检索，表格拓扑及重复文本的映射受限 |

共享开发环境锁定的 `lightrag-hku` 为 1.4.16。**LightRAG 托管及本地桥接需要独立的 Worker 环境**，其中应包含原生 DOCX 解析器。设置 `RAG_EVAL_LIGHTRAG_WORKER_PYTHON` 后重新启动平台，保存连接并重新测试。详见[版本锁](ci/worker-runtime-lock.yaml)和[环境配置](platform/docs/QUICK_START.md)。

## 架构与数据流

平台为原文建立稳定的证据坐标（Canonical），用于标注和核验。各 RAG 仍自行解析原始文档、切分、建索引和检索。参考答案与标准证据（Gold）只参与平台侧的评估。

```mermaid
flowchart TD
    D[原始 DOCX] --> B[规范坐标、制题、证据审核]
    B --> R[不可变 Benchmark Release]
    R --> P[运行计划与任务调度]
    P -->|原文、查询、运行配置| W{独立 Worker}
    W --> L[LightRAG]
    W --> A[RAG-Anything]
    L --> T[回答与 UnifiedTrace]
    A --> T
    R -->|Gold| E[证据核验与统一评分]
    T --> E
    E --> F[Artifact 2.0]
    F --> V[FastAPI 结果视图]
    V --> U[React WebUI]
```

图中展示托管流程。直连 LightRAG 使用已有索引。平台将运行参数冻结为 `ResolvedRunPlanV2`，通过 Direct Worker 2.0 的 `prepare` 和 `query` 调用适配器。适配器记录同次执行的观测结果。`RunRecordV2` 保存运行状态和结果引用，校验通过的 Artifact 2.0 保存证据、指标和归因。界面读取已保存的结果。详见[当前架构](docs/architecture/CURRENT_ARCHITECTURE.md)和[协议决策](docs/decisions/0004-native-v2-only-convergence.md)。

### 如何读分数

假设一道题需要“适用对象”和“有效期限”两条等权证据。第一名覆盖对象，第二名重复了这段原文，第三名补齐期限。若来源映射完整，Top-1 的覆盖率为 0.5，Top-3 的完整证据召回为 1，首个完整证据集合的倒数排名为 1/3。重复的原文只计算一次。

| 核心指标 | 解释 |
| --- | --- |
| `ranked_evidence_coverage@1/3/5` | 前 K 项覆盖了多少标准证据 |
| `ranked_complete_evidence_recall@1/3/5` | 前 K 项能否凑齐至少一条充分证据路径 |
| `ranked_complete_evidence_mrr@5` | 前五项首次凑齐完整路径的倒数排名，跨题取均值 |

`observed = 0` 表示可确认的零分。`unavailable` 表示现有观测不足以确定结果。检查阶段状态、排名前缀与来源映射后再做归因。例如，只有确定最终上下文已覆盖完整证据，才可以把回答错误归为生成失败。所有案例的核心指标都可观测且定义一致，运行才有排行榜资格。详见[评分规则](docs/architecture/UNIFIED_EVALUATION_V2.md)。

## LightRAG 优化实验

早期调参同时改变了检索模式和图谱开关，难以确定收益来自哪里。后续实验固定检索条件，交叉比较三种索引和两种回答模型，再加入两组“原文保护”对照。该策略先保留纯文本检索得到的原文，再在剩余预算内加入图谱内容。

单文档的 42 道可回答题中，与同一构图模型的原生 Mix 相比，两个回答模型的通过题数分别从 **37 增至 40**、从 **38 增至 41**。两组均分差的 95% 配对区间都包含零。样本来自已知题库，尚不能据此推断跨文档的稳定收益。

[实验记录](docs/research/lightrag.md)列出八组结果、评分口径、配对区间和复验步骤。原文保护与历史答案复评在平台外完成。正式适配器保持原生执行，WebUI 没有这两个开关。

## 代码导航

| 任务 | 入口 |
| --- | --- |
| 修改解析、制题、审核或发布规则 | [authoring](platform/src/rag_eval/authoring/)、[canonical](platform/src/rag_eval/canonical/)、[datasets](platform/src/rag_eval/datasets/) |
| 修改任务调度、运行计划与结果存储 | [execution.py](platform/src/rag_eval/execution.py)、[runs](platform/src/rag_eval/runs/)、[storage](platform/src/rag_eval/storage/) |
| 修改评分或证据可用性规则 | [evaluation/unified](platform/src/rag_eval/evaluation/unified/)、[统一评估测试](platform/tests/rag_eval_platform/test_unified_evaluation_v2.py) |
| 修改 HTTP 输入、路由或跨端契约 | [api_requests.py](platform/src/rag_eval/api_requests.py)、[api.py](platform/src/rag_eval/api.py)、[关键接口清单](contracts/webui-critical-api.json) |
| 修改 Worker 或增加 RAG | [适配器说明](adapters/README.md)、[标准配置](platform/src/rag_eval/products.py)、[Worker 协议](platform/src/rag_eval/worker/)、[一致性检查](platform/src/rag_eval/adapters/observation_tck.py) |
| 修改页面或交互 | [WebUI 导航](webui/README.md)、[制题](webui/src/authoring/)、[文档阅读](webui/src/documents/)、[结果](webui/src/artifacts/) |
| 查阅配置样例、格式和 CI | [examples](platform/examples/)、[Schema 2.0](platform/schemas/2.0/)、[CI 检查](.github/workflows/required.yml) |

接入新 RAG 时，在 `adapters/` 下创建独立包和测试，实现 Worker 工厂与原生观测协议，登记系统配置和运行时版本，验证证据映射及不可观测路径。评分器保持与具体 RAG 解耦。

## 结果存储与命令行

启动器和 CLI 共用 `RAG_EVAL_HOME`。`product/` 保存制题工作区、发布版本、配置及审核记录，`jobs/` 保存任务，`resolved-run-plans/` 保存运行计划，`runs/<run_id>/artifact-v2/` 保存运行结果。原文、题库、提示、回答和日志都可能包含私有内容，请在仓库外存储并按需备份。

从相同的环境运行以下命令，将示例 ID 替换为实际值。

```bash
.venv/bin/rag-eval --help
.venv/bin/rag-eval verify-run RUN_ID
.venv/bin/rag-eval compare task_comparable RUN_A RUN_B
.venv/bin/rag-eval compare strict_controlled RUN_A RUN_B --spec comparison.json
```

严格对照需预先登记实验 ID、控制因素、处理因素、主指标和协议摘要。[ComparisonSpec 示例](platform/examples/comparison-spec.strict.example.json)使用占位值，实际比较需提供真实的冻结配置。指标描述符不同的结果不能直接排名。

## 开发与验证

装好完整开发环境后，在仓库根目录执行。Python 测试会启动本机子进程，需要可用的回环端口。

```bash
uv lock --check
.venv/bin/python -m pytest -q -rs
npm test --prefix webui
npm run build --prefix webui

check_dir="$(mktemp -d)"
.venv/bin/rag-eval --home "$check_dir/home" export-schemas "$check_dir/schemas"
diff -ru platform/schemas/2.0 "$check_dir/schemas"
```

[CI](.github/workflows/required.yml) 使用 Python 3.11.15 和 Node.js 24.12.0，另检验指定测试集合、Ruff 增量、安装包和两个 Linux ARM64 Worker 的无模型生命周期。[检查基线](ci/known-baseline.yaml)记录必要用例。[排错指南](platform/docs/QUICK_START.md)覆盖端口冲突、连接失败和指标不可用。

平台、适配器和 WebUI 各自的许可见 [Platform LICENSE](platform/LICENSE)、[Adapters LICENSE](adapters/LICENSE) 和 [WebUI LICENSE](webui/LICENSE)。第三方运行时、解析器和模型沿用各自的许可。
