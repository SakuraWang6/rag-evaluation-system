# 公开开发划分的导入验收

2026-12-24 使用 `public-docx-projection/5` 离线预览两份官方开发文件。QASPER 的 1,005 题中保留 320 题，TAT-QA 的 1,668 题中保留 413 题。预览只统计转换和证据可用性，未调用模型、评分、读取官方测试划分或发布套件。下列材料及其关联文档家族均须从[正式留出研究](HOLDOUT.md)中排除。

| 输入 | 原始条目 | 问题 | 通过复验的投影 | 投影题数 | 排除题数 |
| --- | ---: | ---: | ---: | ---: | ---: |
| QASPER v0.3 dev | 281 篇论文 | 1,005 | 184 篇 | 320 | 685 |
| TAT-QA dev | 278 个表文上下文 | 1,668 | 211 个上下文 | 413 | 1,255 |

在 Python 3.11.15 和 3.12.12 中分别重建，两份[聚合输出](public-dev.json)逐字节一致。与第 4 版的 466 题相比，财报保留题数净减少 53 道。币种冲突增加 28 题，标注冲突增加 19 题，Gold 歧义增加 6 题。另有两类净变化相抵，运算对象量纲不相容增加 4 题，百分比量级冲突减少 4 题。各项表示分类计数变化，同一题的排除原因可能随核验顺序改变。

[聚合结果与摘要](public-dev.json)保留来源版本、文件校验值、排除原因、复验结果和候选对应表摘要。[预览脚本](../../platform/scripts/inspect_public_dev.py)将两份输入明确标为公开开发材料（`synthetic=false`）。[投影身份](../../platform/src/rag_eval/datasets/public_release.py)绑定转换版本、来源元数据、来源标识和完整的入选题目、答案与证据。修改其中任何一项都要重新生成身份，已发布记录保留原样。

复验时从固定原始字节重建 DOCX，核对对象映射、Canonical 一致性报告、问题、Gold 和 Release 摘要。临时目录在脚本退出时销毁。通过复验仅表明投影与这些输入一致。原始财报的归属和许可仍需保管员审核。

## 哪些证据可用

- QASPER 投影的 320 题均有段落证据，其中 53 题带否定范围。排除主要来自标注冲突（581 题）和证据无法映射（68 题）。同义答案需要审核后列出等价类。
- TAT-QA 投影中 350 题有段落证据，159 题有表级证据，两者可重叠。原始标注未提供本协议所需的逻辑单元格坐标，单元格级证据覆盖为 0。表级定位不能作为单元格命中。
- TAT-QA 排除项包括缺少单位 679 题、Gold 歧义 231 题、百分比量级冲突 179 题、币种冲突 28 题、标注冲突 20 题、缺少量级 20 题、会计正负号冲突 10 题、运算对象量纲不相容 9 题、分母冲突 5 题、金额被用作百分比 1 题。另有 39 题无法复核推导，这些题同时列在排除和待审核记录中，统计排除题数时只计一次。量纲冲突可沿私有排除记录中的题目标识和证据路径核查。
- 两个领域均未用模型成绩筛选问题。投影题数不能用作留出样本量或回答成功率的分母。

## 财报独立性

原始 278 个上下文都缺少 `report_id`，包括通过投影复验的 211 个。作为复核线索，使用扩展数据集 [TAT-DQA](https://nextplusplus.github.io/TAT-DQA/) 开发划分中的 274 个上下文比对同批问题。按每组 6 题的完整多重集合比对题干、答案、答案类型、量纲和推导，只保留两侧唯一匹配的组，忽略问题顺序和 UID。

269 个上下文获得候选对应，涉及 118 个源文件名，其中 75 个文件名对应多个上下文。9 个上下文未匹配。匹配只说明两组标注相同，仍须核实 PDF 原件及其版本。**当前获得保管员确认的映射为 0。** 全部 278 个上下文继续隔离。工具不写入 `report_id`，也不把文件名当成独立报告。

保管员需复核源文件、财年、修订版、多个页面与近重复关系。确认后保留原始摘要，给修订文件另设版本与摘要，补入经核验的 `report_id` 和家族别名。先在受控目录[登记开发接触并核验分区](../../platform/docs/BENCHMARK_AUTHORING.md#reserve-families-before-development)，再考虑新的独立材料。缺少原件、归属、权利、Gold 或独立授权时，维持封存。

## 复现

需要已按[项目首页](../../README.md)安装的平台环境。下面只下载开发文件及其所在的官方归档。QASPER 的归档包含 train，脚本只取校验过的 dev 成员。脚本会在导入前校验所有输入，拒绝替换版本和指定其他划分。请在仓库根目录执行。

```bash
umask 077
DIR=$(mktemp -d)
curl -fLsS https://qasper-dataset.s3.us-west-2.amazonaws.com/qasper-train-dev-v0.3.tgz -o "$DIR/qasper-train-dev-v0.3.tgz"
curl -fLsS https://raw.githubusercontent.com/NExTplusplus/TAT-QA/870accc41953dcde885aabeb963d94aabdc0fbc3/dataset_raw/tatqa_dataset_dev.json -o "$DIR/tatqa_dataset_dev.json"
curl -fLsS https://huggingface.co/datasets/next-tat/TAT-DQA/resolve/bc46208b22f0bfe47152c98fd0938d238ce868c2/tatdqa_dataset_dev.json -o "$DIR/tatdqa_dataset_dev.json"
.venv/bin/python platform/scripts/inspect_public_dev.py "$DIR" > "$DIR/summary.json"
cmp docs/research/public-dev.json "$DIR/summary.json"
```

需要人工核对时，在脚本命令末尾加 `--review-links "$DIR/links.json"`。这是私有的开发候选表，权限 0600，只新建、不覆盖，不写入公开摘要。工作完成后按本地保管要求处理临时目录。日常开发、演示和压测使用仓库中另行编写的 10 道合成题。

## 来源与署名

- Dasigi 等，[QASPER](https://huggingface.co/datasets/allenai/qasper)，[数据集论文](https://aclanthology.org/2021.naacl-main.365/)。开发文件来自 v0.3。
- Zhu 等，[TAT-QA](https://nextplusplus.github.io/TAT-QA/)，[数据集论文](https://aclanthology.org/2021.acl-long.254/)，[固定版本及许可](https://github.com/NExTplusplus/TAT-QA/blob/870accc41953dcde885aabeb963d94aabdc0fbc3/README.md#license)。
- NExT，[TAT-DQA 数据卡](https://huggingface.co/datasets/next-tat/TAT-DQA/tree/bc46208b22f0bfe47152c98fd0938d238ce868c2)，仅用开发 JSON 生成复核线索。

数据集元数据标明 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)。本项目进行了格式转换和聚合检查。文章及财报的原始权利须另外核实，仓库不附上游文档、问题、Gold 或私有候选表。
