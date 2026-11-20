# B0 / B1：在 B 的完整流程上只比较评分权重

用户指令：回到 B 系分支，新开分支；B0 重新运行 B；B1 将搜索评分换为同类 BM25 引擎与四仓库校准权重。研究目标是尝试超过历史 B 的指标，结果不预设。

新分支 `experiment/b0-b1-calibrated-bm25-20261120` 从 `experiment/test-intention` 的 `11b366a` 创建，独立工作区保留原 G/G2 未提交内容。context 仍位于原 NLPU 独立仓库，本次已从原位置读取；不复制到受控任务中。

## 固定条件

- 原 30 PR × OpenSpec / Spec Kit / cc-sdd，每组 90 个新任务，共 180。原 B 的 9 个 pilot 任务也重新执行，不复用旧预测。
- 运行代码、Prompt、模型运行配置来自历史 B 冻结根 `stage-c-bc-20261110-v1/execution-root`，不从 G2 的运行代码回退拼接。
- B0 的 22 base 材料逐文件及 manifest 与原 B 相同；B1 只修改 `search_view.py` 的评分权重及对应元信息。
- 保留 B 的 15 类静态检索字段、简短 show 卡片、原源码核对权限、独立 decisions 调查记录、save/finalize 与正常交付规则。
- 默认 8 个输出单元、6000 字节，最高 25 单元/12000 字节；游标和其他续页规则沿用 B。
- 不引入 G/G2 的新 TI 字段、menu、两层动态共享、两层静态调用树、种子、轮次或预算快照回收。
- deepseek-flash/high；每任务 rollout 100000 token、2700 秒；两组共用并发上限 3；一次正式尝试、不自动重试、仅使用现有余额、不充值。

## 唯一评分变化

| 字段 | B0 | B1 |
| --- | ---: | ---: |
| identity | 8 | 7 |
| path | 5 | 4 |
| owner | 5 | 2 |
| dependencies | 2 | 5 |
| facts.calls | 4 | 8 |
| facts.assignments | 2 | 4 |
| facts.assertions | 3 | 4 |
| facts.conditions | 1 | 2 |
| facts.mock | 4 | 1 |
| facts.parameters | 1 | 2 |

五类 maintenance 字段继续为 1。分词、BM25 公式、DF、平均长度、字面命中条件、精确整值匹配奖励机制和排序并列规则不变。B 的 snippet 选取也引用权重表，因此为它保留独立的原预览权重，避免评分实验同时改变命中证据的选取规则。检索 score 和排序允许变化；相同测试与查询的 snippet/卡片规则保持。

该权重来自四仓库 PR 宏平均单字段 Recall@100 归一化；包含本批 PR，因此属于回顾性校准，不作为独立泛化结论。

## 配对运行、验收与评价

每个 PR×SDD 两组相邻执行，使用固定种子 20261120 在 90 个配对块中平衡 B0/B1 先后各 45 个，保持原 PR 顺序。每种 SDD 一个队列，共三队列；同一 PR×SDD 的两组不重叠。

冻结 180 项 schedule、两份配置、22×2 材料及三份共享完整 prompt。构建两个全新 round，校验任务、base、SDD 初始内容和允许字段一致，执行 132 个无模型/无凭据容器探针（22 base×3 SDD×2 组）。用户本次指令已授权这两组实验，验收通过后自动派发。

sdd-results 分别展示 B0、B1。全部 180 项终态后才读取宿主标签并评分。主结果包含全部 PR 和失败；附加报告双方排除 PR8017 的敏感性分析。报告宏/微 P/R/F1、TP/FP/FN、完成率和 usage 完整性；缺失不补零。历史 B 仅为参照，B1-B0 是本批配对主比较，不保证必然提升。
