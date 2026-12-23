# RAG 评测 WebUI

WebUI 用 React、TypeScript 和 Vite 实现。用户可以在这里从 DOCX 制作基准、连接 RAG 系统、发起评测，并查看每个问题的回答、检索阶段和原文证据。

## 托管审查台

在本目录运行 `npm ci`、`npm test` 和 `npm run build:managed`。只将生成的 `dist-managed/` 作为托管静态站点。开发构建 `npm run dev:managed` 也需要部署方提供同源反向代理。托管入口与下方本地制题入口独立，浏览器不读取平台目录，不持有代理密钥或引擎令牌。

将同源 `/api/v1/` 的[托管路由](../contracts/webui-critical-api.json)转发给启用治理的 [Java 控制面](../control-plane/README.md)。代理须根据已验证的会话注入唯一身份、当前角色和代理凭据，移除客户端同名头，限制跨站请求和可转发路径。保留 `Cache-Control: no-store`，关闭 SSE 缓冲。生产环境不向浏览器开放引擎、管理端口或内部接口。会话接口只返回主体和当前角色，页面不提供角色切换。

| 当前身份 | 操作范围 |
| --- | --- |
| 研究者 | 切换开发任务和封存研究，查看本人研究的执行计划与汇总进度。收到共享报告时，页面只读取独立披露授权和获准内容，不请求对方的计划预览、进度快照或事件流 |
| 审批者 | 核对不可变登记、组配置、例外和额度。执行授权与按收件人和摘要披露分别审批。可查看审计记录并撤销披露。登记人或披露收件人不能给自己审批 |
| 保管员 | 使用登记编号和摘要冻结报告。此操作只返回版本信息 |

### 核对执行计划与审批

1. 研究者通过[控制面选择批次](../control-plane/README.md#发布和选择计划批次)并创建研究。创建请求须指定 `protocol_version`。只要有一个套件存在多个批次，`plan_batches` 就须覆盖全部入选套件。研究页的“查看冻结的执行计划”在可订阅的 `PENDING` 状态默认展开，其他状态可手动展开。核对 `GET /api/v1/studies/{id}/preview` 返回的 `preview_digest` 后，再通过控制面登记。
2. 独立审批者从登记列表打开 `GET /api/v1/registrations/{id}` 对应的记录。确认 `registration_digest` 与研究预览一致。两页共用[逐组执行参数表](src/managed/ExecutionComparison.tsx)，按组核对角色、系统与适配器版本、实际生成与嵌入模型、评分器、共同约束和允许变化。展开检索与执行参数、配置与模型摘要，可进一步核对预算、部署和模型锁定值。第 `r` 轮使用执行种子加 `r − 1`，轮次从 1 开始。重采样种子只用于统计推断。
3. 对照“原始设计”和“当前资格”。追加例外从申请时即按探索性研究处理，冻结的设计保持原值。同一领域的多个套件合计独立家族数后与该域下限比较，每个套件分别列出贡献和剩余额度。额度是读取时的余额，可能在实际批准前变化。
4. 选择执行决定，填写理由，批准时另填到期时间并确认。缺失观测标为“未记录”。缺少资格、协议、批次或来源证明，使用旧检验，或配置摘要冲突时，待审登记仍可驳回，无法批准。审批页不展示内部计划、成员明细、题目或 Gold。批准后由研究者通过控制面另行启动，执行授权不授予报告访问权。

### 跟踪汇总进度

[进度客户端](src/managed/progress.ts)先读取 `GET /api/v1/studies/{id}` 的[汇总快照](../contracts/managed-progress-v1.json)，用签名游标订阅 SSE。断线后重新读取快照并核对订阅权限，按服务端累计值更新。

| 看到的状态 | 页面行为 |
| --- | --- |
| 已停止，待核查 | 初次加载或 SSE 终止事件返回 `STOPPED_PENDING_REVIEW`，且 `subscription_allowed=true` 时，关闭事件流，每次读取结束 4 秒后再取一次汇总。回执或发布产物核查结束后，同一面板显示 `STOPPED` 和最终完成数，停止刷新。核查不重发模型请求、不恢复任务，也不返还额度 |
| 只读快照 | 执行授权撤销或到期后，若仍可读取汇总且 `subscription_allowed=false`，停止进度订阅、重连和定时刷新。可点击“刷新进度”。单独获批的报告仍按披露授权读取 |
| 无权访问 | 进度读取返回 401、403、404 或研究快照缺少有效的布尔订阅标记时，清除当前进度和执行计划视图。切换研究或退出时取消在途读取、事件流和定时器 |
| 已完成 | 仍可订阅时，每 8 秒检查是否获得报告披露。选择获批版本后读取相应报告。页面每 4 秒[复核披露授权和收件人](src/managed/access.ts)，失效、到期或无法确认时清空报告和案例 |

只保留语言偏好，不持久化研究或题目数据。服务端对每次报告和题目读取即时复核，已经看到的文字无法通过撤权追回。

### 阅读分域报告

[报告](src/managed/ReportView.tsx)使用服务端给出的分母、文档等权通过率和配对差值（pp 表示百分点），将执行资格、统计结论和归因范围分别显示。质量图只展示已确认可比且计量完整的主对照组。历史版本缺失的计量与阶段保持未知。可展开[获批案例](src/managed/Cases.tsx)的原始 DOCX 索引与有限片段。页面不提供 Gold、原件或导出。

新登记使用 `document-bootstrap/2` 与 `hoeffding_guarded_bootstrap_greater`。同时区间结合整文档重采样与 Hoeffding 界，单侧检验按登记的全部领域做 Holm 校正。先看各域完整配对文档数、覆盖率和限制原因，再看实用增益门槛、同时区间和校正 p 值。两个领域都达标才支持双域改善。历史 `document-bootstrap/1` 报告保留冻结数值与原判，并提示旧检验未经校准，不能用作当前确认性结论。方法、检验和区间不一致时隐藏推断结论。详见[方法与合成校准记录](../docs/research/HOLDOUT.md)。

## 启动本地工作台

首次运行建议按[平台快速开始](../platform/docs/QUICK_START.md)准备 Python 环境，再在本目录安装前端依赖。CI 使用 Node.js 24.12.0。

```bash
npm ci
../platform/scripts/start-local.sh
```

启动脚本会同时运行 API 和 WebUI。打开 [本地 WebUI](http://127.0.0.1:4178)，可通过 [API 健康检查](http://127.0.0.1:8765/api/v1/health)确认后端可用。需要换端口时，启动前设置 `RAG_EVAL_API_PORT` 和 `RAG_EVAL_WEBUI_PORT`。

已有后端时，只启动前端即可。

```bash
npm run dev -- --host 127.0.0.1 --port 4178 --strictPort
```

默认 API 地址为 `http://127.0.0.1:8765/api/v1`。如需连接其他地址，在启动 Vite 或构建前设置 `VITE_RAG_EVAL_API`，保留末尾的 `/api/v1`。浏览器能读取 Vite 暴露的变量，请勿把凭据写入这些变量。

## 连接被测系统

首次启动时“已配置系统”可以为空。界面从 `GET /api/v1/product/profiles` 读取已注册的适配器和版本，从 `GET /api/v1/product/systems` 读取已保存的连接。前端只访问评测平台 API。新增被测系统可按[适配器说明](../adapters/README.md)注册，前端会显示其声明的查询模式、连接方式、凭据用途和模型要求。

如需在没有模型服务的环境中体验连接流程，可在本目录启动前设置以下变量。示例目录只包含[合成 Worker 配置](../platform/examples/adapters/fake.json)。运行环境应只加载可信的适配器配置。

```bash
export RAG_EVAL_ADAPTER_MANIFEST_DIR="$(cd ../platform/examples/adapters && pwd)"
../platform/scripts/start-local.sh
```

进入“系统”，选择 **Demo · Synthetic Worker**，点击“保存系统”，再点击“测试已保存连接”。草稿测试不会更新已保存的就绪状态。同一系统可以在“连接配置”里新建独立连接，例如 `trial-A` 与 `trial-B`。每份连接分别保存和测试，发起评测和恢复草稿时使用对应的 `connection_id`。既有默认连接仍按系统标识查找。该 Worker 可检查评测链路，无需选择模型。使用模型自动制题仍需单独配置制题服务。

| 适配器声明或连接方式 | 运行时选项 |
| --- | --- |
| `independent` | 分别选择已检测到的生成模型和嵌入模型 |
| `shared_ollama` | 选择同时提供两种模型的 Ollama 服务，嵌入模型列表随生成模型的服务变化 |
| `worker_managed` | Worker 自行管理运行环境，表单省略模型选择 |
| 直连已有服务 | 由适配器桥接用户填写的 URL。只评测答案，服务端模型和索引身份未经平台验证 |

## 从文档到评测结果

1. 在数据集页面上传 DOCX，检查解析结果、制题目标和候选题。审核答案、证据与替代证据，发布不可变的基准版本。
2. 保存被测系统连接并测试。升级适配器配置版本后，重新测试已保存的连接。
3. 在新建评测页面选择已发布版本和系统，确认配置后运行。
4. 在运行详情中核对“被测系统版本”。这里显示运行时实际报告的版本，包括可用的完整 Git 提交标识。未验证的版本会保留原始标记。
5. 在运行详情和案例中查看指标、证据流与审核记录。存在可验证的原文映射时，可从证据跳到对应段落或表格单元格。

评测使用 RAG 自身的解析、切分和索引流程。结果界面读取平台提供的 [Artifact 2.0 视图](../docs/architecture/ARTIFACT_V2_PRESENTATION.md)。`observed` 且数值为 0 表示已确认的零分，`unavailable` 表示当前观测不足以确定数值。评分、证据溯源和比较资格均由平台确定，后续审核记录独立保存。

## 代码导航

| 要修改的功能 | 入口 |
| --- | --- |
| 路由、导航保护和全局状态 | [App.tsx](src/App.tsx)、[navigationGuard.ts](src/navigationGuard.ts) |
| DOCX 制题、后台任务、目标准入和审核表单 | [authoring/](src/authoring/) |
| 运行详情、案例、指标和对比 | [artifacts/](src/artifacts/) |
| 制题与结果共用的原文定位、分页、下载和预览 | [documents/](src/documents/) |
| 被测系统、适配器能力、凭据和就绪检查 | [systems/](src/systems/) |
| 模型配置、评测向导和草稿恢复 | [ProductPages.tsx](src/components/ProductPages.tsx)、[productFlow.ts](src/productFlow.ts) |
| 页面框架、控件和错误提示 | [AppShell.tsx](src/components/AppShell.tsx)、[primitives.tsx](src/components/primitives.tsx)、[feedback.tsx](src/components/feedback.tsx) |
| API 请求与类型 | [api.ts](src/api.ts)、[types.ts](src/types.ts)、[前后端共享契约](../contracts/webui-critical-api.json) |
| 中文和英文文案 | [i18n/](src/i18n/) |

## 验证

在本目录执行以下命令。测试与对应模块放在一起，可用 `npm test -- src/systems src/productFlow.test.ts` 单独检查适配器能力、凭据和草稿恢复。

```bash
npm test -- src/managed/ src/i18n/i18n.test.ts
npm test
npm run build:managed
npm run build
```

`npm test` 运行 Vitest。两个构建均先检查 TypeScript，分别输出到 `dist-managed/` 和 `dist/`。改动 API 时，还应检查[平台的契约测试](../platform/tests/rag_eval_platform/test_webui_api_contract.py)。

**托管验收使用合成数据。** [进度测试](src/managed/progress.test.ts)覆盖回执与发布核查、撤销后停止重连、断网、切换研究和权限丢失。[登记测试](src/managed/comparison.test.tsx)覆盖组绑定互换、域内多套件汇总、资格变化、拒绝旧协议与敏感字段过滤。[接口测试](src/managed/client.test.ts)检查共享研究不请求预览。

本轮内置浏览器走查中，初次进入待核查状态和运行中收到 SSE 终止事件两条路径均在原面板从 `0/10` 更新至 `1/10`。研究者与审批者看到相同的四组参数和计划摘要。视口宽度为 390 像素时，宽表可在表格区域横向滚动，整页没有横向溢出。走查未使用真实留出数据。
