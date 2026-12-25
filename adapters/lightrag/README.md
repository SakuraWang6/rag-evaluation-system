# LightRAG 适配器

[系统配置](../../platform/src/rag_eval/adapters/manifests/lightrag.json)声明可用的查询模式、连接方式和凭据名称。平台通过 Worker 2.0 调用 `rag_eval_lightrag_adapter.adapter:create_worker_definition`。

## 选择目标版本

`1.0.0`、`1.0.1` 和 `1.0.2` 保留各自的默认值和 `naive` 能力声明。`1.1.0` 默认仍为 `naive`，另提供 `local`、`global`、`hybrid` 和 `mix`。四种图谱模式均需目标端在 `/health` 的 `evaluation_capabilities` 中声明对应模式和策略。托管 Worker 还要求 1.2 版阶段观测以及实测目标源码摘要，在上传前复验。直连只验证可用查询能力，不能固定目标源码或声明检索阶段证据。没有能力声明的服务只允许 `naive` 和 `native` 的组合。能力不足会被拒绝，不会切换查询模式。

升级后请重新测试已保存的连接。平台对草稿预览、提交、高级实验创建、CLI 和重新入队统一检查最终配置。改变模式、策略或指定的源码摘要时，原有连接测试不足以证明新请求可用，平台会重新探测。保留的原文令牌数必须同时满足适配器和本次查询的总预算。

### 本地开发与同索引对照

下面的命令使用相邻的 LightRAG 源码和独立的可编辑 Worker 环境。从评测仓库根目录执行，目标源码须包含上述能力。环境中只模拟 Ollama 模型接口，开发测试使用随仓库发布的合成 DOCX。

```bash
uv venv --python 3.11.15 .workspace/workers/lightrag
export RAG_EVAL_LIGHTRAG_WORKER_PYTHON="$PWD/.workspace/workers/lightrag/bin/python"
uv pip install --python "$RAG_EVAL_LIGHTRAG_WORKER_PYTHON" \
  -e ./platform -e ./adapters/lightrag -e '../rags/LightRAG[api]' \
  ollama==0.6.2 pytest==9.1.1 pytest-asyncio==1.4.0 pyyaml==6.0.3
export TIKTOKEN_CACHE_DIR="$PWD/.workspace/tiktoken"
"$RAG_EVAL_LIGHTRAG_WORKER_PYTHON" -c \
  'from rag_eval_lightrag_adapter.adapter import package_source_digest; print(package_source_digest("lightrag"))'
"$RAG_EVAL_LIGHTRAG_WORKER_PYTHON" -m pytest -qs adapters/lightrag/tests/managed_development.py
```

首次运行需下载分词器资源。将上面打印的 SHA-256 固定到两组的 `expected_target_source_digest`，以识别同包版本下的源码漂移。可编辑安装通常没有可核验的 Git 提交。发布时请用实际支持该协议的完整提交号或不可变镜像，并核对回执中的实测版本、源码摘要、分词器和能力。

### 安装仅支持 naive 的固定版本

在评测平台仓库根目录执行。需要 Git 和 uv。选一个新的虚拟环境目录，保留已有实验使用的环境。

```bash
uv venv --python 3.12.12 .workspace/workers/lightrag-legacy
export RAG_EVAL_LIGHTRAG_WORKER_PYTHON="$PWD/.workspace/workers/lightrag-legacy/bin/python"
uv pip install --python "$RAG_EVAL_LIGHTRAG_WORKER_PYTHON" \
  ./platform ./adapters/lightrag -r adapters/lightrag/requirements-worker.txt
"$RAG_EVAL_LIGHTRAG_WORKER_PYTHON" -c \
  'from rag_eval_lightrag_adapter.adapter import system_version; print(system_version())'
```

[安装清单](requirements-worker.txt)和[运行时版本锁](../../ci/worker-runtime-lock.yaml)固定了含原生 DOCX 解析器的 1.5.7 提交。Git 安装的预期输出为 `1.5.7+git.6eff00641f2b4a1b6cfcecb85d7f35d6f79cb339`。该提交和原有镜像只适用于这里的 `naive` 路径，缺少图谱策略与阶段观测。共享开发环境的 1.4.x 缺少托管运行所需的解析器。请勿通过 `PYTHONPATH` 引入其他源码。

在同一终端[启动平台](../../platform/docs/QUICK_START.md)，添加或重新保存连接并测试。修改平台或适配器后，需要重新安装对应包。首次使用分词器可能下载资源。离线运行可显式设置 `TIKTOKEN_CACHE_DIR`。

## 选择连接方式

| 方式 | Worker 的行为 | 结果含义 |
| --- | --- | --- |
| 托管 `managed_worker` | 每次运行启动独立服务。验证原始 DOCX，交给服务解析和索引。只执行一次原生查询 | 可检查检索、上下文和回答。运行时版本来自安装包 |
| 直连 `direct_service` | 本地 Worker 只用 `GET /health` 探测已有服务，随后查询已有索引。不会上传原文、建索引或重启外部服务 | 仅评估回答。服务版本记为 `external-lightrag-unverified`，请另行核对索引数据和部署版本 |

在连接页填写 HTTP(S) 服务根地址，如 `http://127.0.0.1:9621`。凭据单独填写。平台在启动直连 Worker 时传入 `RAG_EVAL_CONNECTION_MODE`、`RAG_EVAL_SERVICE_URL` 及可选的 `LIGHTRAG_API_KEY`。适配器使用 `X-API-Key`，禁用重定向，并检查运行时地址与测试地址一致。直连不启动本地 LightRAG 服务。

### 控制面托管的原生查询

单机也可选择 `managed_worker` 让适配器启动本地服务。经 [Java 控制面](../../control-plane/README.md#各阶段的模型调用) 调度时，Python 执行器额外启用网关并检查冻结的 Worker、目标源码、模型和计划。原生 A/B 使用配置 `1.1.0`、`managed_worker`、`mix` 和两条独立的 OpenAI 兼容路由。关闭重排，不在适配器中填写服务地址、模型主机或上游密钥。旧版 `naive` 镜像缺少所需能力。

1. Worker 仅接收经核验的模型绑定及当前操作的网关许可。[本地转发服务](src/rag_eval_lightrag_adapter/gateway_bridge.py) 在随机回环端口监听，使用临时凭据区分普通请求与回答请求。LightRAG 子进程无法从启动环境取得网关许可、提供方地址或密钥。
2. 上传文档前核对基础模型、嵌入及抽取、关键词、回答和视觉角色的实际端点。建库和查询只走 `/v1/chat/completions` 与 `/v1/embeddings`。回答按准备阶段固定的温度和种子派发。
3. 在[部署与 Java 网关](../../control-plane/README.md#固定嵌入维度)的嵌入模型配置中填写相同的 `dimensions`，取模型原生维度，范围为 1 至 65536 的整数。缺失或不一致时拒绝准入。Worker 将该值写入 `EMBEDDING_DIM` 与索引指纹，关闭请求端缩维，并校验返回的向量长度。旧部署未声明维度时须重新部署并冻结计划。
4. 同一操作内可并发请求模型。挂载快照、操作间隙或缺少许可时禁止转发。错误由网关判定是否可重试，Worker 不重放请求。转发失败、原生流程吞掉错误、缺失必要调用或仍有未完成请求时停止该实例，避免借用下一题的许可。

从仓库根目录按[原生集成验收步骤](../../control-plane/README.md#本地验证)复测。已用目标 `1.5.7` 的 `27c656d4b13581888a12b16aad927a44b60916f3` 源码和模拟模型完成演练。部署前仍需在实际环境核验版本、路由与网络隔离。

## 观测和复测

托管适配器从原生切片 ID、顺序、内容和来源构建观测记录，借助可核验的解析链路或结构对应关系映射至规范证据。一个切片可以覆盖多个对象，多个切片也可以合并覆盖段落、逻辑单元格或表格。图谱语句中的来源 ID 只说明抽取输入，不能证明原文证据已进入生成内容。适配器不读取标准答案。

托管运行逐题记录 `telemetry.query_execution`。原生 1.2 轨迹须匹配题干、模式、上下文策略、总预算和原文预算（未限定时也要返回空值）。图谱模式还要核对实体和关系预算，省略时分别固定为 6,000 和 8,000。生成时核对 `final_prompt` 是否按顺序拼接系统提示、`---User Query---` 与本题，且 `answer_cache_hit` 为假。仅检索、空检索直接回退时不能带生成提示或缓存命中标志。

`verified` 表示执行符合声明。`conflict` 和 `unverified` 分别表示执行冲突和缺少必要证明。后两类保留实际回答供诊断，但不能充当已验证的处理组。仅某个检索阶段缺测时，单独按该阶段的观测状态解释。

`response_truncated=true` 的文本保留作诊断，不能判为正确。直连服务需明确给出布尔值 `false` 才能证明回答完整。托管网关另核对本次唯一回答调用的 `finish_reason` 和正文。只有正常 `stop` 且正文与实际交付内容逐字一致才提供完成证明。长度耗尽或原生明确截断优先，缺失、冲突或多次回答无法证明完成。直连旧服务若只给文本，正确性与支持度均不可用。见[网关回归](tests/test_gateway_bridge.py)。

仅取 Top-1 且没有耗尽证明时，只能确认第一名。更大的 K 可以采用已经证明的完整命中，其余未知名次可能改变结论时，指标不可用。稀疏表与合并单元格按[同一证据规则](../../docs/architecture/UNIFIED_EVALUATION_V2.md)核验。

### Native Mix 与 Protected Text + KG

两组都选择 `query_mode="mix"`，固定目标源码摘要、模型、提示、切分、检索深度、种子和总预算。A 设 `context_policy="native"`，B 设 `context_policy="protected_text_kg"`。两组可显式设置相同的 `max_entity_tokens` 和 `max_relation_tokens`。在 `adapter_config` 和实际 `query_config` 中核对 `max_context_tokens`。

- `native` 沿用 LightRAG 的原生预算分配。`naive` 仅支持此策略，建库时跳过图谱抽取。
- `protected_text_kg` 由目标在一次查询中优先保留已选原文。默认只受总预算约束。显式的正整数 `protected_text_tokens` 限制渲染后的原文块，不能超过总预算。原文超限时从尾部整块移除。加入图谱后超限则先移除末尾关系，再移除末尾实体。固定提示本身超限时查询失败。
- 默认逐轮独立建库。使用 Python 执行器的 `index_registration` 显式登记同轮共享，快照需要能验证嵌入和构图模型的摘要。直连服务不能参与。先冻结两个实验及其计划，再给两次 `service.executor.execute(..., index_registration=registration)` 传入相同登记，并按来源、挂载的顺序使用不同的 Run ID。

```python
from rag_eval.runs.index_snapshots import IndexRegistration

registration = IndexRegistration(
    group_id="development-mix",
    experiment_ids=("mix-native", "mix-protected_text_kg"),
    source_run_id="mix-native",
)
```

原始建库和挂载分别记录为 `fresh_build`、`snapshot_mount`。同一运行中断后，仅对仍为 `running` 的记录使用相同计划、登记和 Run ID，并传入 `resume=True`。已经核验的题会跳过，未决调用不会自动补发。严格对照的 `ComparisonSpec.treatment_factors` 填写 `["adapter.context_policy"]`。索引证明缺失或未声明的配置变化会阻止单独归因。完整执行和核验代码见[开发对照测试](tests/managed_development.py)。

比较目标系统的两个版本时，分别在目标仓库提交，使用对应的完整提交号安装到两个独立环境。可以把[安装清单](requirements-worker.txt)复制到本机 `.workspace/` 后替换目标提交号，并将上方命令中的目录和 `-r` 参数改为各自的路径。产品接口 `POST /api/v1/product/systems` 允许用不同的 `connection_id`（如 `mix-A`、`mix-B`）保存两套配置，`system_id` 均为 `lightrag`。省略该字段时仍使用原来的系统键。按连接键测试和删除，编辑时提交对应记录的 `expected_updated_at`。评测草稿同时指定系统和连接，生成的实验冻结命名连接及配置摘要。旧实验不会跟随编辑自动切换。预检要求目标实测支持 Mix 和阶段追踪，保护组另须支持原文保护，设置了 `expected_target_source_digest` 时还会核对安装源码。固定评测基准、题目、模型和其余参数。在运行记录中核对实际版本。只有升级平台支持的标准运行时才需要更新仓库内的清单和版本锁。

## 构建托管镜像

```bash
./scripts/build-adapters lightrag
uv run ci/run_worker_smoke.py --worker lightrag --image rag-eval-adapter-lightrag:0.1.0 --pull never
```

镜像从评测仓库根目录构建，使用同一份安装清单。冒烟测试验证启动、身份、已退役接口和关闭流程，不调用模型。正式对照应记录实际镜像摘要。

[观测边界](docs/observation.md) · [历史实验](docs/historical-experiments.md) · [适配器协议](../README.md)
