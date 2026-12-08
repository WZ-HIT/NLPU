# B 与 G2 的流程和结果比较

核查日期：2026-11-20。B 为 stage-c-bc-20261110-v1 中的静态事实 B，G2 为 g2-experiment-20261120-v1。B 共 90 个任务，其中 9 个复用 pilot；G2 为全部 90 个新运行。

## 1. 共同条件

原 30 个 Scrapy PR、22 个 base、OpenSpec/Spec Kit/cc-sdd 三方法，每组 90 个任务。逐项核验 target identity、labels_sha256 和 index_sha256 相同。输入不含目标实现 diff 或隐藏 gold；目标均为已有测试方法内容更新。模型 deepseek-flash/high，单任务 rollout 100000 token、2700 秒，控制器最大并发 3；B/C 的并发为合并控制器范围。两者都保留各 SDD 的规划阶段。

## 2. 实质差异

| 环节 | B | G2 |
| --- | --- | --- |
| TI | 原静态事实、依赖、维护信息，无生成式语义 | 统一静态 TI，新增 inputs、operations、environment_mock 三种确定性提取视图，无生成式语义 |
| 可检索字段 | 原 10 个静态字段＋5 类 maintenance | 原 10 个静态字段＋5 类 maintenance＋3 新视图，共 18 类 |
| 检索评分 | 原字段 BM25 引擎与人工权重 | 私有复用原评分引擎，采用四仓库校准权重；字段和统计范围也发生变化 |
| search 展示 | 默认 8 个输出单元及 6000 字节预算；最高 25 单元/12000 字节；按 cursor 续页 | 默认 20 个测试；--limit/--offset 续页；没有相同的统一返回字节预算 |
| 阅读入口 | 简短 show 卡片，按 facts/maintenance/sensitive/point/source 等展开，较长输出可分片 | menu 索引；show 第一页/第二页，也可 match 直接读取单字段；字段完整返回，可能很长 |
| 核对依据 | 任务＋静态事实，并要求核对当前 base 原始源码 | 明确只用任务＋TI/shared/tree，不核对原始测试或生产源码 |
| 关系信息 | 静态依赖与关系导航，没有独立的逐测试动态共享池或两层静态调用树入口 | complete-only 动态两层共享名单＋静态两层调用树 |
| 调查过程 | Agent 自由搜索、阅读、核对并修订候选；无强制种子或编号轮次 | 先选 1–5 个种子；首次提交冻结共享池；后续从该池或全库搜索调查、逐轮提交 |
| 调查记录 | decisions.py 单独记录已调查候选的支持、反证、未知信息和证据可见程度 | 轮次内记录 selected/excluded/pending 及简短理由，无独立 decisions.py 审计要求 |
| 终结与恢复 | contract.py save/finalize；要求正常结束；无 G 快照回收 | iteration.py commit/finalize；预算耗尽可回收最后有效快照 |

B 的静态关系导航也可能关联其他函数，但不能将其描述为 G2 的动态两层共享机制。G2 的静态调用树并非动态覆盖轨迹。两组都可以反复搜索和修改候选，B 不是只能判断一次。

权重例子：identity 从 B 的 8 改为 G2 的 7，facts.calls 从 4 改为 8，dependencies 从 2 改为 5。两者不是完全相同的检索条件。

B 原始 prompt 还明确提示“a missing annotation alone does not establish that the task requires one”；G2 选择种子的规则为任务明确或存在对应 TI 事实，种子与最终预测分离，最终仍需逐方法判断，但 prompt 中的具体反例和流程已不同。

## 3. 定位结果

宏平均对有正目标任务计算，失败按零分；全量为 29 PR×3=87 项。无正目标的 PR8067 三个任务不进入宏平均，其误报计入全任务微平均。

| 口径 | B 宏 P | G2 宏 P | B 宏 R | G2 宏 R | B 宏 F1 | G2 宏 F1 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 全部30 PR | 53.59% | 40.50% | 50.69% | 42.15% | 48.10% | 37.65% |
| 双方排除PR8017 | 54.42% | 41.90% | 50.72% | 42.74% | 48.80% | 38.91% |

| 口径/组别 | TP | FP | FN | 微 P | 微 R | 微 F1 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 全部/B | 174 | 394 | 909 | 30.63% | 16.07% | 21.08% |
| 全部/G2 | 113 | 692 | 970 | 14.04% | 10.43% | 11.97% |
| 排除8017/B | 135 | 235 | 870 | 36.49% | 13.43% | 19.64% |
| 排除8017/G2 | 93 | 172 | 912 | 35.09% | 9.25% | 14.65% |

全量：B 的宏召回高 8.54、宏 F1 高 10.45 个百分点。排除 PR8017 的双方三种 SDD 任务后：B 宏召回仍高 7.98、宏 F1 高 9.89 个百分点，差距不由 PR8017 一例解释。

排除极端 PR 后，G2 误报少于 B（172 vs 235），但正确预测也少（93 vs 135），导致微 precision 仍略低（35.09% vs 36.49%）、微 recall 明显低（9.25% vs 13.43%）。

## 4. 交付和成本口径

B 有 79 个协议成功交付、11 个失败；G2 有 24 个正常交付、54 个预算回收、12 个失败。78 与 79 的交付总量接近，但正常结束率不可据此视为接近。若把 G2 回收按旧规则算失败，其宏召回只有 20.12%，仍低于 B；这一重算只是同一运行的交付敏感性分析，不是模型消融。

B 90 个任务中 78 个有完整 usage，另 11 个缺失、1 个 partial/reconstructed；G2 24 个完整、66 个缺失。既有 token 合计或均值不能直接证明 G2 省成本；两者运行时点和工作流程也不同，cached_input 不能重复加到 input_tokens。

## 5. 可以得出与不能得出的结论

当前观察：B 在定位质量上优于 G2，且排除极端 PR 后仍然成立。G2 的更多信息入口和显式迭代，没有在本次结果中转化为稳定定位增益。

不能据此认定动态信息无效或某一权重有害：源码核对许可、TI 组织、字段、权重、返回预算、种子策略、记录要求和回收机制都同时变化。尤其应核查“B 可核对源码而 G2 不允许”的依据差异及单字段输出规模，而不是仅比较有无调用关系。下一步若要解释原因，应在相同依据和交付规则下做同期单因素控制。

## 6. 证据

- [独立汇总数据](/data2/wangzuohit/NLPU-experiments/test-intention/g2-experiment-20261120-v1/host-comparison/B-vs-G2-comparison.json)
- [B 冻结 prompt 生成代码](/data2/wangzuohit/NLPU-experiments/test-intention/stage-c-bc-20261110-v1/execution-root/sdd-bench/scrapy-sdd/batch/stages.py:499)
- [G2 冻结完整 OpenSpec prompt](/data2/wangzuohit/NLPU-experiments/test-intention/g2-experiment-20261120-v1/execution-root/experiment-artifacts/g-prompts/openspec.txt)
- [G2 实验方案](G2_EXPERIMENT_PLAN.md)
