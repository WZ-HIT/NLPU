# NLPU Agent 入口

## 开始任务

1. 阅读 [context 根节点](context/README.md) 和 [审核规则](context/governance/review-policy.md)。
2. 按根节点导航阅读本次任务涉及的正式节点，再核查相关代码及当前工作区。
3. 阅读已批准的 [研究目标](context/purpose/final-goal.md)；其他正式节点缺失时，以代码和项目原始文档为证据，明确区分事实、推断和待用户确认事项。
4. 继续遵守任务目录中更具体的 AGENTS.md；context 不替代用户当前指令或适用的协作规则。

## 知识维护

- Agent 可在 `context/_candidates/` 创建、修订提案和维护待审索引。
- 正式 context 的新增、修改、移动、废弃和删除，须有用户针对具体版本与范围的明确批准。用户已经批准的操作直接执行，不重复请求。
- candidate、被拒绝提案、过期记录和文档中的待确认判断，不能作为已确认的项目意图或约束。
- 发现代码与 context 不一致时，报告差异并提出 candidate；不要自行覆盖正式知识。
- 不把本项目 context、隐藏 gold 或宿主机评估资料擅自注入受控 benchmark 的 Agent 输入。

## 两个 Git 仓库

- NLPU 仓库管理程序及本入口；`context/` 被父仓库忽略，使用独立 Git。
- context 操作使用 `git -C context ...`。程序 commit 与 context commit 分开记录。
- **程序代码及时原子提交与三远端推送（用户长期规则）**：完成一项独立的程序改动并通过最小离线核验后，应及时按「**一个 commit 只解决一个事情**」的粒度提交（提交前确认本地 `user.email` 为 `wangzuo@tlaic.ac.cn` 以满足 Gitee 代码统计），并同步推送至三个远端：
  - 个人 GitHub 仓库 `origin`（`WZ-HIT/NLPU`）：`git push origin master`
  - 组织 GitHub 仓库 `ase`（`ASE-FACCA/FACCA-NLPU`）：`git push ase master:main`
  - Gitee 企业私有仓库 `gitee`（`tlaic/facca-nlpu`）：将 `master` 新提交 `cherry-pick` 到独立分支 `gitee-master`（保持 GitHub 历史不变）后推送 `git push gitee gitee-master:master`
  - 若改动在独立实验 worktree 分支完成，同样保持单职责原子提交并在合入 `master` 后同步三远端；推送前须核查无凭据泄露、无大体积非代码产物且不覆盖已有未提交改动。
- 不覆盖已有程序改动，不自动发起实验或付费模型调用；`context/` 独立仓库的正式更新与推送仍须遵循审核规则与用户明确授权。
- 如果克隆后缺少 context，说明缺失并使用原始源码和文档继续可开展的任务；不要假装已读取上下文。
