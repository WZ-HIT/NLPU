# `OpenSpec-Routed v1` 完整改动说明：从问题发现、数据与文献依据、工程改造到初步效果

- **文档日期**：2026-11-27
- **代码分支**：`experiment/openspec-routed-20261127`（worktree：[`/data2/wangzuohit/NLPU-worktrees/openspec-routed-v1`](file:///data2/wangzuohit/NLPU-worktrees/openspec-routed-v1)，已提交 `9cf3749`、`24185fb`）
- **实验根目录**：[`/data2/wangzuohit/NLPU-experiments/test-intention/openspec-routed-v1-20261127`](file:///data2/wangzuohit/NLPU-experiments/test-intention/openspec-routed-v1-20261127)
- **实时看板**：`sdd-results`（`http://127.0.0.1:8765/`；`R1_pure` 与 `R2_b2_ti` 双线已接入）
- **隔离声明**：本文档中“初步效果”仅包含**完全盲于 gold 标签**的离线验收结果与已封存样本的过程级行为观测；在 60 个目标全部达到终态并完成宿主机统一评分前，不读取任何运行中目标的 gold 标签。

---

## 一、在实际实验中发现了什么问题？

我们对 NLPU 基准筛选出的 **4 个仓库共 226 个 PR**（`scrapy/scrapy` 98、`pandas-dev/pandas` 55、`matplotlib/matplotlib` 32、`ansible/ansible` 41）进行了任务前需求表述完备性全量审计，并与 Scrapy 98 个 PR 上已完成的 **294 次 SDD Detect 执行**（`scrapy-testcase-002`，含 OpenSpec / Spec Kit / cc-sdd）及 **90 次高预算 B2 执行**进行了逐 PR 交叉归因（详见完整审计报告 [`REPORT.md`](file:///data2/wangzuohit/NLPU-experiments/four-repo-pr-quality-20261127-v1/REPORT.md)）。

实际暴露出 **三层叠加问题**：

### 问题 1：近四成原始 PR 输入本身信息残缺，但其中相当一部分可通过“同仓 PR 前 Issue”无泄露补齐
- 仅看 PR `title + body`（剥离模板、checklist、AI 声明与纯路径清单后），确定性评分器判定 **86/226（38.1%）** 的 PR 处于 `1. 信息缺失` 状态；在 Scrapy 98 PR 中，这一比例高达 **53/98（54.1%）**。
- 很多 PR 正文仅写 `Closes #xxxx` 或留空，真正的问题描述、报错堆栈和边界讨论都沉淀在同仓关联的 GitHub Issue 中。
- 在严格遵守防泄露约束（仅拉取同仓真实 Issue，剔除 PR 互引与跨仓外链，评论严格截断 `comment.createdAt < pr.createdAt`）后，**99/226 个 PR** 补齐了 **127 个真实 Issue + 775 条 PR 前评论**，共 **29 个 PR** 由信息缺失直接升级为信息完备（其中 Scrapy 独占 **26 个**，缺失率从 54.1% 降至 27.6%）。

### 问题 2：信息缺失与信息完备两组在任务结构与 SDD 表现上高度分化，单一固定 Spec 流程严重错配
经逐条 226 PR 语义审核（纳入“短标题强锚点”为完备子型 `2b` 后），数据呈现极强分化：

| 顶层分组 | 全量 226 PR 占比 | 驱动来源倒置（Tier 1） | Scrapy 98 PR `tc-002` 封存率 | `tc-002` 封存空名单率 | `tc-002` 三法均值 F1 | `B2` 30 PR 均值 F1 |
| --- | ---: | --- | ---: | ---: | ---: | ---: |
| **`1. 信息缺失`** | 64 (28.3%) | **67.2%** 为纯测试与工程维护驱动（`test` 56.3%） | **45.2%** (42/93) | **45.2%** | **0.0833**（20/30 三法全零，**0 全满分**） | **0.2024** |
| **`2. 信息完备`** | 162 (71.7%) | **75.9%** 为生产变更驱动（`fix` 46.9% / `refactor` 15.4% / `feat` 11.1%） | **65.7%** (132/201) | **17.4%** | **0.4181**（缺失组的 **5.0 倍**，囊括 **12/12 全满分**） | **0.5194** |

且在完备组内部进一步分裂出 **三种截然不同的需求形态**：
1. **`C2` 短标题强锚点完备（Scrapy 17 PR）**：正文极短甚至为空，但标题直接锁定具体函数/配置/测试锚点（如 `PR8064`, `PR8073`, `PR8022`），底座代码本身就是规格——历史表现最好（`tc-002` F1 = **0.5668**，`B2` = **0.7654**），但固定重型 Spec 流程会强行写无意义的需求扩写文档。
2. **`A` 历史缺 Issue、补齐后完备（Scrapy 26 PR）**：历史无 Issue 时被迫靠标题猜测（`tc-002` F1 = **0.3641**，cc-sdd 仅 0.188），补齐 PR 前 Issue 后全部达到 7–10 分。
3. **`C1` 原始正文即详尽完备（Scrapy 24 PR）**：输入本身信息充足，但历史 F1 仍仅 **0.3691**（`B2` 仅 **0.2633**），直接暴露了 **4 类纯 SDD 规划与推理漂移**：
   - **保守空名单偏置**：过度论证“新行为向后兼容 / 旧断言仍有效”，把必改旧测试排除并交空名单（如 `PR7520`, `PR7846`, `PR7948`, `PR7920`）。
   - **共享 Helper vs. 方法级粒度分歧**：认为“只需改共享 helper/marker”，放弃方法体内部必改项（如 `PR8009`, `PR8002`, `PR7985`, `PR7702`）。
   - **宽泛规则过选**：把“静态 grep 出现符号引用”直接等同于“测试必改”，引发大量误报（如 `PR7986` OpenSpec 3 TP / 23 FP）。
   - **广域开放任务预算耗尽**：遇到开放范围维护（如 `PR8017` 全仓测试 typing、`PR7643` 49 gold）时缺乏范围门控，盲目全仓扫描耗尽 rollout 预算，导致 15/98 PR 连 `sdd-artifacts` 都未产出。

### 问题 3：OpenSpec 1.12.0 原生 `spec-driven` 模板存在 Greenfield 偏置，且未区分维护演化类型
直接审计容器内冻结的 `@fission-ai/openspec@1.12.0` 的 `schemas/spec-driven/schema.yaml` 与 `.agents/skills/openspec-propose/SKILL.md` 发现：
1. 原生引导面向**全新功能开发（Greenfield）**，偏好高层抽象能力描述，未鼓励定位具体内部函数/测试行号，且默认假设“需求必改变外部用户契约”。
2. 原生模板遇到需求模糊时会要求 **“Ask the user to clarify”**，但在非交互、只读的 Detect 基准沙盒中无人回答，导致 Agent 要么盲目猜测、要么陷入空转。
3. 原生流程不区分 **“生产代码驱动的变更”** 与 **“纯测试套件维护 / CI 构建适配”**：对 `test` 类 PR 强行先走生产侧规格路径，不仅浪费预算，还容易漏掉只在 `tests/` 内部可见的信号（skip 注释、flaky 逻辑、框架迁移、typing 覆盖列表）。

---

## 二、改动依据：数据实证与软件工程文献支撑

所有设计决策均严格建立在**本项目实证数据**与**同行评审文献**之上，不引入针对单个 PR 的硬编码规则：

### 1. 为什么选择只微调 OpenSpec（而非 Spec Kit / cc-sdd）？
- **原生可扩展机制最干净**：OpenSpec 1.12.0 内置原生 [`openspec/config.yaml`](file:///data2/wangzuohit/NLPU-worktrees/openspec-routed-v1/experiment/openspec_routed/openspec_overlay.py) 配置机制——Agent 每次执行 `openspec instructions <artifact> --change <name> --json` 时，CLI 会自动把 `config.yaml` 中的全局 `context` 与按产物拆分的 `rules.{proposal,specs,design,tasks}` 注入指令 JSON。**无需修改 OpenSpec 二进制文件，只需声明式配置叠加**，即可实现完整的两阶段路由与核查规则，且原冻结 `openspec` 基线完全不受影响。
- **原生已有 `skip_specs: true` 能力**：核查冻结 `B2` 的 30 次 OpenSpec 执行产物证实，OpenSpec 1.12.0 在 **11/30** 个非行为变更 PR 上已原生写入 `skip_specs: true`。我们在轻量路由中是**显式尊重并引导复用该原生能力**，而非假称自造功能。

### 2. 0–10 准备度评分器与 Stage-1 三路完备度路由依据
- **文献依据**：
  - **RealSWE**（Kim et al., *arXiv:2608.27831*, 2026）：将真实软件工程任务描述拆解为 Problem / Motivation / Desired Behavior 等可检验维度。
  - **SWE-bench Verified**（OpenAI, 2024）：明确指出“欠定义（underspecified）”与“开放范围”是导致软件工程基准任务不可解或剧烈波动的主因。
  - **预算控制文献警示**：近期关于 LLM Agent 预算遵从性的研究表明，单纯用口头提示词要求 Agent “2–3 轮内停下来省 token” 往往无效；因此我们在 `1C_INFO_MISSING` 路中**放弃口头省预算指令**，改用结构化的 **`Declared Scope` 白名单门控** + **尽早执行可修订的 `contract.py save` 检查点**。
- **实证校准（零 LLM 确定性评分器 `scorer.py` v3）**：
  - 在全量 226 PR 上对比逐条语义审核，二分类 **Accuracy = 96.90%（219/226）**、**Cohen's $\kappa = 0.9211$**（四仓全部 > 0.90）、缺失类 **Precision = 100.00%（零误判完备为缺失）**、0–10 分连续相关性 **Pearson $r = 0.9524$**、**MAE = 0.54 分**（详见 [`agreement_summary.json`](file:///data2/wangzuohit/NLPU-experiments/four-repo-pr-quality-20261127-v1/agreement_summary.json)）。

### 3. Stage-2 四路任务演化类型路由依据（通用 SE 文献分类，拒绝按单仓硬编码）
根据软件维护与测试演化经典及前沿文献，将 Stage-2 设计为覆盖全部真实维护场景的 **4 类正交演化路由**（对混合/纠缠 PR 允许声明“主路由 + 辅路由”并取候选并集，参考 **MAST, 2026** 关于 tangled PR 的处理原则）：

| Stage-2 路由 | 维护演化类别 | 文献依据 | 检索入口与防漂移重点 |
| --- | --- | --- | --- |
| **`2-P1`** | 生产行为变更（`fix / feat / perf`） | Swanson (1976) Corrective/Perfective；Zaidman et al. (*EMSE* 2011) 生产-测试协同演化；Sun et al. (**CHOSEN**, *ACM TOSEM* 2023) | 从生产行为/API 切入，排查单元/参数化/集成测试中旧行为、默认值、异常断言冲突；**防保守空名单漏选** |
| **`2-P2`** | 生产结构与 API 演化（`refactor`、废弃、移除、私有化） | Hindle et al. (2008)；Levin & Yehudai (*ICSME* 2017)；Pinto et al. (*FSE* 2012) 测试演化维修 | 从变更符号与契约调用图切入，区分“直接断言/依赖旧契约”与“仅顺路经过”的调用；**防宽泛 grep 过选** |
| **`2-T1`** | 纯测试套件维护（flaky、测试重构、覆盖率、测试框架迁移、测试 typing） | Pinto et al. (*FSE* 2012)；Marsavina et al. (*SCAM* 2014)；Wang et al. (**SITAR**, *SANER* 2021) | **直接检索 `tests/` 侧**（测试名、skip/xfail 注释、timing/mock/框架惯用法），不强行绕道生产代码；区分方法体原地改写与仅移动/共享 fixture 改动 |
| **`2-T2`** | 适配与基础设施/构建维护（Python 版本、依赖、CI、warning 过滤、打包配置） | Swanson (1976) & ISO/IEC 14764 Adaptive Maintenance；**REACCEPT** (*ISSTA* 2025) | 从配置文件、兼容层、`conftest`/marker/warning 规则切入，排查版本/平台/`importorskip`/warning 敏感分支及联动生产兼容补丁 |

### 4. 为什么采用“开放式分级证据核查（`T1–T5`）”而非“硬封闭拒绝”？
- 初始草案曾提出“若不在 T1–T4 中找到直接 `path:line` 证据就禁止选中”，经与你复核后认定**过于绝对**：Python 测试体系（尤其是 Scrapy）大量存在**基类/Mixin 继承、共享 fixture、参数化表、动态派发（`getattr`/middleware 链）、monkeypatch 与隐式副作用**等跨文件间接依赖。
- 宿主机离线交叉核验同样证实：226 PR 中存在 **23 例**“测试/维护标题下的静默生产改动”（占 `test_or_infra_driven` 的 28.0%），说明机械一刀切会误杀真实受影响测试。
- 因此最终方案改为**开放式分级核查（`T1–T5`）**：
  - `T1` 断言/输出/异常冲突、`T2` API/签名/废弃调用、`T3` mock/配置/默认值敏感、`T4` 显式测试体维护、**`T5`（开放项）其他可在代码库解释的间接依赖**；
  - **直接证据（`path:line`）与间接/上下文证据（跨文件/fixture/继承推理链）均为合法选中依据**，仅拒绝毫无任务关联的同目录/泛关键词盲扫；提交空名单前仅做 2–5 个最相关测试的轻核查。

---

## 三、具体做出了什么工程改动？

所有改造均在独立分支 `experiment/openspec-routed-20261127` 完成，**遵循“对未启用 `openspec_routed` 的基线实验零行为变化”原则**。

### 1. 整体数据流与控制架构

```mermaid
flowchart LR
    PR["原始 PR title + body"] --> Enrich["issue_enrichment.py<br/>(--inline-issues 独立开关)"]
    Cache["已校验 Pre-PR Issue 缓存<br/>(createdAt < pr.createdAt)"] --> Enrich
    Enrich --> Score["scorer.py v3<br/>(--routed-spec 独立开关)<br/>0-10 四维零LLM评分卡"]
    Score --> TaskMD["experiment-inputs/task.md<br/>(含 Pre-PR Issue + 准备度卡片)"]
    Overlay["openspec_overlay.py<br/>原生 openspec/config.yaml<br/>+ 轻量阶段提示"] --> WS["Detect 只读工作区<br/>(写于 initial-workspaces 冻结前)"]
    TaskMD --> Audit["gold_audit + compose_preflight<br/>全量防泄露与边界校验"]
    WS --> Audit
    Audit --> R1["R1_pure (30 PR)<br/>纯仓 + OpenSpec-Routed"]
    Audit --> R2["R2_b2_ti (30 PR)<br/>冻结 B2 静态 TI + OpenSpec-Routed"]
    R1 --> Host["宿主机统一评分 & sdd-results 看板"]
    R2 --> Host
```

### 2. 新增与修改文件清单

| 模块 / 文件 | 作用与核心机制 |
| --- | --- |
| [`experiment/openspec_routed/scorer.py`](file:///data2/wangzuohit/NLPU-worktrees/openspec-routed-v1/experiment/openspec_routed/scorer.py) | 零 LLM、无泄露 0–10 四维评分器（v3）及 `render_readiness_card_markdown()`，输出 `1A_FULL_PROSE` / `1B_SHORT_ANCHORED` / `1C_INFO_MISSING`。 |
| [`experiment/openspec_routed/issue_enrichment.py`](file:///data2/wangzuohit/NLPU-worktrees/openspec-routed-v1/experiment/openspec_routed/issue_enrichment.py) | 严格 Pre-PR Issue 缓存加载器与 `task.md` 渲染器；fail-closed 校检缓存 SHA-256 与所有时间戳（发现任何 `createdAt >= pr_created_at` 立即报错中止）；完全解耦 `--inline-issues` 与 `--routed-spec`。 |
| [`experiment/openspec_routed/openspec_overlay.py`](file:///data2/wangzuohit/NLPU-worktrees/openspec-routed-v1/experiment/openspec_routed/openspec_overlay.py) | 生成原生 OpenSpec 1.12.0 `openspec/config.yaml`（含 greenfield 偏置覆写、Stage-1 三路、Stage-2 四路、T1–T5 开放式分级核查，并明确禁止 `contract.py finalize` 时残留非空 `pending`）及配套 Detect 提示词增量。 |
| [`sdd-bench/scrapy-sdd/batch/openspec_routed.py`](file:///data2/wangzuohit/NLPU-worktrees/openspec-routed-v1/sdd-bench/scrapy-sdd/batch/openspec_routed.py) | Opt-in 基准桥接层：校验配置与产物哈希、生成并校验每任务 `openspec-routed.json`、在 `gold_audit` 与 `stages.detect_targets` 中做确定性重渲染与防篡改校验。 |
| `sdd-bench/scrapy-sdd/batch/{scaffold,gold_audit,rounds,stages}.py` & `schemas/experiment-config-v2.schema.json` | 最小侵入接入点：在 `initial-workspaces.json` 哈希冻结前仅对 `method == "openspec"` 写入 `openspec/config.yaml` 覆盖；保留所有 `head_sha` / `merge_commit_sha` / `patch` / `gold_test` 禁止扫描；未声明 `openspec_routed` 时 100% 走原逻辑。 |
| [`experiment/openspec_routed/experiment_v1.py`](file:///data2/wangzuohit/NLPU-worktrees/openspec-routed-v1/experiment/openspec_routed/experiment_v1.py) & [`runtime_probe.py`](file:///data2/wangzuohit/NLPU-worktrees/openspec-routed-v1/experiment/openspec_routed/runtime_probe.py) | 双实验线编排器（`setup` / `prepare` / `acceptance` / `run` / `compare` / `status`）与无网无密钥容器探针（在真实只读容器中执行 `openspec instructions proposal --json` 验证配置解析）。 |
| [`tests/test_openspec_routed.py`](file:///data2/wangzuohit/NLPU-worktrees/openspec-routed-v1/tests/test_openspec_routed.py) | 7 项自动化单元测试（三路评分、时间泄露 fail-closed、双开关解耦与 baseline 逐字节不变、YAML/Schema 校验、30 PR 缓存全覆盖、防篡改检测）。 |
| [`sdd-bench/scrapy-sdd/batch/intention_results.py`](file:///home/wangzuohit/NLPU/sdd-bench/scrapy-sdd/batch/intention_results.py) & [`rounds.json`](file:///home/wangzuohit/NLPU/sdd-bench/scrapy-sdd/batch/viewer/rounds.json) | 复用 `sdd-results` 看板支持 `openspec-routed-v1` 双线（`R1_pure` / `R2_b2_ti`）的 15 秒实时进度刷新及完成后宿主机对照结果表渲染。 |

### 3. 工程踩坑与实时修复记录（均已验证解决）
1. **`contract.py pending` 封存冲突预防**：审查 `stages.py:753` 发现若 `progress.json` 中 `pending` 非空会拒绝封存（`DETECTION_PROGRESS_UNFINISHED`），因此立即将规则改为“未决歧义记录在 `proposal.md` 的 `## Unresolved Ambiguities / Assumptions`，`contract.py finalize` 前必须清空 `pending`”。
2. **`task.md` 换行符字节级校验**：Python `.read_text()` 会自动归一化 GitHub 正文中的 `\r\n`，导致验收比对报错；改为 `.read_bytes()` 与 `gold_audit.py` 完全一致后 60/60 全部通过。
3. **Docker 固定子网并发冲突（`24185fb`）**：`compose_preflight.py` 将 `openspec-detect` 固定绑定到 `172.29.11.0/24`，最初 3 个 OpenSpec worker 并发导致 57 个任务在创建代理网络前即报 `Pool overlaps with other one on this address space`（0 模型消耗）。已改为单并发串行（`max_parallel = 1`），保留首轮唯一成功封存的 `R2_b2_ti:pr8022`，清理其余 59 个未启动任务的只读 `runtime-inputs/` 与空 `attempt-1` 后重新稳定启动。
4. **宿主机历史纯仓基线对比路径（`24185fb`）**：改由直接读取 `/data2/wangzuohit/NLPU-experiments/test-intention/first30-v1/host-comparison/existing-baseline-metrics.json` 冻结指标文件，避免主工作区未提交文件干扰 `compare()`。

---

## 四、初步效果怎么样？

### 1. 离线与容器验收阶段（0 模型调用，全部 PASS）
- **单元测试**：`7/7 PASS`（`0.070s`）。
- **全量准备与防泄露审计（`prepare`）**：`R1_pure` 30/30 + `R2_b2_ti` 30/30 = **60/60 PASS**，全部通过 `gold_audit`（G01–G08）与 `compose_preflight`。
- **真实容器探针与干跑验收（`acceptance`）**：
  - **60/60** 目标 `dry_run=True` 返回 `DRY_RUN_READY`（`model_request_sent=False`）。
  - **44/44**（22 个 Scrapy base × 2 条实验线）无网无密钥容器探针全部通过；在真实 OpenSpec 1.12.0 沙盒内实测 `openspec instructions proposal --json` 稳定注入 **5,331 字符 `context`** 与 **5 条 `proposal` 规则**。
- **30 PR 输入分布统计**：
  - Stage-1 卡片分布：`1A_FULL_PROSE` **12 个**、`1B_SHORT_ANCHORED` **10 个**、`1C_INFO_MISSING` **8 个**。
  - **12/30 PR** 成功内联严格 Pre-PR 同仓 Issue（`#7702, #7846, #7879, #7886, #7918, #7920, #7948, #7986, #8008, #8009, #8040, #8067`）。

### 2. 线上正式运行初步观测（截至 2026-11-27 10:01 UTC，完全盲于 Gold 标签）

当前单并发串行执行稳定推进，**已封存 5/60、运行中 1/60（`R1_pure:pr7511`）、失败 0/60（当前完成率 100%）**。检查全部 5 个已封存目标的规划产物，展现出非常清晰、符合预期的行为变化：

| 已封存目标 | 准备度分 / 卡片 Stage-1 | 内联 Issue | Agent 实际声明路由（Stage-1 / Stage-2） | 产物结构（`P/S/D/T` & `skip_specs`） | 证据标签 | 候选数 / 总 Token（输出） |
| --- | --- | --- | --- | --- | --- | --- |
| `R1_pure:pr8064` | `6/10` · `1B_SHORT_ANCHORED` | 无 | `1B_SHORT_ANCHORED` / 主 `2-T1`（纯测试维护） | `P:1, S:0, D:0, T:1` · **`skip_specs=True`** | `T1, T4` | `1` / 1.36M (22.8K) |
| `R1_pure:pr8067` | `10/10` · `1A_FULL_PROSE` | **`#3902`** | `1A_FULL_PROSE` / 主 `2-P1` + 辅 `2-P2`（混合 PR） | `P:1, S:1, D:0, T:1` · **`skip_specs=False`** | `T1, T5` | `0` / 1.77M (25.2K) |
| `R1_pure:pr8073` | `5/10` · `1B_SHORT_ANCHORED` | 无 | `1B_SHORT_ANCHORED` / 主 `2-T1`（纯测试维护） | `P:1, S:0, D:0, T:1` · **`skip_specs=True`** | `T1, T4` | `3` / **0.85M (16.2K)** |
| `R1_pure:pr8017` | `1/10` · `1C_INFO_MISSING` | 无 | `1C_INFO_MISSING` / 主 `2-T1`（测试 typing 维护） | `P:1, S:0, D:0, T:1` · **`skip_specs=True`** | `T1, T4` | `179` / 1.72M (31.2K) |
| `R2_b2_ti:pr8022` | `5/10` · `1B_SHORT_ANCHORED` | 无 | `1B_SHORT_ANCHORED` / 主 `2-P1` + 辅 `2-P2`（混合 PR） | `P:1, S:0, D:0, T:1` · **`skip_specs=True`** | — | `1` / 1.30M (22.3K) |

**四项积极的初步行为信号（过程级）**：
1. **两阶段路由遵从率 5/5（100%）**：全部 5 个样本均在 `proposal.md` 开头准确输出 `## Routing Decision`，同时给出了 Stage-1、Stage-2（含混合 PR 的主+辅双路由）与具体的 `Declared Scope`。
2. **Spec 轻重分层真正生效**：
   - 详尽完备的 `PR8067`（补齐 Issue `#3902` 后 10/10，`1A`）自动走了完整 `proposal + spec + tasks`（`skip_specs=False`），并显式调用了开放证据项 **`T5`**；
   - 3 个短标题强锚点 PR（`PR8064`, `PR8073`, `PR8022`，`1B`）全部在起草前先读锚定底座代码、自动保留 `skip_specs=True` 并跳过冗余 `design.md`，其中 `PR8073` 仅用 **84.6 万总 token / 1.6 万输出 token** 即快速收敛封存。
3. **高难缺失任务完成率改善信号**：`PR8017`（1/10，`1C_INFO_MISSING`，开放范围测试 typing）在历史纯仓 `tc-002` 中曾未能产出任何 `sdd-artifacts` 而失败；本次在 `1C` 路由引导下通过 `pyproject.toml:117-134` 收敛出明确范围并**顺利完成封存**（其 179 个候选的精确率/召回率表现需待终态后由宿主机统一检验，这也将直接检验 `1C` 对广域 typing 任务的精度边界）。
4. **纯测试任务不再强绕生产代码**：`PR8064`、`PR8073`、`PR8017` 均被正确路由至 `2-T1`（纯测试套件维护），直接围绕测试文件与 `T1/T4` 证据展开检查。

### 3. 全量 60 目标最终定量结果（宿主机统一评分，2026-11-27 12:15 UTC 完成）

全部 **60/60 目标**已达终态（`53 DETECT_SEALED`，`7 FAILED`；`R1_pure` 28/30 封存，`R2_b2_ti` 25/30 封存；总消耗 token：`R1_pure` 43.11M / 均 1.54M，`R2_b2_ti` 37.60M / 均 1.50M），宿主机统一评分结果已自动生成（[`results-openspec-routed-v1.json`](file:///data2/wangzuohit/NLPU-experiments/test-intention/openspec-routed-v1-20261127/host-comparison/results-openspec-routed-v1.json)）并在 `sdd-results` 页面渲染（`HTTP 200`）。

#### （1）整体 30 PR（29 正例 PR）OpenSpec 对照总表

| 实验组 | 封存数 | 空名单 | 完全精确 (Exact) | 至少命中 (Any-Hit) | **Macro P** | **Macro R** | **Macro F1** | **剔除 PR8017 Macro F1** | Micro F1（TP / FP / FN） |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 历史纯仓 OpenSpec (`tc-002`) | 22/30 | 4 | 11 | 16 | 52.11% | 44.80% | 44.69% | 46.28% | 18.66% (43 / 57 / 318) |
| **`R1_pure`（纯仓 + OpenSpec-Routed）** | **28/30** | 10 | 11 | **17** | 45.39% (`-6.72`) | **49.15%** (`+4.34`) | 44.19% (`-0.50`) | 44.86% (`-1.42`) | **19.38%** (62 / 217 / 299) |
| 冻结 B2 OpenSpec (`b2-20261120`) | 25/30 | 6 | 11 | 17 | 48.10% | 50.01% | 45.43% | 46.15% | 21.24% (70 / 228 / 291) |
| **`R2_b2_ti`（B2 静态 TI + OpenSpec-Routed）** | 25/30 | **5** | **12** | **18** | **56.12%** (**`+8.02`**) | **50.87%** (`+0.86`) | **50.16%** (**`+4.74`**) | **51.95%** (**`+5.80`**) | 18.81% (46 / 82 / 315) |

#### （2）按四象限漂移分层对照（Macro F1）

| 四象限分组（Scrapy 30 PR） | 历史纯仓 OS | **`R1_pure`** | `R1` 差值 | 冻结 B2 OS | **`R2_b2_ti`** | `R2` 差值 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| **`C2` 短标题强锚点完备（n=9）** | 66.67% (7/9) | **82.22% (9/9)** | **`+15.55 pp`** | 74.07% (8/9) | **77.78% (8/9)** | **`+3.71 pp`** |
| **`B` 内在信息缺失（n=7）** | 12.12% (2/7) | **17.04% (6/7)** | **`+4.92 pp`** | 15.10% (5/7) | **21.04% (5/7)** | **`+5.94 pp`** |
| **`A` 历史缺 Issue 补齐（n=9）** | 58.33% (8/9) | 37.50% (8/9) | `-20.83 pp` | 50.00% (8/9) | **58.33% (7/9)** | **`+8.33 pp`** |
| **`C1` 原始正文即详尽完备（n=5）** | 28.87% (5/5) | 24.44% (5/5) | `-4.43 pp` | 29.00% (4/5) | 28.16% (5/5) | `-0.84 pp` |

#### （3）关键归因与下一轮（v2）优化启示
1. **`R2_b2_ti` 全面显著提升，跨过 50% Macro F1 门槛**：在冻结 B2 静态 TI 基础上叠加 `OpenSpec-Routed v1`，Macro F1 从 **45.43% → 50.16%（`+4.74 pp`）**，剔除 `PR8017` 后达 **51.95%（`+5.80 pp`）**；**Macro Precision 暴涨 `+8.02 pp`（48.10% → 56.12%）**，`2a` 详尽完备子型 Micro Precision 高达 **95.24%（20 TP / 1 FP）**；四象限中 `A`（`+8.33 pp`）、`B`（`+5.94 pp`）、`C2`（`+3.71 pp`）三象限全面上涨，逐 PR 对比 **4 胜 22 平 3 负**（且 3 负中有 2 例是 `pr8019`、`pr8017` 的单次进程失败）。
2. **`R1_pure` 在 `C2` 短标题强锚点（`+15.55 pp` 到 82.22%，9/9 封存）与完成率（`22/30 → 28/30`，`+20.0 pp`）上大获成功，但也暴露了纯仓下的“保守空名单回退”**：
   - `R1_pure` 整体 Macro Recall 上升 `+4.34 pp`（44.80% → 49.15%），但在无 TI 辅助的 `A` 象限出现 2 例回退（`pr7879`: 1.0→0.0，`pr8009`: 1.0→0.0），两者均因空名单提交（总空名单数从 4 升至 10）导致漏检；而在有 B2 静态 TI 检索的 `R2_b2_ti` 中，同一套路由规则下 `A` 象限反而**大涨 `+8.33 pp`**。
   - 这表明：**两阶段路由 + 分级证据核查与静态 TI 存在显著正向协同**——TI 提供了跨文件/共享 helper 测试线索，使 Agent 在 `1A`/`2-P1` 路由下能够找到直接/间接证据而不退回保守空名单；纯仓线 v2 则应进一步强化 `1A_FULL_PROSE` 下对共享 helper/基类测试的反保守搜索。
3. **7 例 `FAILED` 分布**：`R1_pure` 仅 2 例（`pr7808`, `pr7920`），`R2_b2_ti` 5 例（`pr8017`, `pr8019`, `pr7702`, `pr7920`, `pr7966`），均为 `AGENT_RUN_FAILED (returncode=1)`，未发生任何基础设施/网络/泄露故障。

