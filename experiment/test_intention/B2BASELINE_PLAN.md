# B2baseline：原生 Codex 与 B2 的对照

用户请求：“请你再准备一组baseline：不调用任何一种sdd只使用原生codex跑一次B2组，命名为B2baseline”。

每个PR运行一次原生Codex，共30 PR、30会话。原生指移除三种SDD工作流，保留B2的Codex CLI 0.153.4、deepseek-flash/high；不是另换OpenAI模型。B2每种SDD各30项，与同一份30项原生结果分别配对，不复制为90份独立样本。

| 项目 | B2baseline |
|---|---|
| 输入 | 同B2的PR title/body与base源码 |
| Test intention | B2原静态TI、15字段、Scrapy留出拟合权重、短卡片与分页 |
| 搜索 | 同B2 BM25、原snippet优先级、8输出单元/6000字节默认预算 |
| 流程 | 原生Codex阅读任务→搜索TI→按需读TI与源码→逐方法判断→保存、校验、终结 |
| 判断与交付 | 复用B2冻结判断规则、decisions、contract save/finalize、candidates格式与空名单规则 |
| SDD | 不初始化、不调用、不生成SDD规格文档；移除工作区scaffold及工具入口，屏蔽镜像工具目录 |
| 其他增强 | 不给首轮预测、不加二轮、不加动态共享/调用图/G菜单 |
| 预算 | 每PR原生rollout 100000、剩25000/10000提醒、2700秒 |
| 调度 | 最大并发3、每项一次、无自动重试或充值 |
| 失败 | 计入分母，不回退B2名单，不进行预算回收；沿用B2成功退出与完整turn交付要求 |
| 隔离 | base源码只读；私有provider代理；无gold、diff、context或宿主凭据输入 |
| 验收 | 30任务输入核验、22base无网络/无凭据容器预检、冻结代码/prompt/配置/输入哈希 |
| 评价 | 全30终态后才读取宿主标签，分别与B2三种SDD比较宏/微P/R/F1、逐PR变化、失败和usage完整性 |

本轮准备不改写B2/B01/B21数据、不更新正式context或推送远程。准备产物授权状态为PREPARATION_ONLY；正式workflow需明确记录执行授权。原始用户请求包含“跑一次”，执行时以该具体请求记录授权，完成无模型预检后只运行一次。

比较属于顺序运行的历史对照。即使底层模型、数据和工具相同，不能把差异解释为同期随机实验中的纯SDD效应。原生会话可自主规划，但没有SDD规定阶段与交付文档。
