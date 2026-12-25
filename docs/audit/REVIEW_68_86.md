# 第六轮复审与验收 · #68 至 #86

基线 [683a419](https://github.com/SakuraWang6/rag-evaluation-system/commit/683a419c753ba1594212700e5ac7efaa5f5748ca) 的 19 个问题涉及 3 个 P0、7 个 P1、8 个 P2 和 1 个 P3。先逐项读取复现步骤和验收条件，再分工进行规划、开发、测试和独立评审。首轮四个只读评审并行检查 `git diff 683a419...b7cbfc0` 与 `git log 683a419..b7cbfc0 --oneline`，另核对外层构建入口。后续评审覆盖 `b7cbfc0..e0dca4f`、`e0dca4f..c0ec3ae` 及这些发现引出的修复。以下各项按独立根因计数，同一问题的多个症状只计一次。代码位置以修复后的文件为准。

范围限于生成的 DOCX、合成题、回环 HTTP、受控延迟、临时目录和隔离容器。没有使用真实留出、实际模型质量或外部制题服务作为验收依据。#13 仍封存。新契约与恢复前提见 [ADR 0006](../decisions/0006-evaluation-integrity.md)。

## 逐项验收

| Issue | 反例与通过条件 | 可复验入口 |
| --- | --- | --- |
| #68 | 两个服务在首次规则保存和最终发现保存前交错修订。201 确认的后继、人工决定和历史仍在，旧目标不能生成，无法合并时明确冲突 | [目标提交](../../platform/tests/rag_eval_platform/test_target_commits.py) |
| #69 | 在审批、冻结、快照、目录登记和应答处注入失败及进程退出。重试核对原成员、父版本、摘要和单份目录记录。改变输入须拒绝 | [中断恢复](../../platform/tests/rag_eval_platform/test_publication_recovery.py) |
| #70 | 缺全文、重复定位、未定位分块和部分表格映射不推导解析丢失。可证明的缺失为 0，已核验完整覆盖为 1 | [原生 DOCX](../../adapters/rag-anything/tests/test_rag_anything_native_observation.py) · [表格见证](../../adapters/lightrag/tests/test_native_unified_trace.py) |
| #71 | 本人编辑的当前 Case 或 Gold 无法自批。换审核人、问题、答案、证据或绑定后重新填写。独立决定与旧审计均可核查 | [审批门槛](../../platform/tests/rag_eval_platform/test_authoring_quality_gate.py) · [人工表单](../../webui/src/authoring/HumanReview.test.tsx) |
| #72 | 双页改写、连接重测使旧摘要失效。恢复保留子集、指标、种子和轮数。不同远程配置重新确认。相同提交返回原任务 | [草稿与预览](../../platform/tests/rag_eval_platform/test_draft_preview.py) |
| #73 | 两个原生适配器共用 Top-1、3、5 的截断、耗尽、空结果和已证满分样例，比较指标与榜单资格 | [LightRAG](../../adapters/lightrag/tests/test_lightrag_modes.py) · [RAG-Anything](../../adapters/rag-anything/tests/test_rag_anything_native_observation.py) |
| #74 | 回答 `42 ms` 的完整、截断与未知情况分别从原生响应进入判分、归因和复核。检索仍单独核验 | [网关](../../adapters/lightrag/tests/test_gateway_bridge.py) · [直连](../../adapters/lightrag/tests/test_direct_service_worker.py) · [复核](../../platform/tests/rag_eval_platform/test_support_eligibility.py) |
| #75 | 兼容端点与专用网关各用其协议和授权。远程 401 不写候选。本机规则回退保留失败原因。已过期不调用，迟到结果不覆盖 | [模型替身](../../platform/tests/rag_eval_platform/test_authoring_transport.py) |
| #76 | 安装前取消阻止发布，安装后复验原件。重启对齐 Run 和 Job，不重推理，已完成回调去重。损坏或串用原件须隔离 | [发布边界](../../platform/tests/rag_eval_platform/test_job_publication.py) |
| #77 | 旧审批和正式快照保持不变。只允许明确选择当前合格题，发布后核对清单回执。失效、重复或陈旧选择均拒绝 | [选题](../../platform/tests/rag_eval_platform/test_publication_selection.py) |
| #78 | 同一坐标两段等长证据分别为 0.5，合计 1，无交集为 0。相邻、重复、重叠范围和合并单元格有独立对照 | [区间与评分](../../platform/tests/rag_eval_platform/test_unified_evaluation_v2.py) |
| #79 | 交接失联、短租、连续掉线、32 个停止请求失败、重启与多副本竞争均有恢复或人工处置路径。未知模型调用不得自动重发 | [公平调度](../../control-plane/src/test/java/io/rageval/controlplane/DispatchFairnessTest.java) · [短租](../../control-plane/src/test/java/io/rageval/controlplane/ShortLeaseDispatchTest.java) |
| #80 | 多次列出归档不改变内容及删除资格。删除后仍可加载已发布原件，重建缺账本时报告明确业务错误 | [生命周期](../../platform/tests/rag_eval_platform/test_authoring_lifecycle_safety.py) · [归档与删除](../../platform/tests/rag_eval_platform/test_publication_recovery.py) |
| #81 | 逐规模核对 Gold 读取、同伴和质量结论，生成期间同伴变更使回执失效。稀疏合并表保留映射边和证明 | [批量质检](../../platform/scripts/benchmark_authoring_quality.py) · [原生表格](../../adapters/lightrag/tests/benchmark_native_tables.py) |
| #82 | 分页、活跃轮询与按需补读分离。单请求复用已核验原件，跨请求拒绝缺失、替换和篡改。核对 1 千和 1 万条历史 | [读取与并发](../../platform/tests/rag_eval_platform/test_history_reads.py) · [目录](../../webui/src/App.test.tsx) |
| #83 | 短时断连保留输入，服务明确关闭时仍受限制。慢目标与质评回执能落到正确工作区，旧初始化和取消前的轮询不能覆盖新结果 | [工作区切换](../../webui/src/authoring/DiscoverySync.test.tsx) · [复核](../../webui/src/authoring/HumanReview.test.tsx) |
| #84 | 在仓库和父目录预检并构建，检查 COPY 来源、运行时版本、无模型健康响应和关闭。保留历史镜像锁 | [入口](../../scripts/build-adapters) · [构建测试](../../ci/tests/test_worker_build.py) · [镜像锁](../../ci/worker-runtime-lock.yaml) |
| #85 | 必过汇总检查 JDK 21 编译、实际单测与指定集成测试、共享协议及两套 WebUI。缺失、跳过或失败的必要信号阻断通过 | [规则测试](../../ci/tests/test_required_control_plane.py) · [执行报告](../../ci/check_java_tests.py) |
| #86 | 四类工厂独立导入，不加载评分和计划。冻结摘要、计划身份、挂载收据和协议继续核对。人工编制与公开投影共用发布校验 | [包隔离](../../ci/package_smoke.sh) · [契约](../../platform/tests/rag_eval_platform/test_contracts.py) · [投影](../../platform/tests/rag_eval_platform/test_public_release.py) |

## 验收环境

- Python 3.12.12 一次执行平台、适配器及 CI 工具测试，3325 项通过，无跳过。Starlette 测试客户端触发一条 AnyIO 弃用提示。Python 3.11.15 的 CI 清单从原有测试 ID 增加 222 项，原有 ID 全部保留。Ruff 对照清单有 144 项，当前 121 项，零新增。
- Java 21 用独立 PostgreSQL 和 Redis 测试容器，Maven 执行全部 `*Test` 与 `StudyCancellationIT#concurrentSweepsKeepEachStudyCursorContiguous`。43 份 Surefire 报告含 416 项测试，无跳过，Java 类路径与 Python 共用的协议文件逐字节一致。
- WebUI 31 个测试文件、463 项通过，两种构建成功。Vite 提示普通版主包约 651 kB，超过默认 500 kB 告警线。
- 平台与四类 Worker 分别安装 wheel，依赖检查通过。用 `526e931` 的五个包分别在断网构建层验证四种 Worker，核对已安装源码、清单、导入、健康响应、退役入口与关闭行为。原生运行时使用原锁定基础镜像，上层覆盖本次构建的包。没有推送镜像。
- 本地复验入口见[开发与验证](../../README.md#开发与验证)和[必过工作流](../../.github/workflows/required.yml)。各组有交集，不能跨环境加总。

## 浏览器与运行时

- 两个页面打开同一份草稿。第二页把种子和轮数改为 7 和 2，第一页提交原预览得到 409。暂时返回 503 时表单保留运行名称且提交暂停。恢复后预览显示新参数。目录与历史旧请求延迟 9 秒，期间提交的新任务仍显示并进入轮询。
- 已恢复的高级草稿显示单题、种子 4、重复 2 轮。只读预览后清单仍为单题。原任务为已取消时，重新检查仍指向同一任务。另建空白草稿不会使它再次入队。任务和运行各从首 100 条加载到 103 条，第二页改名后返回列表仍保留新名称与已载入页。
- 人工勾选 2 项并填写替代证据理由和说明后更换审核人，显示 0/11，三个理由框均重新禁用。修改题干撤下旧审批表单。延迟 4 秒的质评回执和发现目标均无需重开，规则发现显示 15 个目标。发布选择从两道已批题降为一题，空选时禁用，确认后继题后回读只有新题和 `42 ms`。
- 用本地 HTTP 替身向固定版 RAG-Anything 的底层调用分别返回 `stop`、`length` 和 `done=false`。三份原生结果的回答均只有 `42 ms` 和相同流状态。只有正文时只允许诊断，正确性与支持度不可用。LightRAG 网关按本次唯一回答调用核对结束原因及正文。明确的原生截断或长度限制阻止答案判分。
- 固定 LightRAG `6eff0064` 与开发目标 `27c656d4` 使用不同的能力清单。固定版的健康响应没有图谱阶段能力声明，只验收 `naive`。容器启动、导入与关闭检查未运行模型。开发版 Mix 的既有演练见[路线记录](../ROADMAP.md#2026-12-24-开发验收记录)。

## 复测方法与成本

下文以 `683a419` 为对照。命令在已安装测试依赖的评测仓库根目录执行，Python 3.11.15。每个脚本只向临时目录写合成数据。分别从两处加载实现。制题脚本用 `b7cbfc0` 中的版本构造基线样本，与当前样本生成逻辑只差创建题目及答案时的两个 `editor` 参数，计数和断言相同。其余脚本用同一版本。临时目录还保存原生表的证明摘要。

```bash
set -eo pipefail
work="$(mktemp -d)"
base="$work/base"
mkdir "$base"
git archive 683a419 | tar -x -C "$base"
repo="$PWD"
scripts="$repo/platform/scripts"
table="$repo/adapters/lightrag/tests/benchmark_native_tables.py"
git show b7cbfc0:platform/scripts/benchmark_authoring_quality.py > "$work/quality-before.py"
for checkout in "$base" "$repo"; do
  (
    cd "$checkout"
    quality="$scripts/benchmark_authoring_quality.py"
    if [ "$checkout" = "$base" ]; then quality="$work/quality-before.py"; fi
    export PYTHONPATH="$checkout/platform/src:$checkout/platform:$checkout/adapters/lightrag/src"
    python "$quality" --rounds 5
    python "$scripts/benchmark_job_queue.py" --size 1000 --rounds 100
    if [ "$checkout" = "$base" ]; then
      python "$scripts/benchmark_history_reads.py" --baseline --rounds 100
      python "$table" large --repeats 5 | tee "$work/large.json"
    else
      python "$scripts/benchmark_history_reads.py" --rounds 100
      python "$table" large --repeats 5 --baseline "$work/large.json"
    fi
  )
done
```

### 批量质评和发布

每题保留两条 Gold 修订。表中前后值分别来自原版和本轮实现。每档以五轮取耗时中位数，另测一次 `tracemalloc` 峰值。共 30 个候选、310 个同伴位置及 30 个质量结论逐项一致，四档 `semantic_sha256` 各自相同。

| 候选 | Gold JSON 读取 | 目标快照读取 | 全部 JSON 读取 | 全部逻辑字节 | 中位毫秒 | Python 峰值字节 |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 2 | 16 → 4 | 4 → 1 | 45 → 23 | 207111 → 85141 | 13.449 → 9.950 | 943517 → 496077 |
| 4 | 128 → 8 | 16 → 1 | 215 → 41 | 843935 → 132455 | 39.243 → 15.392 | 960524 → 564607 |
| 8 | 1024 → 16 | 64 → 1 | 1323 → 77 | 3991911 → 240835 | 163.074 → 28.710 | 997191 → 727015 |
| 16 | 8192 → 32 | 256 → 1 | 9299 → 149 | 21741911 → 512603 | 940.108 → 56.409 | 1067955 → 1012193 |

同伴逐对比较和发送内容仍会随题量增长。读文件的次数下降不能用来推算模型延迟。另在评审中对照 `b79b090`，取 16 道已批题，每轮复制同一份发布前工作区，向正式发布接口发一次请求，回读成员和原生基准。三轮耗时中位数为 670.06 → 248.53 毫秒，另测 Python 峰值 11014781 → 10743239 字节。Case 与 Gold 修订读取从 7552 降至 128，单份最多从 104 降至 1。常驻断言见[首次冻结测试](../../platform/tests/rag_eval_platform/test_publication_recovery.py)。

### 稀疏原生表与合并单元格

独立进程测量三档。`proof_digest` 覆盖正向边、反向映射、诊断、验证收据和逐块边索引。三档摘要均与对照一致。Python 峰值与进程驻留峰值用不同方法采集，不能相加。

| 规模 | 对象 / 块 / 边 | 轮数 | 中位毫秒 | Python 峰值 MiB | 驻留峰值 MiB |
| --- | ---: | ---: | ---: | ---: | ---: |
| small | 25 / 4 / 36 | 25 | 9.136 → 8.696 | 0.384 → 0.313 | 70.77 → 66.81 |
| medium | 327 / 36 / 468 | 9 | 184.276 → 142.981 | 4.528 → 3.527 | 75.81 → 70.91 |
| large | 1446 / 120 / 2040 | 5 | 2183.422 → 754.071 | 19.453 → 15.036 | 93.33 → 84.97 |

补入父段落和表格联合失配回归后，各档另跑三次。大表中位耗时为 2005.08 → 882.35 毫秒，证明摘要仍相同。测量只覆盖映射工作。

### 历史目录与已验原件

每档构造 N 对已取消的 Job 和 Run、一项运行中任务以及两份可比较的结果。在 ASGI 进程内测量。文件次数和逻辑字节只计算从本地记录、计划和原件直接打开的文件，未计 SQLite 内部访问、目录枚举、页缓存或物理磁盘流量。

| 每次操作 | 1,000 条历史，次数 / 字节 | 10,000 条历史，次数 / 字节 |
| --- | ---: | ---: |
| 原件恢复，首次建索引 | 5013 / 6694952 → 2207 / 1496409 | 50013 / 66778952 → 20207 / 13637409 |
| 有索引的首屏 | 5013 / 6694952 → 203 / 144930 | 50013 / 66778952 → 203 / 144930 |
| 活动轮询 | 5013 / 6694952 → 1 / 904 | 50013 / 66778952 → 1 / 904 |
| 无待领任务时领取 | 1001 / 906904 → 0 / 0 | 10001 / 9060904 → 0 / 0 |

首屏增加一次查活动记录的请求。稳定轮询从六个请求变成一个，响应体为 906 字节。档位相同或重复打开时，单案例从 11 次 / 57518 字节降到 6 次 / 30288 字节，报告从 25 次 / 143654 字节降到 6 次 / 30288 字节，比较从 60 次 / 242560 字节降到 12 次 / 60576 字节。三种响应体仍为 17302、18809、26229 字节。展示和资格由回归测试另验。

每档 100 轮，取第 95 个顺序统计量，单位毫秒。并发同时释放案例、报告、比较和健康检查，从同一起点计时，整批为当轮最慢一项。

| 请求 | 1,000 单独 | 1,000 并发 | 10,000 单独 | 10,000 并发 |
| --- | ---: | ---: | ---: | ---: |
| 案例 | 2.116 → 1.672 | 14.075 → 5.319 | 2.636 → 1.618 | 13.159 → 5.962 |
| 报告 | 4.190 → 1.914 | 5.232 → 5.759 | 4.547 → 1.897 | 4.513 → 6.403 |
| 比较 | 5.791 → 2.935 | 11.680 → 7.049 | 6.661 → 2.955 | 10.989 → 7.787 |
| 健康检查 | 0.144 → 0.107 | 11.852 → 0.492 | 0.161 → 0.109 | 11.138 → 0.551 |
| 整批 | — | 14.075 → 7.049 | — | 13.159 → 7.787 |

**并发报告 P95 上升。** 线程池释放了事件循环，多个读请求也会竞争线程。加入实验索引后在其他测试并行时复测，两档并发健康检查为 1.050 和 0.732，报告为 9.869 和 8.296，整批为 13.436 和 10.671。两次文件次数相同。不能据此承诺线上尾延迟，也不能把吞吐收益外推到模型调用。

### 队列与恢复

- 1,000 个不同实验依次入队，历史 Job JSON 的打开次数为 499500 → 0。重启恢复为 1000 → 0，再提交第一项为 1000 → 1。无索引时首次重试需读 1001 次，包含重验选中的一项。100 轮竞争领取的 P95 为 69.512 → 3.944 毫秒，串行领取为 38.917 → 1.999 毫秒。
- 只有一个执行槽，租约 1 秒，第一次派发到 A，A 在 2 秒后返回 503，查询也返回 503。`7b17ca9` 的前两次派发都给了 A。修复后 B 的首次派发在 1021 至 1071 毫秒之间。连续掉线另测有效交接后的过期与主动中断，保留同登记未决调用及发布的对账顺序。
- 每个控制面副本的终态停止请求峰值为 32。释放一个失败请求后，第 33 项在一次样本中用 34 毫秒送达。重试耗尽时需要人工核查。该值受轮询周期与网络响应影响，见[控制面验证](../../control-plane/README.md)。

## Standards

依照原生观测契约、独立审核与授权边界检查。以下五项均已修复，前三项也影响 #70 或 #71 的功能验收。

1. **同一来源被当成重复文本。** RAG-Anything 的 `native_observation.py` 第 398、626 行现先校验父块、部件、序号和完整区间。父块和完整子片段可以各有映射，只计一个位置。另一处同文仍不确定。修复于 `b79b090`。
2. **两个见证同时失败时丢失诊断。** LightRAG 的 `canonical_provenance.py` 第 1557 行附近合并普通和表格见证失败。摘要与首个单元格同时失配时，该格指标为不可用、归因为不可观测，另一格保留满分。修复于 `b79b090`。
3. **实际编辑者被默认来源替代。** `authoring/workflow.py` 第 885、1098、3763 行在制题、改答案和写账本时保留对应操作者。当前作者无法自批，手工提交不能冒充提供方。修复于 `dc7367d`。
4. **纯文本被当作完整回答。** `contracts/observation.py` 第 896 行、`gateway_bridge.py` 第 38 行及两个原生适配器核对同次回答及终止证明。Hybrid 和 Closed-Book 也保留未知停止原因。修复于 `f1a213b`、`cf86097`。
5. **授权到期阻断终态清理。** `JobsController.java` 第 136、201 行重新核对操作者、终态、版本和请求重放。独立审批人可重试停止，不能恢复执行或披露。修复于 `7b17ca9`。

## Spec

首轮规格审阅中与 Standards 重合的三项见上文。以下十二项包括后续增量复核和交错顺序测试，均已补入回归。

| 问题 | 触发路径及修复位置 | 提交 |
| --- | --- | --- |
| #69 | 版本一中断、版本二发布后再重试版本一。`formal.py` 1743 固定原父版本，允许初始空值 | `d408e79` |
| #69 | 首次写入 Gold 在日志落盘前退出。`ledger.py` 902 忽略尚无修订的目录，保留有效账本校验 | `877bdb3` |
| #71、#75 | 新模型答案沿用旧 Gold 来源。`ledger.py` 537、989 记录实际生成方与配置，未修改的内容不转移作者 | `00f2246` |
| #83 | 重放已受理提交后遗漏轮询。`useRunHistory.ts` 156 起统一观察新提交与返回的原任务 | `e0dca4f` |
| #82 | 第二页改名被旧快照覆盖。`useRunHistory.ts` 136–153 按显示版本合并 | `e0dca4f` |
| #79 | 短租在交接确认前过期。`JobStore.java` 129、`JobService.java` 142 按代次确认，超时计入退避 | `c0ec3ae` |
| #79 | 已确认任务反复掉线。`JobStore.java` 223 按当前时刻重新排队，`JobService.java` 62 先安排同登记待查题次与发布的对账 | `d0d46fc` |
| #82 | 首屏 Job 已结束、Run 尚显示进行中。`useRunHistory.ts` 42–69 对已知矛盾项补读一次，不批量请求未加载历史 | `630426c` |
| #83 | 初始四类请求错序覆盖新任务或原工作区结果进入新文档。`background.ts` 57 和 `DatasetsPage.tsx` 822 起分别处理任务、取消与切换 | `630426c` |
| #83 | 已缓存工作区的旧目标或候选列表晚到。`DatasetsPage.tsx` 825–895 分别检查两份列表是否仍是初始值 | `dc07e4b` |
| #83 | 新质评被取消后，前一批慢回执使表单一直加载。`useCandidateReviews.ts` 78–112 只释放与本请求标记匹配的项 | `ecfcfc8` |
| #81、#83 | 同一条历史回执在单题和批量接口的过期判断不同。`workflow.py` 1464 复用目标准入，修订后均标记过期 | `526e931` |

## Simplification

以下六处移除并行实现或无效分支。第一项关系到权威数据来源。其余项目以避免同一规则多处维护为判断依据。

1. `workflow.py` 的审批路径不再从旧候选补造缺失的权威修订。复用账本保存的身份和批准记录。缺失当前修订须重新编制并核验，见 `dc7367d`。
2. `jobs.py` 97–108 要求传入运行仓库，去掉缺少依赖时跳过已发布原件复验的路径。测试和服务使用相同构造契约，见 `019bf28`。
3. `ledger.py` 989 的来源转换同时用于创建和修订，避免手工与生成通道推导不同的身份，见 `dc7367d`、`00f2246`。
4. `ledger.py` 981 统一派生 Case ID，批量与单题查找不再各自拼接。保留既有标识，见 `dc7367d`。
5. `workflow.py` 4219 删除发现目标转换中不使用的元数据，提供方记录仍归实际调用所有，见 `00f2246`。
6. `background.ts` 53 起统一前台任务选择及轮询，移除 `generation.ts` 的两套同义选择器。不同任务仍分别处理终态，见 `630426c`。

## Optimization

五处均有原始路径与回归依据。前文给出测量数据和未覆盖的成本。

1. `formal.py` 1798–1957 与 `ledger.py` 902 在一次发布决定中复用已核对的修订，消除反复遍历历史。代价是本次请求保留所选快照，见 `c1e61ef`。
2. `api.py` 将可能等待写锁的制题与发布交给线程池，阻塞期间健康检查可以先返回。并发争用仍须计入尾延迟，见 `6d2c337` 及[HTTP 隔离测试](../../platform/tests/rag_eval_platform/test_authoring_http_isolation.py)。
3. `workflow.py` 1349 与 `useCandidateReviews.ts` 78 用一次请求读取终态成功项。回执逐条验证，失败项仍从 Job 读取。单批响应随成功数增长，见 `47c6828`。
4. `TerminalStops.java` 17 起在领取前限制每副本在途请求，轮询与收尾共用 32 个槽位。其余到期记录可由其他副本领取，见 `7b17ca9`。
5. `jobs.py` 139 和 `storage/history.py` 按实验索引非终态任务，去掉入队锁内的重复全量扫描。写入要更新索引，异常恢复需重建，见 `019bf28`。

四轴均已执行。Standards 5 项，最严重为缺少完成证据仍判对。Spec 12 项，最严重为跨版本重试丢失原父版本。Simplification 6 项，最重要为移除候选补造账本。Optimization 5 项，最大风险为首次冻结反复读取修订。
