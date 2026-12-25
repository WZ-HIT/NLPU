# NLPU 实验目标树与进展控制台 (`tools/exp_tracker`)

面向研究课题的本地 Google Cloud / Material 3 风格实验目标树管理、RQ 解答矩阵、五源最新进展一键扫描与大白话一键重写工作台。

## 1. 快速启动

```bash
# 1) 启动本地 Web 工作台（默认 http://127.0.0.1:8765）
python3 -m tools.exp_tracker serve --port 8765

# 2) 一键扫描最新实验进展（零 API 消耗，巡检 Git worktree / 实验账本 / 分析目录 / 计划文档 / 活跃进程）
python3 tools/scan_latest_experiments.py

# 3) 导出零依赖单文件离线交互 HTML
python3 -m tools.exp_tracker export-html --project nlpu-localization --out /tmp/goal-tree-snapshot.html

# 4) 校验目标树、RQ 与跨实验有向边的引用完整性
python3 -m tools.exp_tracker validate
```

## 2. 数据隔离与安全边界

- **存储目录**：默认存放于主仓库 Git 跟踪外的 `/data2/wangzuohit/NLPU-data/exp-tracker/`（工作区自动维护已加入 `.gitignore` 的软链 `exp-tracker-data`），避免研究分析与宿主机评估结论随主仓库三远端同步外推，且不篡改 `context/` 正式知识或实验冻结账本。
- **自动历史快照**：每次编辑节点、实验卡、词典或执行一键重写前，自动在 `snapshots/` 下生成 UTC 时间戳备份。
- **白名单脱敏预览**：网页内本地文件预览仅允许访问项目白名单根目录，自动拦截密钥文件与 `output/raw_prs` 等隐藏 `gold_test` 字段。
- **严控付费调用**：扫描器 100% 纯本地确定性解析；大模型 API 仅在用户于界面点击 **“✨ 一键大白话重写 / 一键汇总 / 导入报告拆解”** 或显式执行 `python3 -m tools.exp_tracker rewrite` 时按需调用一次，永远保留 `raw` 原始记录并校验关键数字一致性。

## 3. Agent 自动登记新实验命令示例

```bash
python3 -m tools.exp_tracker add-exp \
  --node g5-3-v53-v54 \
  --code "Exp-Stage2-Gate" \
  --title "二阶段选择性门控对照实验" \
  --evidence-level offline_replay \
  --split "DevSplit (pos=120, neg=28)" \
  --denom-key "dev-split" \
  --f1 62.50 \
  --neg-empty "21/28" \
  --neg-fp 7 \
  --cost "0 API ($0.00)" \
  --problem "待验证门控策略能否在保护负例的同时提升正例定位准确率" \
  --experiment "固定初稿候选池，对比开启与关闭门控规则的离线重放表现" \
  --data "已封存开发集轨迹" \
  --results "记录正例 Macro F1 与负例正确留空率变化" \
  --relations-prose "承接上一阶段基线实验"
```
