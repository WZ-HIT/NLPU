# baseline：仅PR描述与base仓库的原生定位

用户逐轮同意Q1–Q9，核对完整方案及英文prompt后，于2026-11-22明确指示“请启动试验”。本次授权实施、验收及一次正式运行；不更新正式context、不推送远程，不重跑历史实验。

- 相同30 PR，每PR一个独立Codex CLI 0.153.4会话；deepseek-flash/high。
- 任务专属输入严格限定为原始PR title/body与完整base文件快照。按base Git tree列出全部blob，逐文件核对Git blob哈希，不保留Git提交元数据。空技术目录不含知识。
- 不挂载TI、索引、BM25/字段权重、覆盖/调用图/共享名单、历史预测、SDD scaffold、公开判断工具、NLPU context或评估资料。
- prompt完整字节见BASELINE_PROMPT.txt。只定义目标、输入、边界和输出；没有维护案例、规定调查顺序、decisions审计或save/finalize流程。
- Agent自主使用普通本地工具、在/scratch写临时静态分析脚本；仓库只读，不执行测试、不联网、不安装依赖。仅Codex父进程经隔离代理访问固定模型服务。
- Agent最终答复直接输出{"testcases":["path::qualified_name"]}，允许空数组。原生CLI保存最终答复；宿主解析，没有Agent提交辅助接口或格式修复模型调用。
- 正常退出、完成turn且最终JSON结构合法才封存。无效身份不纠正，留待宿主按误报计分。预算耗尽、超时或未完成交付记失败；不回收中间名单、不回退历史结果、不重试实际模型会话。
- 每项原生rollout 100000，剩25000/10000提醒；2700秒；并发3；只用现有余额，不追加额度或充值。
- 先冻结代码、完整prompt、配置、输入与文件快照，核验30工作区、22 base无网络无凭据容器预检以及三路独立网络。启动问题立即停止后续派发，保留现场。
- 全30终态后宿主才读取标签，报告方法级宏/微P/R/F1、失败、正确空名单与usage完整性。分别与B2baseline及B2三种SDD比较，原生结果不复制成90个独立样本。
- 比较为顺序历史对照；baseline与B2baseline同时改变TI与提示/工作流，不能把差异单独归因TI。
- 独立目录baseline-20261122-v1，sdd-results单独登记baseline，保留所有历史入口。
