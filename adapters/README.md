# 接入一个新的 RAG

平台按适配器声明列出系统，在独立进程或容器中调用 Worker。一个普通的问答接口需要本地适配器把它转换为 Direct Worker 2.0。目标系统的解析、索引、检索、重排和生成策略留在该系统自己的项目中。

## 先看最小示例

[演示声明](../platform/examples/adapters/fake.json)配合[模拟 Worker](../platform/src/rag_eval/adapters/fake.py)演示如何接入第三个系统。它使用独立的配置 ID、系统 ID 和适配器 ID，不依赖模型服务。

```bash
export RAG_EVAL_ADAPTER_MANIFEST_DIR="$PWD/platform/examples/adapters"
./platform/scripts/start-local.sh
```

从[启动指南](../platform/docs/QUICK_START.md)安装平台和界面后，在仓库根目录运行这些命令。系统连接页会新增 Demo · Synthetic Worker。创建连接、测试以及最终运行的完整示例见[端到端用例](../platform/tests/rag_eval_platform/test_adapter_manifests.py)。

## 本地构建与无模型启动检查

[构建入口](../scripts/build-adapters) 按脚本位置找到评测仓库根目录。可在父目录执行 `./evaluation-system/scripts/build-adapters --check`。构建上下文始终是评测仓库，[白名单](../.dockerignore) 限制可复制的安装材料。运行前检查整批输入，`--check` 不调用 Docker。默认选择 LightRAG 和 RAG-Anything。省略 `--tag` 时使用适配器声明里的本地标签。

使用 Python 3.11+、Docker 和 uv，在评测仓库根目录运行以下命令。构建需要下载公开依赖。启动检查只访问本机回环接口，核对 Worker 2.0 身份、已退役路由和关闭流程，不发送题目或调用模型。

```bash
./scripts/build-adapters --check
./scripts/build-adapters --tag local-test lightrag rag-anything hybrid-rag closed-book
for worker in lightrag rag-anything hybrid-rag closed-book; do
  uv run ci/run_worker_smoke.py --worker "$worker" \
    --image "rag-eval-adapter-${worker}:local-test" --pull never || exit 1
done
```

| 目标 | 运行时和适用范围 |
| --- | --- |
| [LightRAG 安装清单](lightrag/requirements-worker.txt) | 固定 `1.5.7` 的 `6eff0064`，支持原生 DOCX 与 `naive`。图谱查询与阶段观测需另行选择开发源码。 |
| [LightRAG 开发环境](lightrag/README.md#本地开发与同索引对照) | 同为 `1.5.7` 的 `27c656d4` 声明 1.2 版阶段观测，支持 `local`、`global`、`hybrid`、`mix` 与 `protected_text_kg`。以实际源码摘要和能力探测为准。 |
| [RAG-Anything 安装清单](rag-anything/requirements-worker.txt) | 固定 `1.3.1` 的 `698e4f17`，使用独立的 LightRAG 1.4.16 和 MinerU 3.4.5。 |
| Hybrid 和 Closed-Book | 取自当前评测仓库。检查安装版本，Hybrid 同时核对源码摘要。 |

[已发布镜像摘要](../ci/worker-runtime-lock.yaml) 固定历史依赖。旧镜像的健康检查仍要求查询参数，直接用于当前协议会返回 HTTP 422。CI 使用[候选镜像构建文件](../ci/workers/Dockerfile.candidate) 在固定镜像上离线安装当次平台与适配器 wheel，再调用同一启动检查。启动通过只证明生命周期和身份符合预期。

## 1. 编写适配器包

适配器包放在 `adapters/<id>/` 或独立发行。包内保留 Worker 工厂、原生调用代码、配置校验、依赖清单、测试和观测说明。将 `rag-eval-platform`、适配器包和被测系统所需依赖装到同一 Worker 环境。在环境中验证工厂可以导入并返回 [WorkerDefinition](../platform/src/rag_eval/worker/app.py)。

```text
health()                                -> NativeHealthReportV2
prepare(original_docx, resolved_config)  -> PreparedSystemV2
query(prepared_system, NativeQueryV2)    -> AdapterRunResultV2
close()                                 -> 释放本次运行的资源
```

- 托管 Worker 使用原始 DOCX 进行原生解析和索引。直连 Worker 负责检查自己的外部服务，声明使用已有索引。不要向服务重新上传材料。
- 对每个查询只执行一次原生调用。报告实际观测到的候选、排序、上下文和回答。缺失或不可靠的阶段明确标为不可观测。禁止为了补齐轨迹再次执行检索。
- 从健康检查到准备和查询，系统 ID、适配器 ID、实际版本必须一致。记录原文、切片、分段转换和映射证据。平台独立核验证据，Worker 不接收 Gold 和评分策略。
- 实现[原生接口](../platform/src/rag_eval/contracts/native.py)和[观测协议](../docs/architecture/UNIFIED_OBSERVATION_CONTRACT.md)，使用[共享一致性检查](../platform/src/rag_eval/adapters/observation_tck.py)覆盖缺失阶段、不完整前缀及错误来源。

## 2. 提供声明

[注册表](../platform/src/rag_eval/adapters/profiles.py)启动时读取[随平台打包的 JSON](../platform/src/rag_eval/adapters/manifests/)，然后加载可选的 `RAG_EVAL_ADAPTER_MANIFEST_DIR`。每个适配器使用一份声明。扩展目录只接受本机管理员信任的配置，它能选择可执行的 Worker 工厂和镜像。不要将其指向上传目录。

| 字段 | 作用 |
| --- | --- |
| `profile_id`、`system_id`、`adapter_id` | 分别标识配置族、连接和 Worker 适配器。各自唯一。配置 ID 转换为解释器变量名后也不能冲突 |
| `adapter_factory`、`docker_image` | 工厂使用 `module:function`。省略镜像时界面只提供本地运行 |
| `versions` | 每个版本写出完整的 `adapter_config`、`query_config`、`metric_config`。新增默认值时发布新版本，保留已有版本 |
| `query_modes`、`query_timeout_min_seconds` | 声明真正支持的查询模式和可选的超时下界 |
| `model_binding` | `independent` 独立选择生成和嵌入服务，`shared_ollama` 共用同一 Ollama 提供者，`worker_managed` 由 Worker 管理模型 |
| `retrieval_supported`、`offline_bindings` | 独立模型配置可声明无需检索（省略嵌入服务）以及支持的显式离线绑定。仅远程角色发起模型探测 |
| `default_logical_endpoint` | 平台管理的模型默认使用 `ollama.local`。自管 Worker 使用 `worker.managed` |
| `managed_credential_keys` | 单机启动 `managed_worker` 可接收的凭据环境变量名，必须以 `_API_KEY` 结尾。不要在声明中写入值。控制面托管时提供方密钥由网关持有 |
| `direct_service_supported`、`direct_service_credential_key` | 自愿启用直连，并按需指定独立的服务密钥名称。直连仅支持本地 Worker |

平台将连接方式放在 `RAG_EVAL_CONNECTION_MODE`，直连时另传 `RAG_EVAL_SERVICE_URL` 和当前模式的凭据。直连 Worker 在 `prepare` 前就应能执行只读健康检查。检索深度、最终上下文数量和预算从 `NativeQueryV2` 读取。不要通过浏览器传入解释器、工厂、搜索路径或启动环境变量。

## 3. 安装并验证

本地运行使用 `RAG_EVAL_<PROFILE_ID>_WORKER_PYTHON` 指定独立 Python。启动后保存并测试连接。确认 API 的 `/api/v1/product/profiles` 只公开能力信息，运行结果包含正确的系统身份。新接入只使用已有协议能力时，无需修改评分器、API 路由和 WebUI。

| 示例实现 | 运行说明 | 观测能力和限制 |
| --- | --- | --- |
| LightRAG | [托管和直连](lightrag/README.md) | [原生观测](lightrag/docs/observation.md) |
| RAG-Anything | [原生文档解析](rag-anything/README.md) | [原生观测](rag-anything/docs/observation.md) |
| C · Hybrid | [无图混合检索](hybrid-rag/README.md) | BM25、向量融合、可选重排和完整切片的来源映射 |
| D · Closed-Book | [闭卷参考](closed-book/README.md) | 仅记录生成提示和回答，检索不可用 |

内置适配器的测试在包内维护。安装完整开发环境后可分别运行。

```bash
.venv/bin/python -m pytest -q adapters/hybrid-rag/tests adapters/closed-book/tests
.venv/bin/python -m pytest -q adapters/lightrag/tests
.venv/bin/python -m pytest -q adapters/rag-anything/tests
```

需要由本仓库持续发布的 Worker，再登记 [CI 运行时版本锁](../ci/worker-runtime-lock.yaml)、构建清单、必过测试和镜像生命周期检查。比较目标系统的临时实验提交时，按[版本复测指南](../platform/docs/QUICK_START.md#按提交复测)单独安装实验环境。
