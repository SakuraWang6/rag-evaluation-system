# 从安装到版本复测

所有命令都在评测平台仓库根目录执行。该目录包含 `platform/`、`adapters/`、`webui/` 和 `uv.lock`。使用 Bash 或 zsh，准备 uv、Node.js 24.12.0、npm 和 curl。

## 数据目录与升级

启动脚本和 CLI 都读取 `RAG_EVAL_HOME`，未设置时使用 `~/.rag_eval_platform`。以前只通过启动脚本使用旧工作区默认目录的用户，请在启动前设置 `RAG_EVAL_HOME` 为原有的 `data/evaluation-system/platform-home` 绝对路径。已有显式设置可以沿用。平台不会搜索、移动或删除旧数据。

| 目录 | 内容 |
| --- | --- |
| `product/` | 编制工作区、正式发布版本、系统连接、模型配置和复核记录 |
| `experiments/`、`jobs/` | 冻结的评测配置和调度状态 |
| `resolved-run-plans/` | 运行计划与身份摘要 |
| `runs/<run_id>/artifact-v2/` | 可校验的案例、指标与观测结果 |

已有连接继续使用保存的解释器和配置版本。若原先通过源码目录运行，请先按适配器指南安装独立 Worker，设置解释器变量，重启后重新保存并测试连接。旧的源码路径变量、父目录推断和自动创建连接选项已停用。更新代码前让已有任务结束，升级后对新评测创建新草稿，保留已完成的运行记录。

## 先跑十道开发演示题

在仓库根目录运行下面的命令。该演示只需要 uv 和 Python 环境，无需私有文档、模型服务或 API 密钥。

```bash
uv run --project platform --frozen --python 3.12.12 rag-eval quick-demo
```

命令从随包分发的合成论文和财报各构建 5 题，冻结两个 `dev` 套件，使用内置 FakeAdapter 各执行一次，再读回并校验两个 Artifact 2.0。`verified_cases` 应为 10，表示完成核验的题数，不代表回答准确率。保留输出的清单摘要和 Run ID，便于独立复验。

```bash
.venv/bin/rag-eval verify-suite quick-demo-qasper 2
.venv/bin/rag-eval verify-suite quick-demo-tatqa 2
.venv/bin/rag-eval verify-run RUN_ID
```

`quick-demo` 在同一目录重跑会创建新运行。评分器源码摘要不变时复用当前计划。升级到 `typed-answer` 1.5 后，首次重跑会为原套件创建新计划，旧运行仍可用 `verify-run` 核验，历史判分保持原样。版本间比较需核对评分器摘要。

只构建套件可用 `quick-demo --build-only`。如果已有同名 `fake-rag` 连接且配置不同，演示会停止并保留原配置。用独立的演示目录时，在所有子命令前加上同一个 `--home PATH`。演示与正式验证分开，不从封存材料抽题。外部数据导入和按文档分区见[编制规范](BENCHMARK_AUTHORING.md#7-import-public-annotations-and-freeze-suites)。

## 单独启动平台

```bash
uv sync --locked --python 3.12.12 --package rag-eval-platform --extra test
npm ci --prefix webui
./platform/scripts/start-local.sh
```

打开 [WebUI](http://127.0.0.1:4178) 和 [API 文档](http://127.0.0.1:8765/docs)。按 Ctrl+C 同时停止前后端。另开一个终端检查服务。

```bash
curl --noproxy '*' -fsS http://127.0.0.1:8765/api/v1/health
curl --noproxy '*' -fsS http://127.0.0.1:8765/api/v1/product/profiles
curl --noproxy '*' -fsS http://127.0.0.1:8765/api/v1/product/systems
```

健康检查应返回 `"status":"ok"`。第二个接口列出适配器支持的配置版本，第三个接口只列出你保存的连接。全新数据目录下，第三个接口应返回 `[]`。

## 选择一个 Worker

先停止启动器。按下表准备需要的环境，再从同一终端重启。选择系统配置、保存并测试连接。界面只提供适配器声明的模式和凭据输入。不要把 API 密钥放在服务地址、适配器配置、Git 地址或版本清单中。

| 场景 | 准备方法 |
| --- | --- |
| 测试平台本身 | 设置 `export RAG_EVAL_ADAPTER_MANIFEST_DIR="$PWD/platform/examples/adapters"`，选择 Demo · Synthetic Worker。它把整篇合成文本作为回答，不需要模型 |
| 比较文本与闭卷基线 | 安装 [C · Hybrid](../../adapters/hybrid-rag/README.md) 和 [D · Closed-Book](../../adapters/closed-book/README.md)。两者可使用相同生成模型，也可在开发演示集上离线核验 |
| 安装已有适配器 | 选择 [LightRAG](../../adapters/lightrag/README.md) 或 [RAG-Anything](../../adapters/rag-anything/README.md)，只安装所需的 Worker。按各自的指南准备依赖及模型服务 |
| 评估已有索引 | 选支持直连的配置，并准备对应的本地桥接 Worker。输入服务根地址，凭据另填。确认索引对应的材料与基准一致。此模式只评估回答 |
| 增加一个系统 | 参考[适配器接口](../../adapters/README.md)，配置受信任的声明文件目录和专用 Worker 解释器。启动平台无需导入被测系统 |

本地 Worker 解释器变量名为 `RAG_EVAL_<PROFILE_ID>_WORKER_PYTHON`，将配置 ID 转为大写并把连字符换成下划线。未设置时使用平台解释器。请填写虚拟环境中 `bin/python` 的绝对路径，保留符号链接。Docker 模式使用声明中的镜像，先按适配器说明在本机构建或准备相同引用的镜像。

运行完整的无模型演示可使用[首页测试命令](../../README.md#先跑一次完整评测)。测试自动创建临时基准。演示 Worker 不需要推理服务，编制自己的基准时使用的模型辅助功能仍需单独配置。

## 用自己的文档评测

1. **准备模型。** 连接平台管理的模型时，在界面配置 Ollama 或 OpenAI 兼容端点，检查可用模型和阶段绑定。连接检查可能发出少量计费请求。由 Worker 或外部服务管理的模型只检查适配器报告的服务健康状态。
2. **制作基准。** 上传有权使用的 DOCX，核对段落、表格和证据位置。审核候选制题目标，通过后生成问题。在把内容发送给外部服务前确认材料许可与服务地址。
3. **发布。** 核对问题、答案、别名和全部最小充分证据路径。审核通过后发布不可变版本。详见[编制规范](BENCHMARK_AUTHORING.md)。
4. **运行。** 选择通过连接测试的系统和正式基准，核对题目范围、检索深度、上下文预算、模型、种子与重复次数。预览配置后提交任务。
5. **判读。** 先核对运行时身份和数据完整性，再比较证据覆盖、完整路径召回与回答。不可观测的检索阶段不能据此判为零分。后续复核记录与原始结果分开保存。

## 按提交复测

一次只改变计划研究的因素。假设基线 A 和候选 B 已在**目标 RAG 自己的仓库**完成提交，可以按下面的顺序验证一次改进。

1. 在目标仓库记录两个完整提交号，确保安装工具能访问这两个提交。若只发布镜像则记录镜像摘要。
2. 在本机为 A、B 分别准备独立的 Worker 环境。可将适配器的 `requirements-worker.txt` 复制到已忽略的 `.workspace/`，分别替换目标的 Git 地址及提交号，再按适配器指南安装。两个环境使用同一版平台和适配器。无需修改平台跟踪的标准版本锁。
3. 在[连接配置](../../webui/README.md)为同一系统保留两个独立的 `connection_id`，例如 `trial-A` 和 `trial-B`。分别绑定对应的 Worker 解释器，保存并测试两份连接。若改用环境变量指定解释器，重启平台后再保存相应的连接。新建评测时选择对应的连接。已有运行保留原计划及结果。
4. 在运行详情的“被测系统版本”核对目标版本，数据来自结果清单中的 `runtime_profiles[].system_version`。内置适配器从安装包的 PEP 610 元数据读取已解析的 Git 提交。缺少元数据时只报告可确认的版本。不要根据平台 Git 分支推断被测版本。
5. 在相同基准和配置下逐题检查退化与改善，区分证据缺失、上下文裁剪和生成错误。需要严格对照时预先冻结 [ComparisonSpec](../examples/comparison-spec.strict.example.json)。示例使用了可从[运行计划](../src/rag_eval/comparison.py)读取的字段。系统配置摘要可能同时受解释器、路由和凭据等因素影响，应另行核对变更范围。

```bash
.venv/bin/rag-eval verify-run RUN_A
.venv/bin/rag-eval verify-run RUN_B
.venv/bin/rag-eval compare task_comparable RUN_A RUN_B
```

## 排查问题

| 现象 | 检查方法 |
| --- | --- |
| 启动端口冲突 | 指定不同端口，例如 `RAG_EVAL_API_PORT=8876 RAG_EVAL_WEBUI_PORT=4278 ./platform/scripts/start-local.sh` |
| 看不到新适配器 | 目录变量应指向只存放声明 JSON 的绝对路径。确认 ID 唯一、文件可读，重启平台 |
| 连接测试失败 | 核对实际 Worker 解释器中是否安装了平台和该适配器，检查原生依赖与模型服务。更换解释器后重新保存连接 |
| 切换系统后找不到旧数据 | 核对启动器与 CLI 使用的 `RAG_EVAL_HOME`，不要覆盖原目录 |
| 结果损坏或指标不可用 | 先运行 `verify-run`。完整性通过后，再检查排名前缀、来源映射和阶段状态。保留原结果，修复后另建运行 |

[返回项目说明](../../README.md) · [系统架构](../../docs/architecture/CURRENT_ARCHITECTURE.md)
