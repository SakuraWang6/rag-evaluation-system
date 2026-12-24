# 从安装到版本复测

所有命令都在评测平台仓库根目录执行。该目录包含 `platform/`、`adapters/`、`webui/` 和 `uv.lock`。使用 Bash 或 zsh，准备 uv、Node.js 24.12.0、npm 和 curl。

## 数据目录与升级

启动脚本和 CLI 都读取 `RAG_EVAL_HOME`，默认目录为 `~/.rag_eval_platform`。CLI 也可在子命令前指定 `--home PATH`。同一项目的 WebUI、API 和 CLI 应指向同一数据目录。托管服务使用独立的受控目录，不能与单机实例同时挂载。

| 目录 | 内容 |
| --- | --- |
| `product/` | 编制工作区、正式发布版本、系统连接、模型配置和复核记录 |
| `product/curation/` | 保管员专用的原始来源、导入账本、套件清单和家族接触历史 |
| `product/curation-checkpoint.sqlite3` | 与第 5 版登记库同一事务更新的校验记录。停写后[成套备份和恢复](BENCHMARK_AUTHORING.md#restore-a-custody-home)，并与独立审计核对 |
| `experiments/`、`jobs/` | 冻结的评测配置和调度状态 |
| `resolved-run-plans/` | 运行计划与身份摘要 |
| `runs/<run_id>/artifact-v2/` | 可校验的案例、指标与观测结果 |

升级前让已有任务结束，保存原目录及控制面的授权、额度和审计记录。公开数据使用 `public-docx-projection/6`，导入时必须以布尔值 `synthetic` 明确标记材料是否为合成数据。套件清单使用 `benchmark-suite/2`。旧投影即使已复制到开发目录，也不能再启动新评测。旧版或不完整的套件库会拒绝打开。由保管员核对来源和历次接触记录，重新审核、导入并冻结新版本。不得删除旧库或另开空库来重置家族归属和已用额度。历史运行保留原始判分。

新客户端和 API 需一起升级。保存未完成的编辑后停止写入，再按[版本决策](../../docs/decisions/0006-evaluation-integrity.md)核对升级范围。旧草稿缺少预览凭据时重新建稿。新评测使用 `canonical-unified-evidence` 2.1，历史结果使用匹配版本只读复核，不能改写为新分数。

## 先跑十道开发演示题

在仓库根目录执行以下命令。演示使用独立的合成数据目录，只需要 uv 和 Python 环境，无需私有文档、模型服务或 API 密钥。

首次演示先在当前终端创建一个空目录。保存输出路径，第二次运行时复用这个目录。

```bash
DEMO_DIR="$(mktemp -d)"
echo "$DEMO_DIR"
```

以下两段命令可以连续执行两遍。每次从随包分发的合成论文和财报各取 5 题，用内置 FakeAdapter 各执行一次，读回并校验两个 Artifact 2.0。

```bash
uv run --project platform --frozen --python 3.12.12 rag-eval --home "$DEMO_DIR/home" quick-demo > "$DEMO_DIR/latest.json" &&
  cat "$DEMO_DIR/latest.json"
```

顶层 `verified_cases` 应为 10，表示核验题数，不能据此推断回答准确率。复验 `quick-demo-qasper` 和 `quick-demo-tatqa` 时，分别使用本次输出对应的 `runs[].suite_key`、`runs[].revision` 和 `runs[].manifest_digest`。下面的命令直接读取这些值，并逐条用 `runs[].run_id` 复验运行。

```bash
uv run --project platform --frozen --python 3.12.12 python - "$DEMO_DIR" <<'PY'
import json
import subprocess
import sys
from pathlib import Path

directory = Path(sys.argv[1])
result = json.loads((directory / "latest.json").read_text(encoding="utf-8"))
command = ["rag-eval", "--home", str(directory / "home")]
for run in result["runs"]:
    subprocess.run(command + ["verify-suite", run["suite_key"], str(run["revision"]),
                              "--digest", run["manifest_digest"]], check=True)
    subprocess.run(command + ["verify-run", run["run_id"]], check=True)
PY
```

两次运行应该得到相同的套件修订号和清单摘要，以及四个不同的 Run ID。每条 `verify-run` 结果都应为 `"valid": true`。`quick-demo` 每次创建新运行，在同一套件和评分器源码摘要下复用计划。当前回答评分器为 `typed-answer` 1.9，评分器摘要变化会产生新实验 ID。按题预先登记单位、可接受答案和非零绝对容差。同币种、同分母的相容量级自动换算至标准单位，再按容差比较，默认为零。不同币种、每股与总额、百分比与百分点分别判断。旧 Artifact 保留原评分版本与裁决。参见[数值复核示例](BENCHMARK_AUTHORING.md#score-numeric-answers)。仅构建套件可用 `quick-demo --build-only`。同名 `fake-rag` 连接配置冲突时，演示停止并保留原配置。

### 托管开发演示

托管流程见[控制面准入指南](../../control-plane/README.md#从空目录准入)。保管员使用 `init --managed` 初始化专用目录，运行 `quick-demo --managed --build-only` 构建合成套件，再用 `managed-deploy` 固定模型和 Worker，调用 `create-suite-plans` 时为开发套件指定 `--owner`。每条开发计划由对应研究者提交。

托管检索必须在部署配置的 `models.embedding.dimensions` 和 Java 网关嵌入路由中声明相同的实际向量维度。生成路由不填该字段，闭卷组不使用嵌入。

合成结果只用于演示和描述性分析。外部数据导入和按原文档分区见[编制规范](BENCHMARK_AUTHORING.md#7-import-public-annotations-and-freeze-suites)。TAT-QA 的上下文 ID 无法证明原财报相互独立。原报告映射和独立授权尚未核验，正式研究[继续封存](../../docs/research/HOLDOUT.md)。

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

内置 LightRAG、RAG-Anything、Hybrid 和 Closed-Book 均须保存明确版本的系统连接。`register-system` 只用于自定义 Worker。即便关闭产品界面，旧注册文件也不能代替内置连接。迁移时在新连接里选定配置版本、解释器和模型，重新预检。历史注册文件不会被改写。

升级后请重新测试 LightRAG 连接。平台合并配置版本、连接和草稿里的查询参数。修改查询模式、上下文策略或目标源码摘要后，预览、创建实验和入队时会核验实际 Worker。单独的能力探测只读健康信息，不发送文档或调用模型。直连地址只能在连接中配置，直连结果仅评价回答。图谱模式的安装要求见 [LightRAG 说明](../../adapters/lightrag/README.md)。

本地 Worker 解释器变量名为 `RAG_EVAL_<PROFILE_ID>_WORKER_PYTHON`，将配置 ID 转为大写并把连字符换成下划线。未设置时使用平台解释器。请填写虚拟环境中 `bin/python` 的绝对路径，保留符号链接。Docker 模式使用声明中的镜像，先按适配器说明在本机构建或准备相同引用的镜像。

运行完整的无模型演示可使用[首页测试命令](../../README.md#先跑一次完整评测)。测试自动创建临时基准。演示 Worker 不需要推理服务，编制自己的基准时使用的模型辅助功能仍需单独配置。

## 用自己的文档评测

1. **准备模型。** 连接平台管理的模型时，在界面配置 Ollama 或 OpenAI 兼容端点，检查可用模型和阶段绑定。连接检查可能发出少量计费请求。由 Worker 或外部服务管理的模型只检查适配器报告的服务健康状态。
2. **制作基准。** 上传有权使用的 DOCX，核对段落、表格和证据位置。审核候选制题目标，通过后生成问题。在把内容发送给外部服务前确认材料许可与服务地址。
3. **审核和发布。** 记录实际编辑者，请另一人逐项核对题干、标准答案、别名和全部最小充分证据。修改后重新检查，换审核人时须重新填写。发布清单会标出已被替代的旧题，确认排除或选用已获批的后继题。核对回执中的题号和数量。详见[发布选择与重试](BENCHMARK_AUTHORING.md#confirm-the-selected-questions)。
4. **运行。** 选择已测试的连接，预览并核对所选题集、指标、模型、种子和重复次数。远程配置需要单独确认。草稿已在另一页更新或连接重测时，重读草稿并检查新配置。简单表单无法完整表示的配置以只读方式恢复。已提交的草稿显示原任务状态，重跑请新建草稿。
5. **判读。** 先核对运行时身份和数据完整性，再比较证据覆盖、完整路径召回与回答。不可观测的检索阶段不能据此判为零分。后续复核记录与原始结果分开保存。

暂时断连时请保留当前页面，待恢复后再提交。活动任务单独刷新，历史任务和运行可分别加载下一页。若取消时已经发布，平台会复验正式原件，以回读后的状态为准。已取消的任务不会因重开页面再次入队。

### 回答复核

打开已完成运行的“案例”页。左侧索引和右侧详情显示同一次有效裁决，详情另列原始规则判定和复核历史。人工裁决优先于模型。模型只处理尚无裁决的题次，正确性限于规则待复核的文本和公式。只有完整回答和完整、非空、每项均可读的最终上下文才能复核支持度。没有上下文的完整回答仍可由人工判断正确性。参见[资格矩阵、42 ms 示例与统计分母](../../docs/design/02-evaluation.md#回答支持度的裁决依据)。

**读取状态。** 以下路径均以 `/api/v1/runs/{run_id}` 开头。`GET /cases/{case_id}/reviews?repetition=1` 返回明细，`GET /reviews/summary` 返回两轴结果及 `batch_status`。其中 `reviewable` 表示人工资格，`semantic_reviewable` 表示题次是否可向模型提议，实际提交还要检查绑定和并发状态。不可改判的题次返回 422。工作台轮询 `GET /reviews/progress` 的 `revision`，变化时重读对应运行、题号、轮次和原件摘要的裁决。这个标记不含分数，不能作为原件核验结果。

**使用模型。** 在模型配置里为“审核辅助”选择本机 Ollama，检查可用性并保存。自动审核默认关闭，启动前设置 `RAG_EVAL_AUTOMATIC_SEMANTIC_REVIEWS=1` 可在完成运行后调度。调用超时由 `RAG_EVAL_SEMANTIC_REVIEW_TIMEOUT_SECONDS` 设置，默认 120 秒，须大于 0 且不超过 3600。仅允许 `localhost` 或回环 IP 上的 Ollama 进入本机复核，入队及实际调用时各检查一次。请确认本机服务本身不会外发内容。`review_transport=remote` 的提供方只能逐题明确授权，每次都须传 `remote_consent=true`。非回环 Ollama 和当前复核接口不支持的密钥绑定显示为不可用。

**启动和恢复。** 每个运行的正确性 `answer-correctness` 与支持度 `answer-support` 各有独立的 `{axis}` 和 `batch_id`。以下 POST 接口不需要请求体。

| 操作 | 相对路径 | 结果 |
| --- | --- | --- |
| 首次提交 | `/semantic-reviews/{axis}` | 仅新受理返回 202。重复提交或没有新工作时返回 200 与当前状态。模型未配置为 `not_configured`，可在修复配置后重新提交。无候选为 `skipped` |
| 重试失败或取消的批次 | `/semantic-reviews/{axis}?retry_of=7` | 用当前 `completed_with_errors` 或 `cancelled` 批次的实际编号替换 7。只处理仍有资格、没有任何裁决的题次 |
| 取消 | `/semantic-reviews/{axis}/cancel?batch_id=7` | 当前调用可能完成，之后停止领取新题。已写入的裁决保留。缺少编号返回 422 |

过期的重试或取消只返回当前状态。未完成的运行、原件复验不通过、单题请求仍在处理候选或重试时模型暂不可用均可返回 409，先重读状态再决定是否提交。模型给出 `uncertain` 时保留待人工处理的裁决。格式非法或提供方失败计入 `error_count`，不写假裁决，其他题次继续。异常退出后先对账。默认启动时撤销失去执行者的活动批次，启用自动复核时可恢复未开始的候选。结果不明的在途调用不会自动重放，显式重试可能再次计费。

**存储。** 多进程须共享支持 SQLite 文件锁和原子替换的同一目录。每轴的 `_runs/{run_id}.sqlite3` 保存批次与候选，旁边的 `.owner` 用于认领执行。每题次的 JSON 保存连续修订记录，`.proposal` 控制模型提议，`.lock` 只在写账过程中加锁。每次成功写账都更新运行目录的 `.revision` 提示，提示写入失败时仍保留已提交裁决并使用目录修改时间。运行期间请保留协调文件。

## 按提交复测

一次只改变计划研究的因素。假设基线 A 和候选 B 已在**目标 RAG 自己的仓库**完成提交，可以按下面的顺序验证一次改进。

1. 在目标仓库记录两个完整提交号，确保安装工具能访问这两个提交。若只发布镜像则记录镜像摘要。
2. 在本机为 A、B 分别准备独立的 Worker 环境。可将适配器的 `requirements-worker.txt` 复制到已忽略的 `.workspace/`，分别替换目标的 Git 地址及提交号，再按适配器指南安装。两个环境使用同一版平台和适配器。无需修改平台跟踪的标准版本锁。
3. 在[连接配置](../../webui/README.md)为同一系统保留两个独立的 `connection_id`，例如 `trial-A` 和 `trial-B`。分别绑定对应的 Worker 解释器，保存并测试两份连接。若改用环境变量指定解释器，重启平台后再保存相应的连接。新建评测时选择对应的连接。已有运行保留原计划及结果。
4. 在运行详情的“被测系统版本”核对目标版本，数据来自结果清单中的 `runtime_profiles[].system_version`。内置适配器从安装包的 PEP 610 元数据读取已解析的 Git 提交。缺少元数据时只报告可确认的版本。不要根据平台 Git 分支推断被测版本。
5. 在相同基准和配置下逐题检查退化与改善，区分证据缺失、上下文裁剪和生成错误。需要严格对照时预先冻结 [ComparisonSpec](../examples/comparison-spec.strict.example.json)。示例使用了可从[运行计划](../src/rag_eval/comparison.py)读取的字段。系统配置摘要可能同时受解释器、路由和凭据等因素影响，应另行核对变更范围。严格对照还要逐轮核验摄取回执、主指标及评分器描述。缺少凭证时不能据此宣布胜者。

严格对照时，预登记要写明处理因素，例如 `adapter.context_policy` 或 `query.generation_options.temperature`。不能笼统登记整个 `adapter` 或 `query`。平台分别核对每组的冻结请求与执行回执。如果两组实际策略相同、执行方向互换、跨轮配置变化或单侧缺报，就不能判胜。缺少证据的历史原件仍可查阅。

只有登记过的因素可以变化。执行器可为其他字段补默认值或规范化取值。比较器按生效设置检查内置适配器。例如省略温度与显式填写相同的默认温度、关闭重排后更换重排模型、固定回答模式下修改采样参数，都不构成有效对照。摘要无法还原两组都未记录的隐式默认值，需由部署清单固定。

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
| 切换系统后找不到旧数据 | 核对启动器与 CLI 使用的 `RAG_EVAL_HOME` 或 `--home`，不要覆盖原目录 |
| 结果损坏或指标不可用 | 先运行 `verify-run`。完整性通过后，再检查排名前缀、来源映射和阶段状态。保留原结果，修复后另建运行 |

[返回项目说明](../../README.md) · [系统架构](../../docs/architecture/CURRENT_ARCHITECTURE.md)
