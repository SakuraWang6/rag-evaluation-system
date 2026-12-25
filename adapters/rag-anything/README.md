# RAG-Anything 适配器

[系统配置](../../platform/src/rag_eval/adapters/manifests/rag-anything.json)声明可用的查询模式和模型绑定。平台通过 Worker 2.0 调用 `rag_eval_rag_anything_adapter.adapter:create_worker_definition`。该适配器支持托管运行，生成模型和嵌入模型共用 Ollama 服务。

## 安装本地 Worker

在评测平台仓库根目录执行。需要 Git、uv 和可从运行环境访问的 LibreOffice 命令 `soffice`。原生 DOCX 路径先转换为 PDF，再交给 MinerU。另行准备解析模型和系统依赖，首次解析可能访问网络。

```bash
uv venv --python 3.12.12 .workspace/workers/rag-anything
export RAG_EVAL_RAG_ANYTHING_WORKER_PYTHON="$PWD/.workspace/workers/rag-anything/bin/python"
uv pip install --python "$RAG_EVAL_RAG_ANYTHING_WORKER_PYTHON" \
  ./platform ./adapters/rag-anything -r adapters/rag-anything/requirements-worker.txt
"$RAG_EVAL_RAG_ANYTHING_WORKER_PYTHON" -c \
  'from rag_eval_rag_anything_adapter import create_worker_definition; print(create_worker_definition().identity.system_version)'
```

[安装清单](requirements-worker.txt)固定了 RAG-Anything 1.3.1、其依赖的 LightRAG 1.4.16、MinerU 和 Ollama 客户端版本。CI 核对[目标版本锁](../../ci/worker-runtime-lock.yaml)。Git 安装的目标版本预期为 `1.3.1+git.698e4f178883e68baf6e566d0473e90f5e50daf5`。使用独立环境可以同时测试不同依赖组合。

在同一终端[启动平台](../../platform/docs/QUICK_START.md)，添加或重新保存连接并测试。修改平台或适配器后，重新安装对应包。比较两个目标提交时，在目标仓库提交改动，分别用完整提交号安装到独立环境。可以将安装清单复制到本机 `.workspace/` 后替换目标版本，调整上述虚拟环境目录和 `-r` 路径。每次切换都重新启动平台、保存并测试连接，核对运行记录中的身份并复用同一基准和配置。

## 观测边界

`prepare` 验证原始 DOCX，交给被测系统自己的解析和索引流程。`query` 执行一次 `RAGAnything.aquery`。在 `naive`、禁用视觉语言模型和重排的配置下，适配器记录同次查询的向量候选、最终上下文和答案，不重复检索或生成。

文本切片缺少原始 Office 结构链路。只有解析流中可唯一定位的段落和文本区间可以映射，多个切片可以联合覆盖原文。无法唯一定位的重复文本、表格拓扑和单元格证据受限。其他模式仍可能生成答案，无法核验的阶段按实际可观测性标注，由统一评分器判断指标是否可用。

**回答完整性。** 固定运行时（RAG-Anything 1.3.1、LightRAG 1.4.16、Ollama 客户端 0.6.2）在本地合成测试里把正常结束、长度耗尽和未完成的回复都转成相同的纯文本。此时保留原文，完整性为 `unknown`，不计正确性，也不开放支持度复核。只有本次查询对同一正文返回明确的布尔截断标记时，才能区分完整或截断。检索指标按各自的证据判定。见[原生查询测试](tests/test_rag_anything_native_observation.py)。

父段落和自身完整文本片段只有在部件、正文位置、父子关系和范围可核实时才算同一来源。另一个位置出现的同文仍有歧义。仅取 Top-1 时，不能把未观察到的第 2 至 5 名直接判为未命中。

## 构建托管镜像

```bash
./scripts/build-adapters rag-anything
uv run ci/run_worker_smoke.py --worker rag-anything --image rag-eval-adapter-rag-anything:0.1.0 --pull never
```

镜像从评测仓库根目录构建，使用同一份安装清单。冒烟测试验证启动、身份、已退役接口和关闭流程，不运行文档转换或调用模型。正式对照应记录实际镜像摘要。

[观测边界](docs/observation.md) · [适配器协议](../README.md)
