# baseline 剩余 68 PR 准备方案

本轮用户只要求完成准备工作；不授权模型调用、正式执行或远程发布。

## 冻结范围与配置

- 范围为原 98 PR 序列的第 31–98 项：`scrapy-next30-testcase-v1.json` 加 `scrapy-remaining38-testcase-v1.json`，共 68 PR、54 base，每 PR 一个 native 会话。
- 原始 PR title/body 与完整 base tracked 文件快照；按 Git blob 核验，去除 Git 提交元数据，不挂载 TI、SDD、排名、历史预测、context 或宿主评价资料。
- 沿用 `baseline-20261122-v1` 的完整 prompt 模板、launcher、Codex CLI 0.153.4、模型目录及配置原始字节。模型 `deepseek-flash`，reasoning `high`，rollout 100000，剩余 25000/10000 提醒，2700 秒，并发 3，每 PR 一次正式尝试，零自动模型重试、不追加额度。
- 原生最终 JSON `{ "testcases": [...] }`；正常退出且 turn completed 才接收。非法字符串身份保留计误报，不自动修复。纯 baseline 没有引入 B2 的 publish 接口。
- 为落实原输入边界，新增对镜像预装 Scrapy 源码及 distribution metadata 内容的只读空挂载。相对首批的实际隔离更严格，后续合并 98 PR 时须保留这一分批差异；原 30 PR 结果和失败项不改写。

## 执行根与准备步骤

执行根：`/data2/wangzuohit/NLPU-experiments/test-intention/baseline-remaining68-20261126-v1/`。

`baseline_remaining.py` 的 `prepare`、`freeze`、`check`、`preflight` 均无模型调用。prepare 从原始任务与纯 base 生成新目录；freeze 补齐宿主评价代码和数据引用后固定 runner；preflight 在无网络、无凭据容器中检查全部 54 base，并渲染全部 68 Compose 配置。三路专用网络可同时创建且 68 个地址池互不重叠。

`baseline_remaining_acceptance.py` 独立检查原 pilot 任务哈希、PR 文本、完整 Git blob、挂载边界、首批配置字节一致性和所有预检结果，并实际验证未授权的 frozen workflow 被拒绝。最终状态与证据见执行根的 `readiness.json`、`offline-acceptance.json` 和 `PREPARATION.md`。

授权文件保持 `formal_execution_authorized=false`，没有正式 ledger、started 标记或模型输出。后续只有收到明确执行指令，才能按这份冻结 plan 的 SHA、68 项目标数和一次尝试范围登记授权；本文件不产生授权。

## 评价与交接

宿主评价代码单独冻结，不挂载给 Agent。全部 68 项终态后先固定预测，再加载已固定 SHA 的 raw 记录构造原 testcase-v1 标签，失败保留分母、无正目标 PR 单列。分别输出新增 68 PR 和历史首批加新增的 98 PR 汇总；保留原始失败、usage 缺失和上述隔离差异。

准备阶段不加载或生成标签，不启动模型，不读凭据内容，也不启动自动续跑。
