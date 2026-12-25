# D · Closed-Book 闭卷参考

[配置 closed-book@1.0.0](../../platform/src/rag_eval/adapters/manifests/closed-book.json) 使用 `closed_book` 模式。平台通过 Direct Worker 2.0 工厂 `rag_eval_closed_book_adapter.adapter:create_worker_definition` 启动托管 Worker。比较时选择与其他组相同的生成模型。

## 安装与验证

在仓库根目录执行。下面的安装使用独立环境，单元测试和协议检查无需模型服务。

```bash
uv venv --python 3.12 .workspace/workers/closed-book
export RAG_EVAL_CLOSED_BOOK_WORKER_PYTHON="$PWD/.workspace/workers/closed-book/bin/python"
uv pip install --python "$RAG_EVAL_CLOSED_BOOK_WORKER_PYTHON" \
  './platform[test]' ./adapters/closed-book
"$RAG_EVAL_CLOSED_BOOK_WORKER_PYTHON" -m pytest -q adapters/closed-book/tests
```

在同一终端[启动平台](../../platform/docs/QUICK_START.md)，保存并测试连接。使用 Docker 时，从仓库根目录构建本地镜像。

```bash
docker build -f adapters/closed-book/Dockerfile -t rag-eval-adapter-closed-book:0.1.0 .
```

## 模型与输入边界

- 默认使用 Ollama 的 `qwen3:4b-instruct`，请求 `/api/generate`。使用 OpenAI 兼容服务时，将 `model.llm_binding` 设为 `openai` 并指定 `model.llm_model`。平台在启动时传入服务地址（如 `https://llmapi.isrc.ac.cn/v1` 或 Java 网关的兼容地址）和凭据。Worker 优先使用 `QUERY_LLM_BINDING_HOST`、`QUERY_LLM_BINDING_API_KEY`，其次使用 `LLM_BINDING_HOST`、`LLM_BINDING_API_KEY`。不要将凭据写入配置。
- 通过 `generation` 设定指令 `user_prompt`、`temperature`、`max_tokens`、`top_p` 和 `seed`。查询的 `generation_options` 可覆盖这些字段。仅用固定指令和本题问题生成一次回答。关闭 `generate_answer` 时不调用模型，提示与回答标为 `unobserved`。
- 无模型演练可将下方 JSON 用作 `adapter_overrides`，并省略 `runtime_model_selection`。此模式原样返回提问，用于验证运行流程和摘要，不能据此评估回答能力。

```json
{"model": {"llm_binding": "deterministic", "llm_model": "echo"}}
```

平台现有的提供者选择表单使用成对的生成和嵌入模型。即使表单选了嵌入模型，闭卷 Worker 也不会请求其凭据、探测它或调用它。使用上述离线配置时无需提供模型服务。两组联合演练见 [Hybrid 无模型复现](../hybrid-rag/README.md#无模型复现)。

## 如何解读结果

`prepare` 和每次 `query` 仅以字节流校验 DOCX 与规范目录的 SHA-256，拒绝文件替换和越界路径。Worker 不解包 DOCX、不解析目录、不建索引、不检索、不使用嵌入模型。准备回执写入 `ingested_documents=0`、`ingestion_performed=false` 与 `closed_book_no_retrieval=true`，用固定标识 `no-index:closed-book` 表示无索引。查询保留实际提示和回答，目录、候选、排序与上下文均为 `unsupported`，完整性为 `unknown`。

七项检索指标均为 `UNAVAILABLE`，结果可查看，不能进入检索排行榜。按统一回答规则判分，分别报告 QASPER 和 TAT-QA 的闭卷回答通过率和分母。闭卷答对可能来自推理、记忆或猜测。此参考组不参与 A/B 主检验，也不改变 ST-024 的计数。

[实验与评分协议](../../docs/design/02-evaluation.md) · [适配器协议](../README.md)


## 通过控制面执行

D 作为[原文保护对照](../../control-plane/README.md#选择版本化研究协议)的可选参考组，只登记生成模型锁，使用与主对照相同的生成路由。正式 Worker 在建库和预热阶段没有模型调用许可。正式回答仅使用问题与指令，生成账单按题次核验。报告将检索指标保留为不可用。
