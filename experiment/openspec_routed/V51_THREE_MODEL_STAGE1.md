# v5.1 Stage 1 三模型启动说明

2026-12-16：按用户要求，在 DeepSeek 基础上增加两个 GLM 模型。本次仅准备 Stage 1；未调用模型，未启动 Stage 2，未修改冻结 v5。

| Codex profile | 模型标识 | 原训练任务 | 独立训练负例 |
|---|---|---:|---:|
| deepseek-flash | deepseek-flash | 157 | 40 |
| glm-5-3-flash | glm-5.3-flash | 157 | 40 |
| glm-5-4 | glm-5.4 | 157 | 40 |

三个模型各自生成独立初稿 P₀，共 591 个计划任务。使用相同题目、base、公开任务文本、Native prompt 和预算（每题 250,000 rollout tokens、2,700 秒、formal_attempts=1）。Stage 1 不提供静态证据、TI 或 SDD 规划；后续 Stage 2 在各模型自己的封存 P₀ 上配对。

## 一键启动

在 `/home/wangzuohit/NLPU` 执行：

```bash
python3 -u -m experiment.openspec_routed.v51_train_suite run --authorize-live-models
```

依次运行 DeepSeek、GLM-5.3-Flash、GLM-5.4，每个模型最多并发 5 题。启动前统一验证所有模型的输入锁、跨模型输入一致性、离线验收和凭据文件存在性。可用 `--max-parallel 1` 降低并发（允许 1–5）。

仅做本地检查，不调用模型：

```bash
python3 -m experiment.openspec_routed.v51_train_suite check
```

后台执行：

```bash
nohup python3 -u -m experiment.openspec_routed.v51_train_suite run --authorize-live-models > /data2/wangzuohit/NLPU-experiments/v51-train-stage1-20261216-v1/three-model-launch.log 2>&1 &
```

## 产物和恢复

产物根目录：`/data2/wangzuohit/NLPU-experiments/v51-train-stage1-20261216-v1/`。
每个 profile 子目录保存 `stage1-launch.log`、`stage1-completion.json`、`native-train-seals.jsonl`；正负两批各有独立 ledger 和逐题日志。统一入口使用进程锁防止重复启动同一三模型批次；不要同时用单模型入口操作这些目录。

进程错误会停止统一入口，保留已有产物。逐题失败由既有运行器记录，保留在 197 题分母内。完成文件存在不代表全部题有效封存，应检查 `sealed_count` 和逐题结果。

本入口不增加重试逻辑。再次执行沿用既有 ledger 语义：跳过已封存和普通失败题，符合既有条件的 HTTP 429 失败可能重试。中断后先检查 ledger 与日志，再决定是否重启，记录实际重试。

离线检查不验证 API 余额、模型权限或服务可用性。只检查凭据文件存在且非空，不读取或输出密钥；正式运行时由既有 Docker secret 挂载。正式 context 仍停留在历史 v3 记录，本说明是当前代码的运行文档。
