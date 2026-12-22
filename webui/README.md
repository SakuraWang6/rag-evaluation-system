# RAG 评测 WebUI

WebUI 用 React、TypeScript 和 Vite 实现。用户可以在这里从 DOCX 制作基准、连接 RAG 系统、发起评测，并查看每个问题的回答、检索阶段和原文证据。

## 启动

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

## 从文档到评测结果

1. 在数据集页面上传 DOCX，检查解析结果、制题目标和候选题。审核答案、证据与替代证据，发布不可变的基准版本。
2. 添加系统并测试连接。平台托管模式需要配置模型和 Worker。直连已有服务时，由已有服务管理索引和模型。
3. 在新建评测页面选择已发布版本和系统，确认配置后运行。
4. 在运行详情和案例中查看指标、证据流与审核记录。存在可验证的原文映射时，可从证据跳到对应段落或表格单元格。

评测使用 RAG 自身的解析、切分和索引流程。结果界面读取平台提供的 [Artifact 2.0 视图](../docs/architecture/ARTIFACT_V2_PRESENTATION.md)。`observed` 且数值为 0 表示已确认的零分，`unavailable` 表示当前观测不足以确定数值。评分、证据溯源和比较资格均由平台确定，后续审核记录独立保存。

## 代码导航

| 要修改的功能 | 入口 |
| --- | --- |
| 路由、导航保护和全局状态 | [App.tsx](src/App.tsx)、[navigationGuard.ts](src/navigationGuard.ts) |
| DOCX 制题、后台任务、目标准入和审核表单 | [authoring/](src/authoring/) |
| 运行详情、案例、指标和对比 | [artifacts/](src/artifacts/) |
| 制题与结果共用的原文定位、分页、下载和预览 | [documents/](src/documents/) |
| 系统连接、模型配置、评测向导和选择规则 | [ProductPages.tsx](src/components/ProductPages.tsx)、[productFlow.ts](src/productFlow.ts) |
| 页面框架、控件和错误提示 | [AppShell.tsx](src/components/AppShell.tsx)、[primitives.tsx](src/components/primitives.tsx)、[feedback.tsx](src/components/feedback.tsx) |
| API 请求与类型 | [api.ts](src/api.ts)、[types.ts](src/types.ts)、[前后端共享契约](../contracts/webui-critical-api.json) |
| 中文和英文文案 | [i18n/](src/i18n/) |

## 验证

在本目录执行以下命令。测试与对应模块放在一起，可用 `npm test -- src/documents` 单独检查文档阅读器。

```bash
npm test
npm run build
```

`npm test` 运行 Vitest。构建先检查 TypeScript，再将静态文件输出到 `dist/`。改动 API 时，还应检查[平台的契约测试](../platform/tests/rag_eval_platform/test_webui_api_contract.py)。
