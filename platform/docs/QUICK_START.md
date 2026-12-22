# Native v2 快速开始

以下命令都从评测平台仓库根目录执行，即同时包含 `platform/`、`adapters/`、`webui/` 和 `uv.lock` 的目录。使用 Bash 或 zsh，准备 Git、uv、Node.js 24.12.0、npm 和 curl。

## 1. 安装并启动

```bash
uv sync --locked --python 3.12.12 --all-packages --extra test
npm ci --prefix webui

# 独立克隆时显式设置数据目录，后续使用 CLI 时也沿用此值。
export RAG_EVAL_HOME="$HOME/.rag_eval_platform"
./platform/scripts/start-local.sh
```

启动脚本在前台运行，按 Ctrl+C 同时关闭前后端。打开 [WebUI](http://127.0.0.1:4178) 或 [API 文档](http://127.0.0.1:8765/docs)。另开终端执行以下命令，预期返回 `"status":"ok"` 和 `"schema_version":2`。

```bash
curl --noproxy '*' -fsS http://127.0.0.1:8765/api/v1/health
```

已有外层工作区时可先执行该工作区的 `source ./scripts/workspace-env` 并沿用它设置的 `RAG_EVAL_HOME`。未指定变量时启动脚本使用仓库上一级的 `data/evaluation-system/platform-home`，单独运行 CLI 默认使用 `~/.rag_eval_platform`。两者须指向同一目录才能看到同一批运行记录。

## 2. 选择 Worker

打开界面、查看已有结果和运行合成测试无需模型。真实评测需要对应 Worker 和模型服务。Python 解释器由平台进程选择。先设置环境变量，再启动或重启平台，**重新保存连接并测试**。已有连接保留保存时的配置。请使用虚拟环境中的 Python 路径，避免把符号链接展开到基础解释器。

### LightRAG

[Worker 版本锁](../../ci/worker-runtime-lock.yaml) 固定了包含原生 DOCX 解析器的 LightRAG 1.5.7 源码快照，提交为 `6eff00641f2b4a1b6cfcecb85d7f35d6f79cb339`。开发环境中的 PyPI 1.4.x 还要供 RAG-Anything 使用。为 LightRAG 单独建环境，避免覆盖开发环境。

以下示例适用于全新安装。已有匹配的源码和工作环境时，跳过克隆与安装，直接设置两个变量。已有 `../rags/LightRAG` 时先用 `git -C ../rags/LightRAG rev-parse HEAD` 核对版本，不要覆盖本地工作。

```bash
git clone --branch rag-eval-worker-runtime-6eff0064 --depth 1 \
  https://github.com/SakuraWang6/LightRAG.git ../rags/LightRAG
export RAG_EVAL_LIGHTRAG_SOURCE="$(cd ../rags/LightRAG && pwd)"
export RAG_EVAL_LIGHTRAG_WORKER_PYTHON="$RAG_EVAL_LIGHTRAG_SOURCE/.venv/bin/python"
uv venv --python 3.11.15 "$RAG_EVAL_LIGHTRAG_SOURCE/.venv"
uv pip install --python "$RAG_EVAL_LIGHTRAG_WORKER_PYTHON" \
  ./platform ./adapters/lightrag "${RAG_EVAL_LIGHTRAG_SOURCE}[api]" 'ollama>=0.4,<1'
```

需要可选的 `smart_heading` 时，按该版本的 `requirements-offline-smart-heading.txt` 安装语言模型。分词器首次使用可能需要下载资源，也可以预先设置 `TIKTOKEN_CACHE_DIR`。

- **平台托管**会为该次运行启动独立服务并导入原始 DOCX。适配器使用 `naive` 模式。要分析证据在哪一步丢失，优先使用这一方式。
- **直连已有服务**也需要本地 Worker 桥接。填写 HTTP(S) 服务根地址，如 `http://127.0.0.1:9621`，凭据另填。连接测试对外部服务只调用 `GET /health`。运行时查询已有索引，平台不上传文档或重启服务。操作者需自行确认索引对应的材料。检索证据、模型身份与索引来源未经验证，按答案级结果解读。

### RAG-Anything

本地可以使用第一步创建的环境。默认解析链路需要可执行的 LibreOffice（`soffice`）将 DOCX 转为 PDF，再交给 MinerU。另行准备系统依赖和解析模型。首次解析可能访问网络。

```bash
export RAG_EVAL_RAG_ANYTHING_WORKER_PYTHON="$PWD/.venv/bin/python"
```

用 `naive`、关闭视觉语言模型和重排时，适配器可以观测原生检索和最终上下文。重复的文本、表格拓扑或未暴露的阶段可能无法证明，详见 [RAG-Anything 观测范围](../../docs/architecture/RAG_ANYTHING_NATIVE_OBSERVATION.md)。

## 3. 完成一次评测

1. 在模型配置中添加可用的 Ollama 或 OpenAI 兼容端点，检查模型清单和阶段绑定。托管评测需要可用的生成与嵌入模型，具体支持范围取决于适配器。连接检查可能发出少量计费请求。
2. 上传一份有使用权限的 DOCX，检查段落、表格与定位结果。发现制题目标，核对准入状态。只对已准入目标生成问题。
3. 审核问题、答案和最小充分证据，逐项处理替代证据。人工确认当前版本后发布不可变的 Benchmark Release。修改草稿后要重新审核。详见[制题与发布规范](BENCHMARK_AUTHORING.md)。
4. 添加系统，选择 Worker 和连接方式，保存并测试。新建评测时选择刚发布的版本和系统，核对检索深度、上下文预算和模型配置。直连服务自行管理模型。
5. 确认运行。查看案例的候选、排序、最终上下文、回答和证据定位。确认结果完整性，再比较同一版本、同一题集且指标定义相同的运行。

## 4. 排查问题

| 现象 | 检查方法 |
| --- | --- |
| 启动时端口冲突 | 同时设置两个不同的空闲端口，如 `RAG_EVAL_API_PORT=8876 RAG_EVAL_WEBUI_PORT=4278 ./platform/scripts/start-local.sh` |
| Worker 未就绪 | 核对平台启动前的两个解释器配置、源码版本和解析依赖。LightRAG 的健康检查会导入 API 和原生 DOCX 解析器 |
| 模型身份无法确认 | 检查服务实际返回的版本或摘要。仅有可变标签不足以证明模型身份 |
| 指标显示不可用 | 检查观测阶段、已验证的排名前缀和证据映射。只有可证明的零值才显示为 0 |
| 结果损坏或 CLI 找不到运行 | 核对 `RAG_EVAL_HOME`，执行 `.venv/bin/rag-eval verify-run RUN_ID`。保留原结果排查原因，修复后另建运行 |

[返回项目说明](../../README.md) · [系统架构](../../docs/architecture/CURRENT_ARCHITECTURE.md)
