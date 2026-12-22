# LightRAG 适配器

[系统配置](../../platform/src/rag_eval/adapters/manifests/lightrag.json)声明可用的查询模式、连接方式和凭据名称。平台通过 Worker 2.0 调用 `rag_eval_lightrag_adapter.adapter:create_worker_definition`。

## 安装本地 Worker

在评测平台仓库根目录执行。需要 Git 和 uv。选一个新的虚拟环境目录，保留已有实验使用的环境。

```bash
uv venv --python 3.12.12 .workspace/workers/lightrag
export RAG_EVAL_LIGHTRAG_WORKER_PYTHON="$PWD/.workspace/workers/lightrag/bin/python"
uv pip install --python "$RAG_EVAL_LIGHTRAG_WORKER_PYTHON" \
  ./platform ./adapters/lightrag -r adapters/lightrag/requirements-worker.txt
"$RAG_EVAL_LIGHTRAG_WORKER_PYTHON" -c \
  'from rag_eval_lightrag_adapter.adapter import system_version; print(system_version())'
```

[安装清单](requirements-worker.txt)固定了含原生 DOCX 解析器的 1.5.7 提交，CI 与[运行时版本锁](../../ci/worker-runtime-lock.yaml)核对。Git 安装会在包元数据中写入实际提交，预期输出 `1.5.7+git.6eff00641f2b4a1b6cfcecb85d7f35d6f79cb339`。开发环境的 1.4.x 缺少托管运行所需的解析器。不要将其他仓库的源码路径加入运行环境。

在同一终端[启动平台](../../platform/docs/QUICK_START.md)，添加或重新保存连接并测试。修改平台或适配器后，需要重新安装对应包。首次使用分词器可能下载资源。离线运行可显式设置 `TIKTOKEN_CACHE_DIR`。

## 选择连接方式

| 方式 | Worker 的行为 | 结果含义 |
| --- | --- | --- |
| 托管 `managed_worker` | 每次运行启动独立服务。验证原始 DOCX，交给服务解析和索引。只执行一次原生查询 | 可检查检索、上下文和回答。运行时版本来自安装包 |
| 直连 `direct_service` | 本地 Worker 只用 `GET /health` 探测已有服务，随后查询已有索引。不会上传原文、建索引或重启外部服务 | 仅评估回答。服务版本记为 `external-lightrag-unverified`，请另行核对索引数据和部署版本 |

在连接页填写 HTTP(S) 服务根地址，如 `http://127.0.0.1:9621`。凭据单独填写。平台在启动直连 Worker 时传入 `RAG_EVAL_CONNECTION_MODE`、`RAG_EVAL_SERVICE_URL` 及可选的 `LIGHTRAG_API_KEY`。适配器使用 `X-API-Key`，禁用重定向，并检查运行时地址与测试地址一致。直连不启动本地 LightRAG 服务。

## 观测和复测

托管适配器支持 `naive`。它从原生切片 ID、顺序、内容和来源构建观测记录，借助可核验的解析链路或结构对应关系映射至规范证据。一个切片可以覆盖多个对象，多个切片也可以合并覆盖段落、逻辑单元格或表格。重复文本、冲突区间和无效来源不能充当证据。适配器不读取标准答案。

比较目标系统的两个版本时，分别在目标仓库提交，使用对应的完整提交号安装到两个独立环境。可以把[安装清单](requirements-worker.txt)复制到本机 `.workspace/` 后替换目标提交号，并将上方命令中的目录和 `-r` 参数改为各自的路径。每次切换都重新启动平台、保存并测试连接，固定评测基准、题目、模型和其余参数。在运行记录中核对实际版本。只有升级平台支持的标准运行时才需要更新仓库内的清单和版本锁。

## 构建托管镜像

```bash
docker build -f adapters/lightrag/Dockerfile -t rag-eval-adapter-lightrag:0.1.0 .
uv run ci/run_worker_smoke.py --worker lightrag --image rag-eval-adapter-lightrag:0.1.0 --pull never
```

镜像从评测仓库根目录构建，使用同一份安装清单。冒烟测试验证启动、身份、已退役接口和关闭流程，不调用模型。正式对照应记录实际镜像摘要。

[观测边界](docs/observation.md) · [历史实验](docs/historical-experiments.md) · [适配器协议](../README.md)
