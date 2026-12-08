# G 第二步：信息菜单与迭代提交

工作分支：`experiment/g-step2-menu-iteration-20261119`。

本步实现 G 的材料包、读取器、迭代提交工具和宿主回收分支，离线验证使用原 30 PR 对应的 22 个 base。正式三种 SDD 模型实验及 66 个容器预检属于第三步。

## Agent 的流程

1. 阅读任务并全库搜索。默认每页 100 个结果，每条仅测试 ID、BM25 分数、命中字段、最多 120 字符的一个片段和 menu 入口；`--details` 按需展示完整命中引用。评分仍使用冻结 E2/F2 的 18 个静态字段及原 B/C 引擎和精确匹配加分；十个原字段采用[四仓库校准权重](G_WEIGHT_CALIBRATION.md)，其他字段为 1。
2. 按需读取 `menu TEST_ID`，从 test intention 的 page1/page2 字段目录选择单项，用 `match TEST_ID --ref /FIELD_PATH` 直接读取；字段名中的点替换为斜杠。也可整页读取，或选择两层调用树及已有共享信息。menu 不自动展开正文，不加来源标签；树仍保留未知、多个候选和截断等必要状态。不安排原始源码核对步骤。
3. 首轮选择 1–5 个种子：任务要求明确或 TI 存在对应事实，满足一个即可；都不满足时选择最可能的一个。程序只检查数量、去重与身份，不增加置信度、证据阅读或源码核对门槛。首轮提交一次性冻结全部种子的完整共享邻居并集。
4. 每轮从冻结池或新全库搜索中选待调查测试，按方法保存简短的 selected/excluded/pending 判断。提交增量后，程序生成完整快照，允许修改、撤回和最终空名单。新增测试不能触发第二次邻居扩展。
5. 当前待调查项清空且没有未核查新线索时提交收敛轮次，再 finalize 并及时结束。仅名单不变不等于收敛。每轮沿用同一个 Agent 会话的预算，不固定轮数。

完整冻结池与当前待调查队列分开：池可以有数千条，只提供发现候选的范围，不要求为全部池成员写逐邻居审计。`enqueue` 添加本轮真正决定调查的测试；尚未处理的队列必须保留。状态同时提供 `pending` 和 `pool_not_judged`，不把未调查池成员伪称为已调查。menu 的 shared 计数是该测试已有的关联数；实际阅读入口只允许首轮冻结种子池及其既有双方路径。

menu 入口名称使用 `test intention`、`shared` 和 `call tree`。test intention 包含 page1/page2 两个字段名列表和唯一的通用 read 模板；没有逐字段重复命令，也不要求先读整页。调用树不再输出 root_depth；保留 depth=2 和 levels，说明当前测试为第 0 层、直接被调用函数为第 1 层、其被调用函数为第 2 层，helper 同样占一层；读取命令仍为 `tree TEST_ID`。此菜单修订已更新源码、材料构建模板和 Agent prompt；上述 v2 冻结产物保留原字节，后续发布材料时采用新结构。

## 命令与提交格式

实际运行中的 `PLAN` 是既有方法规划目录，`MATERIAL` 默认 `/workspace/test-intentions`，上下文由宿主创建。

```bash
python3 test-intentions/read.py search --query timeout
python3 test-intentions/read.py menu TEST_ID
python3 test-intentions/read.py show TEST_ID
python3 test-intentions/read.py show TEST_ID --page 2
python3 test-intentions/read.py tree TEST_ID
python3 test-intentions/read.py search --query timeout --details --limit 1
python3 test-intentions/read.py match TEST_ID --ref /facts/calls/0

python3 /run/sdd-public/iteration.py commit --directory PLAN < round.json
python3 test-intentions/read.py neighbors --directory PLAN
python3 test-intentions/read.py shared SEED --with NEIGHBOR --directory PLAN
python3 /run/sdd-public/iteration.py status --directory PLAN
python3 /run/sdd-public/iteration.py finalize --directory PLAN
```

首轮 `round.json` 示例：

```json
{
  "round": 1,
  "seeds": ["tests/test_client.py::TestClient.test_timeout"],
  "upsert": [{
    "id": "tests/test_client.py::TestClient.test_timeout",
    "state": "selected",
    "reason": "任务要求迁移 timeout 参数，TI 中该方法仍传入旧参数"
  }],
  "enqueue": [],
  "more_leads": true,
  "converged": false
}
```

后续提交填写下一轮编号，省略 `seeds`。用 upsert 将已选方法改为 excluded 或 pending 即可撤回；未变记录自动保留。`reason` 保留简短方法判断，最多 500 字符，不写长篇报告。种子不自动进入预测。提交只返回 round/confirmed/pending/snapshot，不再往返 save/check。未处理的种子初始在 pending 中；方法判断可将其解决。

邻居默认 20 条，使用 `total/next_offset` 续页。多种子共享函数按函数身份去重，命中种子数单独计数；按最低全库函数频率升序、去重共享函数数降序、测试 ID 升序排序。双方路径仅允许原种子与其冻结邻居，继续使用已有实例路径，不拼接不同执行实例。缺失种子证据保留未知。

## 快照和交付

`PLAN/.g-iteration/` 保存宿主上下文、逐轮快照和原子替换的 `head.json`。快照绑定任务/base/方法/会话、工作区、任务输入和材料哈希，保存完整判断、预测、pending、固定池、轮次、时间和内容校验。

先原子保存轮次文件，再原子替换 head，head 的替换是提交点。未进入 head 的临时/孤立轮次不会被恢复。写新轮次中断时旧提交继续可用；预算回收时若最新已提交记录损坏，可沿 head 中的已提交历史回退到最近有效记录。head 损坏或没有有效记录时继续失败，不凭目录中的文件猜测提交完成。

正常 finalize 只接受已收敛快照，校验候选结构和冻结身份后写正式 draft，宿主再次检查工作区和身份。G 不要求 decisions.py 或 D2 调查审计。

仅 G 的 launcher 覆盖原生剩余 token 提醒阈值为 `[10000]`，prompt 要求收到提醒时“检查待调查规模，及时提交已完成轮次”；没有字节/provider usage 推算或强制截断。原总 token、时间限制和旧组配置保留。

宿主仅从终端 `turn.failed` 事件识别明确的 `shared rollout token budget exhausted`。在工作区、会话、材料和候选契约核对通过后，打包最后有效已提交快照；不依赖额外模型回合，不使用未提交轮次。pending 可非空，因此记录为 `ROLLOUT_RECOVERED`，不声称调查收敛或 SDD 材料已完成。没有快照、其他错误或工作区变化仍失败。正常结果记录为 `NORMAL`；`g-delivery.json` 同时保存旧规则口径，供第三步报告实际交付与旧失败规则的两种统计。

## 文件与接口

|文件|职责|
|---|---|
|`g_bundle.py`|复用分页 TI/shared 和第一步树，生成 G 独立材料包|
|`g_reader.py`、`g_search.py`|menu、两页 TI、校准权重的紧凑搜索、调用树、命中引用与冻结池阅读；不修改公共引擎权重|
|`batch/public_detect/iteration.py`|首轮池、增量判断、原子完整快照、状态和正常 finalize|
|`batch/g_iteration.py`|G prompt、宿主正常交付与预算回收校验|
|`batch/stages.py` 的 G 分支|初始化上下文、单档提醒、预算识别和封存接入|
|`g_step2_acceptance.py`|22 base 离线发布、协议回放和源产物哈希链核验|
|`tests/test_g_iteration.py`|真实 CLI、边界判断、故障注入及完整宿主封存路径测试|

## 验证与复用

2026-11-19 四仓库权重修订：最新材料为 `g-materials-20261119-v4`，沿用旧 TI/shared/trees 的字节；新执行根为 `g-experiment-20261119-v3`。实际新版验收见该目录的 `offline-acceptance.json`。以下 v2/v3 材料及旧执行根的记录均为历史，不作为新权重已验收的证明。

2026-11-19 后续菜单修订已发布为 `g-materials-20261119-v3`：采用 page1/page2 字段列表、唯一单字段读取模板，并删除 root_depth。第三步已完成 90 个方法工作区和 66 个 G 专用容器组合预检，正式模型未启动，见 [第三步说明](G_STEP3.md)。下述 v2 记录保留为最初第二步离线验收历史。

第二步正式离线产物目录：
`/data2/wangzuohit/NLPU-experiments/test-intention/g-step2-offline-20261119-v2/`。

2026-11-19，22/22 个 base、53,249 个 base×测试定义的材料与离线流程全部通过；143 项回归检查通过，增加的独立读取器搜索/文件清单检查也通过。原 TI/shared 字节、全部树文件和偏移索引保持一致。没有模型请求、目标测试执行或容器启动。

`materials/<base>/` 是未来 Agent 输入；`simulations/` 是宿主的协议探针，不能作为实验预测或提供给正式 Agent。`acceptance.json`、`pin-verification.json` 和 `progress.json` 保存状态及材料引用。v1 因独立读取器产生清单外 bytecode 而作废；v2 在导入其他模块前禁用 bytecode 写入，并增加独立 CLI 后的文件清单检查。

重建使用新的输出目录：

```bash
python3 -m experiment.test_intention.g_step2_acceptance \
  --graphs /path/to/static-call-g-step1-20261118-v1 \
  --output /path/to/fresh/g-output
```

已有产物可用相同命令加 `--verify-only` 复核，不重建、不调用模型。校验包含原第一步范围与各 base manifest 哈希、TI/shared 字节一致、全部树文件与记录偏移一致、真实搜索排序/得分一致、两页复原原 TI、多种子池完整去重、双方路径、正常空交付和预算回收。单元故障检查覆盖未完成写入、最新损坏、错误会话、改动工作区、非预算错误与无快照。

离线检查不代表三种 SDD 已在容器中运行，也不产生定位 P/R/F1 或 token 收益结论；这些留到第三步。
