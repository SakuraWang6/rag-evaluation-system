# C · Hybrid 无图检索基线

[配置 hybrid-rag@1.0.0](../../platform/src/rag_eval/adapters/manifests/hybrid-rag.json) 仅支持托管 Worker，工厂为 `rag_eval_hybrid_rag_adapter.adapter:create_worker_definition`。每次运行在内存中为一份原始 DOCX 建库。C 用作文本系统参考，比较时固定生成模型、题目和上下文预算，按领域单列结果，见[实验协议](../../docs/design/02-evaluation.md)。

## 安装与验证

在仓库根目录执行。以下测试无需模型或其他 RAG 仓库。

```bash
uv venv --python 3.12 .workspace/workers/hybrid-rag
export RAG_EVAL_HYBRID_RAG_WORKER_PYTHON="$PWD/.workspace/workers/hybrid-rag/bin/python"
uv pip install --python "$RAG_EVAL_HYBRID_RAG_WORKER_PYTHON" \
  './platform[test]' ./adapters/hybrid-rag
"$RAG_EVAL_HYBRID_RAG_WORKER_PYTHON" -m pytest -q adapters/hybrid-rag/tests
```

从同一终端[启动平台](../../platform/docs/QUICK_START.md)，保存并测试连接。Docker 模式先在仓库根目录构建镜像。

```bash
docker build -f adapters/hybrid-rag/Dockerfile -t rag-eval-adapter-hybrid-rag:0.1.0 .
```

## 模型与配置

默认使用 Ollama 的 `bge-m3:latest` 和 `qwen3:4b-instruct`。生成和嵌入服务可独立选择。配置模型时只传名称和绑定类型，物理地址与密钥由平台在启动时注入。OpenAI 兼容服务可使用 `https://llmapi.isrc.ac.cn/v1` 或 Java 网关的版本化根地址。每个角色使用自己的凭据。

| 角色 | 配置与调用 |
| --- | --- |
| 嵌入 | `model.embedding_binding` 选 `openai` 或 `ollama`，用 `model.embedding_model` 指定模型。通过 `EMBEDDING_BINDING_HOST` 和 `EMBEDDING_BINDING_API_KEY` 调用 `/v1/embeddings` 或 `/api/embed`，每批最多 32 个切片 |
| 生成 | `model.llm_binding` 选 `openai` 或 `ollama`，用 `model.llm_model` 指定模型。调用 `/v1/chat/completions` 或 `/api/generate`。查询专用的 `query_llm_binding`、`query_llm_model`、`QUERY_LLM_BINDING_HOST` 和 `QUERY_LLM_BINDING_API_KEY` 优先于通用生成配置、`LLM_BINDING_HOST` 和 `LLM_BINDING_API_KEY` |
| 重排 | 默认关闭。开启 `enable_rerank` 时，`rerank_binding=lexical_overlap` 按不同查询词的命中数排序。远程模式选 `jina` 或 `openai` 并指定 `rerank_model`，向嵌入服务的 `/v1/rerank` 发送问题和候选原文，使用独立的 `RERANK_BINDING_API_KEY`。专用 Worker 启动环境可用 `RERANK_BINDING_HOST` 指定独立服务 |

`generation` 支持 `user_prompt`、`temperature`、`max_tokens`、`top_p` 和 `seed`。每次查询的 `generation_options` 可覆盖这些字段。模型响应缺项、索引重复、向量维数不一致或非有限值均导致失败。远程失败不会改用离线模式。

## 无模型复现

将以下 JSON 用作系统连接的 `adapter_overrides`，运行时省略平台模型选择。离线向量由词频按 SHA-256 映射到 512 维，再做 L2 归一化。离线生成器返回最终上下文的首个切片，空上下文返回证据不足。这些替身用于验证排序、证据和运行流程，不能代表模型质量。

```json
{
  "model": {
    "embedding_binding": "deterministic_hash",
    "embedding_model": "hash-v1",
    "llm_binding": "deterministic",
    "llm_model": "extractive-v1"
  }
}
```

以下命令用两个真实 Worker 运行 `quick-demo` 的 QASPER 和 TAT-QA 开发集，在临时目录逐个核验 Artifact。每组每题重复两轮，比较完整轨迹和七项检索指标。需要允许本地回环连接。

```bash
uv run --project platform --extra test --frozen \
  --with-editable adapters/hybrid-rag --with-editable adapters/closed-book \
  python -m pytest -q platform/tests/rag_eval_platform/test_baseline_lifecycle.py
```

## 证据与阶段

1. 校验 DOCX 与目录的 SHA-256，按正文顺序读取标题、段落和表格。每段按 Unicode 码点切分，默认 `chunk_size=512`、`chunk_overlap=32`。表格按行打包完整物理单元格，重叠量向内收缩。过长单元格单独保留，可能超过切片长度。空格位标记为 ∅，纵向续接标记为 ↑。
2. 独立按 `ooxml-structural-v1` 对照位置、原值、跨度和逻辑合并关系。重复文本由位置区分。合并单元格跨片时必须集齐全部物理位置。嵌套表、无法证明网格的表、非文本对象或含歧义的坐标保留不可用诊断。目录不参与切分、检索或生成。
3. 候选阶段对全库分别计算 BM25（k1=1.2，b=0.75）与向量余弦相似度。两路名次从 1 开始，融合分数为 `1/(rrf_k+词法名次) + 1/(rrf_k+向量名次)`，默认 `rrf_k=60`。降序取 `retrieval_candidate_k` 项，同分按文档顺序和切片 ID 升序。观测包含两路原分、名次和融合分。
4. 排序阶段记录实际重排结果，关闭重排则保留融合顺序。上下文依次选择能放入剩余预算的完整切片，最多 `final_context_k` 项。预算 `max_context_tokens` 只算上下文，按 `unicode-word-han-punctuation/1` 将汉字和标点逐个计数，其他连续单词字符按词计数，空白不计。该计数与模型服务的计费分词可能不同。
5. 两次转换均保留原始 ID 和内容，声明 `identity_subset`。按协议只有派生新内容时才写入转换回执。实际提示和回答取自同一次调用。关闭 `generate_answer` 时两者为 `unobserved`。Worker 报告实际安装版本，无法验证的远程模型版本不能用于强制模型锁的正式实验。


## 通过控制面执行

[研究协议](../../control-plane/README.md#选择版本化研究协议)支持 C 参考组和两套 Hybrid 安装之间的版本对照。登记时使用冻结的 OpenAI 兼容生成与嵌入模型，禁用重排。正式 Worker 不接收提供方端点或密钥。健康检查绑定模型摘要，准备回执记录模型锁和实际索引摘要，执行时按每次许可请求 Java 网关。系统版本包含 Python 源文件摘要，同一安装包版本下的源码变化也会使原来的 Worker 身份失效。
