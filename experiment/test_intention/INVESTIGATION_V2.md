# TI 调查流程 v2

2026-11-16。此版本保留 D 组命名。`matched-intention-v2` 为同期 C 控制材料，
`dynamic-intention-v2` 为 D 材料。旧 v1 材料、调用方式、任务 prompt 和封存预测保留。
程序适用于已有相应 TI/动态证据的仓库；下面的 Scrapy 路径只是本实验的使用示例。

## 已实现的行为

- `shared ID` 首屏只列邻居 ID、96 字摘要、共享函数数和最低覆盖频率。默认仍为
  8 单位、6000 字节；最高 25 单位、12000 字节。顺序、成员和 complete-only 条件不变。
  `shared ID --with OTHER` 展开原来的完整双方路径、深度、执行实例和全部共享函数。
- `trace ID` 优先列实际 caller/callee 边和最多两条单实例最短路径示例，再列剩余边、
  节点和边界。路径示例不代表断言因果或关键错误路径。原有图记录一条不删，
  `--depth 0`、`--instance` 和分页仍可用，禁止跨实例拼接路径。
- `scope --kind KIND --path PATTERN` 按显式任务范围枚举源测试方法，并给出已有维护点计数
  和提取覆盖情况。没有现存注解的方法也保留；这对“新增注解”任务尤其重要。
  KIND 为 annotation/naming/construction/behavior/mixed/unknown。
  使用 `sensitive`、`point`、`maintenance` 和 `source` 核查具体静态维护点。
- 每个测试是否需要修改仍依据任务与方法内容判断。静态范围、调用、共享关系都不自动变成预测。
  没有完整动态证据表示未知；注解、命名、构造调用迁移先枚举静态范围，动态关系辅助补充。
  原 C 搜索字段、打分和排序不变；新版本有自己的游标，不能混用 v1 游标或 offset。

## 可审计的调查

使用原 SDD 的 planning 目录作为 `PLAN`，不要写入只读 TI 包：

```bash
python3 test-intentions/read.py --audit-directory PLAN shared 'TEST_ID'
python3 test-intentions/read.py --audit-directory PLAN shared 'TEST_ID' --with 'OTHER_ID'
python3 test-intentions/read.py --audit-directory PLAN source 'OTHER_ID'
python3 test-intentions/read.py --audit-directory PLAN scope --kind annotation --path 'tests/test_spider*.py'
python3 /run/sdd-public/investigation.py check --directory PLAN --group D
```

所有 TI 查询加 `--audit-directory PLAN`。stdout 保持有字节预算的原 JSON 页；stderr
返回 `audit_seq`。`.detect-progress/investigation.json` 保存实际查询时间、参数、分页位置、
可见邻居、输出字节和 SHA256。SHA256 对应不含 stderr 回执的页面。

`investigation.py record --directory PLAN` 从 stdin 接收一条 JSON：

```json
{"type":"task","kind":"annotation","requirement":"任务的具体要求","scope":["tests/test_spider*.py"],"static_reason":"为什么是这个范围；已枚举，或为何暂不枚举"}
{"type":"seed","id":"TEST_ID","trigger":"何时、依据什么将其视为候选","action":"query","reason":"检查可能遗漏的同类方法"}
{"type":"seed","id":"ANOTHER_ID","trigger":"检查源码后成为候选","action":"skip","reason":"具体跳过原因；缺轨迹不代表无关"}
{"type":"page","query_seq":2,"action":"stop","reason":"为何不继续 next_offset；包括预算限制"}
{"type":"neighbor","id":"OTHER_ID","seed":"TEST_ID","state":"checked","reason":"具体方法级结论","refs":["文件与行号、方法调查记录"]}
{"type":"neighbor","id":"LATER_ID","seed":"TEST_ID","state":"deferred","reason":"暂未调查的具体原因","refs":[]}
```

- task：记录任务类型、静态范围和执行/跳过理由。
- seed：D 的最终候选及调查记录中 selected/pending 的方法，要有 query 或 skip。
  query 必须有工具回执；实际查过不能声称 skip。
- page：shared 列表和 scope 有后页时记录 continue/stop；continue 必须存在实际续页回执。
- neighbor：每个完整展示的 shared 邻居记录 checked/deferred。checked 必须关联已有
  `decisions.py` 方法记录，且 exposure 为 source_expanded；deferred 不能直接入选。
  分片仍需续页或给出停止理由，不能把残缺对象当作已完整展示的邻居。

v2 的公开 finalize 和宿主 seal 均检查记录完整性；最终预测 JSON schema 不变。
查询回执是程序观察，理由、源码阅读和方法判断是自报信息；此记录不是防篡改日志，
也不证明模型真正理解或判断正确。C-v2 使用同一任务分类、静态调查和记录工具，
没有动态查询义务。新辅助程序位于公开 runtime，并随材料导出；不引入宿主标签。

## 导出与离线复现

```bash
python3 -B -m experiment.test_intention.investigation_bundle --source FROZEN_C_OR_D_V1 --output NEW_V2_BUNDLE
python3 -B -m experiment.test_intention.investigation_replay all --run FROZEN_D_RUN --c-materials FROZEN_C_MATERIALS --output NEW_REPLAY
python3 -B -m experiment.test_intention.investigation_acceptance --replay NEW_REPLAY --previous FROZEN_D_RUN
python3 -B -m experiment.test_intention.investigation_validation --run FROZEN_D_RUN --replay NEW_REPLAY --output NEW_PAIRED_PLAN
python3 -B -m unittest discover -s tests -p test_investigation_v2.py
```

导出使用独立副本，拒绝覆盖，校验父版本、全部证据文件和新清单。
无需重跑测试、重采轨迹或重新生成语义 TI。

回放分两阶段：先按原日志的查询和封存 D 最终候选（不筛正确种子）生成新页面，
保存 cohort/pages/materials 和哈希封条；随后独立 score 才读取宿主 gold。
原始查询保留实际 limit/预算，候选种子组固定每个种子一页，并单列显式 25 条的敏感性分析。
候选组旧首屏用前 25 条完整旧记录重建，展示行保持一致；页尾单位数仅为前缀单位数，
故其字节成本存在少数字节的页尾差异，不能拿它统计完整邻居总量。

## 本次离线结果

完整回放目录：
`/data2/wangzuohit/NLPU-experiments/test-intention/investigation-v2-offline-20261116-v2/`。
此前 `...-v1/` 为封条前中断的导出，标记 ABANDONED，不作为结果。

22 个 base，共 44 份 C/D 新材料；618 个页面回放记录。
指标按 PR × SDD × 邻居去重，不能理解为独立 PR 数或整个仓库的唯一测试数。

| 范围 | 旧首屏 | 默认 v2 首屏 |
|---|---:|---:|
| 原始 71 次 shared 查询：可见唯一邻居 | 135 | 335 |
| 其中正确邻居 | 9 | 21 |
| 其中旧 D 仍漏报的正确邻居 | 3 | 4 |
| 页面总字节 | 279,102 | 123,687（减少 55.68%） |
| 全部 513 个封存候选种子：可见唯一邻居 | 466 | 934 |
| 其中正确邻居 | 52 | 87 |
| 其中旧 D 仍漏报的正确邻居 | 7 | 25 |
| 页面总字节 | 2,197,717 | 1,003,555（约减少 54.34%） |
| 原始 29 次 trace：首屏有直接调用边 | 13 | 27 |

原始查询新增可见的 12 个正确邻居中，仅 1 个是当前漏报：PR8020 / Spec Kit 的
`tests/test_downloaderslotssettings.py::test_none_slot_with_priority_queue`，原排序第 4 名。
其余新增可见正例已被原 D 找回。全部候选种子组新增可见漏报 18 个，其中 16 个位于
PR7968 的 OpenSpec / Spec Kit 两项任务，机会仍然集中。

首屏字节减少，待判断邻居却增加：原查询多 200 个、全候选种子组多 468 个。
这会增加后续方法核查的潜在成本，不能仅凭首屏字节宣称 token 或总工作量下降。
`trace` 总字节从 64,577 增至 82,213（+27.31%），换取更直接的结构信息。

原始查询显式 25 条页面可见 25 个正确邻居，但仍只有 4 个当前漏报，总字节达
309,404；相比默认 v2 没有增加可见漏报。全候选种子组的 25 条页可见当前漏报 69 个，
同时要面对 2,054 个去重邻居和约 250 万页面字节。因此保留默认 8 条、按需续页。
完整 `--with` 路径、审计回执/记录、后续 TI 与源码阅读成本均未算入上述页面字节。

这些是“可见性”和“阅读量”结果，不是新预测 Precision/Recall，更不是模型 token。
同一批 30 PR 已用于设计，后续同期复跑应标记为开发集验证；独立泛化证据需要另冻留出范围。

## 同期验证安排

`/data2/wangzuohit/NLPU-experiments/test-intention/investigation-v2-paired-plan-20261116-v1/`
封存了 30 PR × 3 SDD × C/D = 180 项计划和六份英文完整任务 prompt。
同一 PR/SDD 内 C/D 配对，固定随机种子 20261116，交错组别顺序；不复用旧预测。
模型、effort、单项 rollout、超时、尝试次数和并发继承旧冻结协议。
C/D 共享维护任务分类与静态调查，D 额外使用动态页面和共享调查策略；因此比较的是
动态材料与调查策略的组合效应，不能拆称为仅调用图表示的净效应。

目前仅离线计划，未启动模型、未准备新的正式执行 round。启动前要冻结隔离运行目录、
核对配对输入/公开工具、运行无模型验收并绑定 runtime/provider 版本。
复用的只有相同 base 派生 TI/图；回放页面、旧候选、漏报清单、gold 和项目 context 不进入 Agent 输入。
正式评估保留失败项，按 PR 聚类配对分析；token 缺失不补零，缓存输入作为输入的子集。

## 验证范围与已知限制

- 新增测试覆盖紧凑分页、`--with` 一致性、单实例路径、全图记录保留、无注解方法枚举、
  审计回执、跳过/续页/邻居状态和公开 finalize/宿主 seal 检查。
- 原 D、matched TI、Detect P0、matched completion 相关回归通过。
- 扩大的 `test_*detect*.py` 检查中 58 项通过，3 项旧 production-guard 指标测试报错：
  既有 `batch/runs` 软链接指向 `/data2`，未修改的 result_view 路径检查返回
  `RESULT_VIEW_PATH_ESCAPE`。本次不修改或迁移原实验目录以绕过该检查。
- 真实材料验收逐一校验 44 个包的文件清单、C/D 静态库与排序、全部图/覆盖哈希，
  独立重算共享邻居顺序与 trace 记录等价性。机器证据见回放目录 `acceptance.json`。

没有修改正式 context，没有发布到远端。
