# RAG 评测 WebUI

WebUI 用 React、TypeScript 和 Vite 实现。用户可以在这里从 DOCX 制作基准、连接 RAG 系统、发起评测，并查看每个问题的回答、检索阶段和原文证据。

## 托管审查台

在本目录运行 `npm ci`、`npm test` 和 `npm run build:managed`。只将生成的 `dist-managed/` 作为托管静态站点。开发构建 `npm run dev:managed` 也需要部署方提供同源反向代理。托管入口与下方本地制题入口独立，浏览器不读取平台目录，不持有代理密钥或引擎令牌。

将同源 `/api/v1/` 的[托管路由](../contracts/webui-critical-api.json)转发给启用治理的 [Java 控制面](../control-plane/README.md)。代理须根据已验证的会话注入唯一身份、当前角色和代理凭据，移除客户端同名头，限制跨站请求和可转发路径。保留 `Cache-Control: no-store`，关闭 SSE 缓冲。生产环境不向浏览器开放引擎、管理端口或内部接口。会话接口只返回主体和当前角色，页面不提供角色切换。

| 当前身份 | 操作范围 |
| --- | --- |
| 研究者 | 在开发任务和封存研究之间切换。研究进度只含累计题次和状态。完成后等待独立披露，选择有效版本才会读取分域报告与逐题证据 |
| 审批者 | 核对不可变登记、组配置、例外和额度。执行授权与按收件人和摘要披露分别审批。可查看审计记录并撤销披露。注册人或披露收件人不能给自己审批 |
| 保管员 | 使用登记编号和摘要冻结报告。此操作只返回版本信息 |

[进度客户端](src/managed/progress.ts)从快照的签名游标接入事件流。断线和过期时重新获取快照，按绝对计数更新。完成后仍检查披露，页面每 4 秒复核正在使用的授权和收件人，到期时本地清除。网络故障、切换页面、历史恢复与权限丢失会丢弃受限视图。只保留语言偏好，不持久化研究或题目数据。服务端对每次报告和题目读取即时复核，已经看到的文字无法通过撤权追回。

[报告](src/managed/ReportView.tsx)使用服务端给出的分母、文档等权通过率和配对差值（pp 表示百分点），将执行资格、统计结论和归因范围分别显示。质量图只展示已确认可比且计量完整的主对照组。历史版本缺失的计量与阶段保持未知。可展开[获批案例](src/managed/Cases.tsx)的原始 DOCX 索引与有限片段。页面不提供 Gold、原件或导出。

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
npm test
npm run build
```

`npm test` 运行 Vitest。构建先检查 TypeScript，再将静态文件输出到 `dist/`。改动 API 时，还应检查[平台的契约测试](../platform/tests/rag_eval_platform/test_webui_api_contract.py)。
