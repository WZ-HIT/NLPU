# 测试的静态两层调用数据

本模块实现 G 方案的第一步。它解析 base 源码、保存调用点，再为冻结 TI 中的每个测试定义生成两层视图。不导入目标项目、不运行测试、不调用模型。菜单、搜索与迭代尚属后续步骤。

这里得到的是**源码中的可能调用结构**。实际覆盖函数集合和既有“两层共享名单”继续来自原动态数据，不能用本模块的可达候选替换。

## 文件与职责

|文件|职责|
|---|---|
|`static_call_graph.py`|AST/作用域/模块索引、保守解析调用目标、生成并保存树、按测试读取|
|`static_call_graph_verify.py`|独立遍历 AST 调用位置，核对产物哈希、数据库、边、树和深度|
|`static_call_graph_publish.py`|从计划提取去重 base，顺序构建、校验并保存进度和汇总|
|`tests/test_static_call_graph.py`|边界语义、保存/读取、篡改检测、输入锁、批量发布验证|

## 输入与身份

通用构建输入为 Python 仓库路径、完整 base SHA、新的输出路径；不含任何 Scrapy 专用配置。可选传入已有 TI manifest 和 baseline lock，用来验证 base、源码哈希和测试身份。批量入口接收现有计划中的 PR/base 映射，不读取 PR 实现补丁、标签或最终测试。

有 TI manifest 时，测试身份必须与其 SQLite 清单逐项一致。单独使用时沿用现有 TI 的源码定义枚举规则：`test/` 或 `tests/` 下模块/类直接定义的、名称以 `test` 开头且非 fixture 的函数。它不是 pytest 收集器，不会扩张继承别名或参数化运行实例。仓库中的嵌套函数、helper 与生产函数仍独立建立节点。

目前适用于 Python 3.11+ 可解析的源码，第三方库不导入、不递归解析。生成式表达式和动态类型会限制解析能力；每个未解析调用点都会保留。

## 层级与解析状态

```text
test_case                      根，第0层
  └─ helper                    第1层
       └─ production_function  第2层；其后调用在当前视图中截断
```

helper 正常消耗一层。`object_factory().work()` 中工厂与 `work` 是调用者主体内两个不同的显式调用点；不会仅因表达式嵌套就制造 `factory → work` 这条边。调用点 ID 包含起始和结束位置，区分共用起点的链式调用。

|状态|含义|是否展开|
|---|---|---|
|`resolved`|一个仓库内词法目标，未发现当前规则能识别的不确定性|至多展开到第二层|
|`ambiguous`|多个候选，或装饰器等因素令分派不确定|保留候选，停止展开|
|`external`|能定位到外部符号|保留为外部叶子|
|`unresolved`|参数/返回值/接收对象等无法定位|保留调用表达式及原因|

`resolved` 仍是静态词法结论，并非运行时调用证明。多继承采用保守的基类候选并集；不做完整运行时 MRO、跨过程参数/返回值求解、初始化属性类型推断或猴子补丁模拟。循环赋值、异常中间状态与分支合流保留不确定性。外部工厂的返回对象无法自动推断为某个内部类。

普通函数、模块导入/别名、可定位的重导出、`self/cls`、继承方法、零参数 `super()` 和简单内部实例赋值都有解析支持。构造调用带 `kind=constructor`，保存类和可定位构造方法；多个构造候选保留不确定性。自定义装饰器/描述符可能改变真实调用行为，因此不沿这些候选继续展开。

仅被作为参数传入的回调，不增加调用边。隐式 fixture/setup/teardown、装饰器应用、类体执行和上下文管理器协议不冒充测试主体中的直接调用。嵌套函数和 lambda 的主体调用归属于自己的节点；定义时真正出现的默认值/装饰器表达式调用归属外层。生成器表达式的延迟主体标记为 `deferred_call_candidate`，不加入直接可达候选集合。

树中的 `expanded`、`leaf`、`depth_limit`、`cycle_reference`、`uncertain_target` 区分展开、无显式下层调用、深度截断、循环引用和不确定分支。外部及无目标调用保存在 `calls` 中，没有内部 `branches`；它们不是漏存。源码语法错误另记于 manifest/summary 的 `parse_errors`；使用冻结 TI 时，若解析失败使预期测试身份缺失，构建失败。

## 单 base 构建和读取

在 NLPU 根目录执行：

```bash
python3 -m experiment.test_intention.static_call_graph build \
  --repository /path/to/base/repository \
  --base-sha FULL_40_CHARACTER_SHA \
  --material-manifest /path/to/paged/manifest.json \
  --baseline-lock /path/to/baseline-lock.json \
  --output /path/to/fresh/output

python3 -m experiment.test_intention.static_call_graph tree \
  --bundle /path/to/output \
  --test-id 'tests/test_example.py::TestExample.test_case'

python3 -m experiment.test_intention.static_call_graph_verify \
  --bundle /path/to/output \
  --repository /path/to/base/repository
```

Python 接口：

```python
from experiment.test_intention.static_call_graph import load_tree
tree = load_tree('/path/to/output', 'tests/test_example.py::TestExample.test_case')
```

`load_tree` 用 SQLite 中的偏移索引读取一个测试的 JSONL 行，并核对该行 SHA256，不必加载所有测试。

## 批量构建

```bash
python3 -m experiment.test_intention.static_call_graph_publish \
  --plan /path/to/frozen/plan.json \
  --baseline-root /path/to/batch/baselines \
  --material-root /path/to/static-ti-materials \
  --output /path/to/fresh/publication
```

逐 base 保存并打印进度，最终生成 `README.md` 和 `verification.json`。输出目录必须是新目录；不会覆盖旧实验，也没有模型重试或派发分支。使用通用路径约定 `<baseline-root>/<base>/repository`、`baseline-lock.json` 和 `<material-root>/<base>/paged/manifest.json`。

## 产物与校验

每个 base 保存 `functions.jsonl`、`calls.jsonl`、`test_trees.jsonl`、`calls.sqlite3`、`summary.json` 和 `manifest.json`。节点保存文件、限定名、行列位置和文件哈希；调用点保存表达式、调用者、目标候选、外部目标、状态、原因和控制上下文；树保存根和最多两层的调用分支及可达候选集合。SQLite 提供函数/调用者索引和树偏移。

manifest 保存构建代码版本/哈希、base、源码哈希、TI/shared 内容身份、输出哈希及能力限制。独立校验器不复用目标解析算法，而是重新遍历 AST，核对每个函数所属的显式调用位置，再核对 JSONL 与 SQLite、所有候选边、每棵树的完整调用点和深度/截断状态。校验通过说明保存结构与这些规则一致，不代表已经证明每条词法边都是实际运行边。

批量发布还会复核 TI 与 shared 构建前后的内容哈希。新静态数据单独存放，既有共享关系的内容和定义保持原样。

验证命令：`python3 -m unittest tests.test_static_call_graph -v`。

本次 22 个 base 的结果位于：
`/data2/wangzuohit/NLPU-experiments/test-intention/static-call-g-step1-20261118-v1/`。

## 本次完成结果

2026-11-18 17:30（Asia/Shanghai）全部 22 个 base 校验完成，范围与原实验 30 个 PR 的 base 映射相同。共保存 53,249 个 base×测试定义的树，跨 base 的同名测试分别计数。

- 41,376 个测试能够继续展开并展示第二层调用。
- 34,922 个测试的第一层含未知或不确定调用；它们的确定分支仍然保留，不能把整棵树理解为解析失败。
- 独立 AST 校验共复核 469,367 个函数内调用点，源码语法错误为 0。
- 本模块与原静态 TI/BM25 的 53 项测试通过，4 个新增 Python 文件的编译检查通过。

产物的 `README.md` 有逐 base 汇总；`examples/` 中保存 `helper.json`、`production.json` 和 `unknown.json` 三棵真实树。例如：

```text
tests/test_commands.py::TestMiscCommands.test_list      第0层
  └─ tests/utils/cmdline.py::call                       第1层，测试 helper
       ├─ scrapy/utils/test.py::get_testenv             第2层，后续截断
       └─ subprocess.call                              第2层，外部符号
```

该例只描述父进程源码中的显式调用；不会由 `subprocess.call` 猜测或展开子进程实际执行的 Scrapy 函数。已有动态 shared 保持原定义和内容，下一步可以分别把 TI、shared 和本静态树接到 menu。
