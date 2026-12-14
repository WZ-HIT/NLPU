# ds-base：原始源码 BM25 Top-200 与 DeepSeek 单次筛选

用户逐项确认 Q1–Q11 及完整英文 prompt，随后于 2026-11-22 明确要求“同意请开始实验”。

- 原 baseline 的 30 PR / 22 base，一 PR 一次直接 API 请求。
- 查询仅原始 title/body；BM25 k1=1.2、b=.75，复用已封存排名。
- 每候选仅 id/rank/score/含装饰器完整源码；不展开 setup、fixture、helper 或 imports。
- 不提供 TI、共享名单、源码工具、Git 历史、SDD、前轮预测或标签。
- 模型 deepseek-flash，reasoning high，max_output_tokens=16384（推理与可见输出共用）。
- 并发 3，每项硬超时 2700 秒，零重试、零模型修复、零历史名单回退。
- 仅 completed 响应可提交；最终仅含 testcases 字符串数组，空数组有效。
- 去重；任何池外 ID / 非字符串 / 错误结构使整项无效，不猜测修正。
- 保存完整请求、原始响应、状态、usage、返回 model、响应 ID、哈希和结果。
- 所有目标终态后宿主读标签；失败留分母，29 有目标 PR 用于宏平均。
- 单列 Top-200 检索上限；与 baseline、B2baseline、B2 三种 SDD 历史对照，不声称预算相同。
- sdd-results 8765 注册新轮次；程序和正式 context 不混写，不提交或推送远程。

## 实施与离线验收

冻结 DS_BASE_PROMPT.txt 与标准库独立 runner。重建 base 方法索引，核对排名 seal、
base/index/PR 文本及每个候选 file/document SHA。单元测试模拟 API 输出、截断和失败，
验证 completed + 池内 JSON 的接收规则；所有离线检查不调用模型。

API 官方参考（2026-11-22 核查）：

- https://api-docs.deepseek.com/api/create-response/
- https://api-docs.deepseek.com/quick_start/pricing/

当前 API 模型别名可更新，必须保留实际返回 model 与调用时间，不能声称固定模型权重。
输入字符/字节统计不是精确模型 token；不静默截断、降级或拆成多次请求。
