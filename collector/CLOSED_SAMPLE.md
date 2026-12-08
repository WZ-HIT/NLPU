# 全部 closed PR 的随机采集

`closed_sample.py` 为已有采集器补充总体枚举、固定种子抽样和完整 base 源码快照，不运行筛选、方法挖掘、测试或模型。原 `collect.py::fetch_pull_request_record` 和 schema v3 保持原样；旧 `collect_prs` 的最近已合并 PR 选择规则也不修改。

样本量使用 [Calculator.net](https://www.calculator.net/sample-size-calculator.html)，保存实际 HTML 响应并核对有限总体公式，当前参数为 95% 置信水平、5% 误差、50% 总体比例，向上取整。这决定原始采集数量，不保证后续合格任务数量或定位指标误差。

总体包含已合并与未合并关闭 PR。使用仓库 GraphQL `pullRequests(states:[CLOSED,MERGED]).totalCount` 计数，并与完整 REST 列表核对；GitHub 搜索索引总数可能偏少，不作为最终总体。记录观察区间，前后总数和唯一性不一致时停止。GitHub 分页不是原子快照，同数量内部变化仍可能无法仅由计数发现。

`plan.json` 固定仓库、种子和冻结源码哈希。`population-seal.json` 固定总体，`selection-seal.json` 固定名单及版本；恢复时不能换掉失败 PR。未合并记录的 `merged_at` 为空是合法状态，不使用旧的 merged-only 完整性判定。

完整 raw 保存逐 PR 检查点和聚合 JSONL。网络重试、按资源限流等待不改变名单。CI `failure/pending/unknown` 及元数据来源保持原样，采集不会自动将其过滤。原 API/解析协议的限制也保留，例如 GitHub 未提供的 patch 为空。

base 获取复用 `RepositoryCache`。按唯一 SHA 导出全部 Git 跟踪文件，包括非 Python 和 `export-ignore` 文件，逐文件核对 Git blob、符号链接和可执行位；快照不含 `.git`，原始 Git 缓存留在宿主侧。暂不支持子模块，遇到时明确报错，不能把部分源码标记为完整。

运行时使用冻结源码和独立的 `/data2` 输出根目录。凭据通过受保护文件或环境变量提供，不能把内容放入参数或日志。交互更新凭据可用：

```bash
python3 collector/configure_github_token.py
```

采集成功写入 `collection-seal.json` 后，使用 `verify_closed_sample.py --root <输出目录>` 独立重读名单、封存文件、raw、检查点和全部 base 内容。只有独立核验 PASS 后才能宣称完整交付。停止点为 `COLLECTED_AWAITING_FILTER_REVIEW`，先回顾筛选规则再继续后续任务。
