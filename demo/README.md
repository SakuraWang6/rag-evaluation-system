# 在本机跑托管演示

从仓库根目录运行以下命令。准备 Python 3.11+（只用标准库）和带 BuildKit、Compose v2.24+ 的 Docker，建议给 Linux 容器分配至少 4 核、6 GiB 内存和 10 GiB 可用磁盘。首次构建需要访问 Docker Hub、Ubuntu 软件源、Maven Central、npm 和 PyPI。无需安装 Java、Node 或模型，也无需相邻仓库、私有资料或供应商密钥。

```bash
python3 demo/quick_demo.py
```

打开 [127.0.0.1:4179](http://127.0.0.1:4179)。开发任务列表会自动更新。每个任务可查看当前进度与 SSE 连接状态。脚本退出后服务继续运行。也可直接 `docker compose up --build`，在 `demo` 的日志查看结果，Ctrl+C 停止服务。推荐使用脚本，它还限制构建、启动和执行时间，并按阶段报告错误。

演示固定使用仓库内的 **合成** `quick-demo-qasper` 和 `quick-demo-tatqa` 第 4 版，各 5 题。CLI 生成开发计划，研究者通过公开 HTTP 准入并提交两个任务。Java 调度 Python 引擎，引擎启动 Hybrid Worker 子进程并通过回环 HTTP 调用它。模型网关把向量和生成请求转发到确定性模拟服务。脚本检查 WebUI 可见的任务、完成题数和每份原件的 `rag-eval verify-run` 结果。预期输出如下。

```text
PASS · 10/10 synthetic cases · 2 verified Artifacts
127.0.0.1:4179
```

10/10 表示完成计数。模拟服务返回固定文本和由输入摘要生成的向量，计量也是模拟值。演示不能用于推断真实模型的准确率、成本或时延。

## 核对进度、证据和模拟用量

保持上面的唯一一批任务和服务运行。在仓库根目录执行下列命令。汇总会检查恰好两份原件和对应账本。评分器升级会生成不同的计划，若卷内已有旧版任务，请保留原卷，用[独立项目名和端口](#复验恢复和清理)运行新版演示。

```bash
python3 demo/summary.py
python3 demo/summary.py --check
```

[原件读取脚本](read_artifacts.py)只接受演示主体的两份已完成开发任务，核对固定套件版本、清单摘要、执行计划和 Artifact 2.0 原件。[汇总脚本](summary.py)用本次运行标识与完整原件摘要同 PostgreSQL 中的成功调用逐项对账。检查通过后才省略临时标识，将数值与[仓库中的复现实例](../docs/research/demo.json)比较。脚本在本机运行，需要演示 Compose 项目的管理权限。没有为演示浏览器开放数据库或原件。

| 合成开发套件 | 进度 | 候选证据覆盖 @20 | 排序完整证据 MRR @5 | 判对 / 判错 / 待复核 | 模拟查询 Token |
| --- | --- | ---: | ---: | --- | ---: |
| quick-demo-qasper | 5/5 | 1.0000 | 0.5167 | 0 / 1 / 4 | 235 |
| quick-demo-tatqa | 5/5 | 1.0000 | 0.7667 | 0 / 4 / 1 | 235 |

两项检索指标每域均观测到 5 题。以财报样例 `expense-increase` 第 1 轮为例，候选、排序、最终上下文分别有 3、3、3 项。第 1 项可映射至 DOCX 正文对象 0，包含行 1、列 1 的单元格定位和字符区间 `[0, 24)`。各索引从 0 开始，排序名次从 1 开始。坐标来自同一次查询的来源映射，无法证明生成器正确使用了证据。

每域有 5 次查询嵌入和 5 次生成，共 210 输入、25 输出 Token，平均每题 47 个模拟 Token。每域建库另计 1 次嵌入、21 个输入 Token。[模拟服务](mock.py)固定返回文本及计量。没有价格或真实账单，待复核题保留原状态，不能折算成错误率或据此比较模型优劣。预期检查末行为 `PASS · verified demo progress, evidence, metrics and ledger`。

## 数据边界

[示例环境文件](../.env.example) 仅设置项目名和本机端口，可直接用同名环境变量覆盖。默认配置无需复制文件。使用独立项目名和未占用端口可以隔离多次演练。执行后续命令时沿用原配置。

| 组件 | 存储与访问范围 |
| --- | --- |
| PostgreSQL 18 | `database` 保存队列、账本与审计，`db-key` 提供只读密码。仅服务网络可达 |
| Redis 8 | 临时内存与 tmpfs，关闭持久化。丢失通知后可从 PostgreSQL 补发事件 |
| Java 21 | `gate` 只读配置，包含数据库、许可和服务间密钥。通过 HTTP 调用引擎，不挂载评测目录 |
| Python 3.12、Hybrid Worker 与一次性 CLI | 引擎和 CLI 共用 `evaluation` 中的受控目录与只读 `worker-key`。Worker 以子进程运行。CLI 另读 `identity` 向控制面提交请求 |
| WebUI、模拟上游 | 前端只读 `identity`，上游无挂载。只有本机 4179 对外映射。容器共享回环网络，内部端口 8080、8765、9099 均不发布 |

`bootstrap` 在首次启动时为项目随机生成密钥，后续沿用。构建仅复制[允许的项目文件](Dockerfile.dockerignore)。没有宿主机数据目录、Docker socket、真实模型配置或封存集挂载。入口将访问者固定为演示研究者，只代理任务、空研究列表、会话和进度的读取请求。本机其他用户也可能访问该地址，仅适用于合成演练。

如需真实模型，单独按[控制面部署指南](../control-plane/README.md)建立受控目录、数据库和可信身份代理。在 Java 网关配置 HTTPS 提供方并通过部署环境注入凭据，核对聊天和向量模型的不可变版本、维度、限流及计价，再生成相符的部署与开发计划。不要将真实密钥写入本演示、沿用模拟版本 `r1` 或复用演示卷。

## 复验、恢复和清理

```bash
docker compose ps -a
docker compose logs --tail 40 control engine redis postgres mock
# 用脚本输出的 run_id 替换 RUN_ID
docker compose exec -T engine python driver.py verify RUN_ID
docker compose down
```

构建上限 20 分钟，Compose 等待就绪 150 秒，执行与校验上限 360 秒。启动失败时先检查 Docker、软件源、端口和容器健康状态。修复后重跑同一命令。`down` 保留命名卷，同一部署、套件和计划通过幂等键复用原任务。若已进入 `NEEDS_REVIEW`，保留现场并核查账本，避免重复执行未知请求。若只需新的演示，另选项目和端口。

```bash
export COMPOSE_PROJECT_NAME=rag-eval-demo-2 DEMO_PORT=4180
python3 demo/quick_demo.py && python3 demo/summary.py --check
```

在同一终端用 `docker compose ps -a` 核对项目。确认项目名、结果及密钥均可丢弃后，才可在对应项目运行 `docker compose down --volumes`。不要单独删除密钥卷或在这里挂载生产数据。

## 本地验收

```bash
python3 -m unittest discover -s demo
python3 demo/acceptance.py
```

第二条命令创建随机命名、随机回环端口的临时项目。它检查跨语言执行、只读身份、Redis 故障、引擎及控制面重启、幂等重放和零封存授权。两次都应有 2 个任务、10 个已核验检查点、22 条成功账单，且运行标识相同。结束时只清理该临时项目及其卷。
