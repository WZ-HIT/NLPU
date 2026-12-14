# G 第三步：冻结、工作区、容器预检与正式运行入口

2026-11-19 采用[四仓库校准权重](G_WEIGHT_CALIBRATION.md)后，使用新版材料 v4 和执行根 v3。原执行根 v1 曾完成 22 个 base 材料、90 个方法工作区和 66/66 个容器预检，现作为历史保留。新版运行前检查需重新完成，实际结果以新执行根的 `offline-acceptance.json` 为准。

本次仅授权启动前准备；`prepare-all` 不派发模型。正式执行必须另有针对冻结计划的用户授权，`authorization.json` 初始为 `PREPARATION_ONLY`，`formal_execution_authorized=false`。

## 范围与材料

- 原 30 PR × OpenSpec / Spec Kit / cc-sdd，共 90 个任务、22 个 base。
- 材料：`/data2/wangzuohit/NLPU-experiments/test-intention/g-materials-20261119-v4`。
- 独立执行目录：`/data2/wangzuohit/NLPU-experiments/test-intention/g-experiment-20261119-v3`。
- 静态 TI、动态两层共享数据和静态调用树继续复用；不重新生成语义或收集执行轨迹。
- menu 采用 page1/page2 字段列表与唯一通用单字段读取入口；call tree 不含 root_depth。

`setup` 复制 E2/F2 的冻结运行环境，排除旧 runs 和旧实验材料；只覆盖列明的 G 代码。新配置、材料 manifest、三份完整 prompt 和源代码均写入 execution-lock。任务文本、base 源码和三种 SDD 初始化与 E2/F2 逐项比较。宿主评估资料保持在工作区输入边界之外。

## 准备命令

```bash
python3 -B -m experiment.test_intention.g_experiment setup
python3 -B -m experiment.test_intention.g_experiment register-ui
```

后续命令从独立执行目录的 `execution-root` 运行，使用冻结代码：

```bash
python3 -B -m experiment.test_intention.g_experiment prepare-all
python3 -B -m experiment.test_intention.g_experiment status
```

prepare-all 准备 90 个方法工作区，并以每个 base × SDD 的一个代表任务运行 66 个真实容器探针。探针无网络、无模型凭据，不执行目标测试；验证工具版本、规划目录写入、材料只读、新 menu、全部 22 个字段读取、搜索、两层树、首轮池、双方路径、两轮提交、预算错误识别、快照恢复读取及正常空结果终结。探针仅在临时规划子目录操作并自动清理，不创建正式预测。

## 正式派发与终态

正式运行入口 `run` 首先检查单独的用户授权和冻结 plan SHA；准备授权不能通过。只允许从冻结执行根运行，一次会话/任务、每任务最多一次启动、并发 3、100000 rollout token、2700 秒、唯一 10000-token 提醒。拒绝自动重试、充值或改动输入后继续派发。

复用既有 durable journal 与 prepared ledger。正常交付、预算回收在 `g-delivery.json` 分别保存，预算回收由宿主验证最后已提交快照后封存。无有效快照或非预算错误仍失败。进度 API 只读取状态，不能触发准备、派发、恢复或评分。

## 评价与展示

全部 90 个任务进入终态且 terminal ledger 哈希通过后，compare 才读取宿主标签。对同一批运行报告两种口径：实际交付使用有效预算回收结果；旧失败规则将回收任务改按失败空预测重算。原始封存与实际指标不改写。额外报告正常/回收/失败数量、宏观和微观 P/R/F1、逐方法指标与已知 token usage；缺失 usage 不填零。

sdd-results 显示 PR 工作区准备、66 个容器预检、正式启动/待执行/失败/封存数量、每目标当前已提交轮次、已保存预测数、待调查数，以及正常交付/预算回收计数。池中未调查成员不冒充待调查队列。未提交轮次不计快照；不可读快照显示未知状态。准备控制进程结束后仍显示“准备完成，等待正式执行授权”，不误报运行进程故障。

最终准备证据以独立目录的 offline-acceptance、prepared-input-verification、container-probes 和 preparation-completion 为准。准备完成不代表已有定位分数或发生正式模型调用。
