# claudex 0.5：1M 上下文约定、网关与诊断的订正、显示名与文字

- 日期：2026-12-05。
- 说明：在 `docs/specs/2026-12-05-profile-slots-design.md`（0.4）之上的修订，发布 0.5.0。取代 0.4 设计里压缩窗口的部分（1.5 末条“已知的限制”里讲 `autoCompactWindow` 的一句）与 `docs/specs/2026-12-01-rewrite-design.md` 里 `compact_factor` 的规定，其余沿用。实施计划写在本文件第 2 节。
- 范围外：会话里以 `/fast` 切换 Codex 的 Fast 档（记进 iteration 的路线图）；`antigravity` 类来源的新功能（额度分组的显示、按档位改写 id 的影响）；网关配置的其余生成规则；推理档位的换算；视图目录；profile 的五个位置与记住主模型的规则；两项验收时的观察，即从主目录启动时使用者的用户设置同时作为共享项目设置加载，以及经网关时 `/status` 显示 `Auto mode server: Enabled`，这两项作为验收余项另行查清，不改代码。

## 1. 设计

### 1.1 1M 上下文约定

**约定**。claudex 只使用一次请求最多能送入不少于 900000 token 输入的模型；取不到这个量的模型同样当作不达标。理由：Claude Code 对不认识的网关 id 按 1M 的窗口计算上下文，会话里增长的是每次请求的输入（此前的全部对话），所以衡量模型够不够大，看的是一次能送入多少输入；约定之后 claudex 不再为每个模型做窗口的兼容与动态调整。

**几个量**。

- 总窗口：一次请求里输入与输出合计的上限。
- 预留：Claude Code 在每次请求的 `max_tokens` 里为回答预留的长度。实测（2026-12-05，Claude Code 2.1.337，本地假网关）：不认识的 id 是 32000；`/model` 行写了 `behavesAs` 的 id 是 128000（所写的是一个当前的 Claude 型号）；上一次回答以 `stop_reason=max_tokens` 在 32000 处截断之后，接着写的那一次是 128000。
- 输入上限：一次请求最多能送入的输入。上游一般要求输入加预留不超过总窗口；也有上游不论请求预留多少都固定一个输入上限（OpenAI 的模型以总窗口减去它自己的回答上限作为输入上限）。

**取值**。

1. 配置 `[models."<引用>"].context` 写的是输入上限，直接采用。厂商直接给出输入上限的照抄；只给总窗口的，写总窗口减去预留。
2. 配置没有写时，订阅来源取网关模型定义的 `context_length`，`openrouter` 类来源取 OpenRouter 目录条目的 `context_length`；这两个都是总窗口，减去预留之后作为输入上限。预留取 32000，模型写了 `behaves_as` 时取 128000（常量 `RESERVE_DEFAULT`、`RESERVE_BEHAVES`，旁注实测的版本与日期）。
3. `openai`、`anthropic` 类来源没有外部数据，只能在配置里写 `context`。写了 `catalog` 的模型从目录取名字、参考单价与分数，不取上下文：上下文的上限以网关与各来源为准。
4. 厂商报的回答上限（例如目录的 `top_provider.max_completion_tokens`）不参与计算，因为它只说明回答最多能写多长，不是每次都会预留的长度。
5. 阈值是常量 `MIN_INPUT = 900_000`，不设配置键。

**不可用**。

6. 输入上限小于阈值或者取不到的模型不可用。`Lineup` 增加 `unusable: Mapping[str, Unusable]`，键是模型引用，`Unusable` 带完整的 `Model`、原因（不足或取不到）、换算之后的输入上限（取不到时为 None）与出处（配置、网关定义、目录或没有）；不可用的模型不放进 `Lineup.models`，`Lineup.get` 只查可用的模型。
7. 凡是“这个模型在不在清单里”的判断处，都先查 `Lineup.unusable`，命中时按不可用处理，写明原因、读数与出处，不报“不在清单里”：
   - 启动（`launch._missing`、`launch._lineup_for`）：这一次用到的模型不可用时中止启动，报错写明模型、出自哪个 profile 的哪个键或哪个启动选项、输入上限的读数与出处、解决的办法（在 `[models]` 里写 `context`，或者换一个模型）；不可用的模型不进入等待网关清单的轮询。
   - `/model`（`launch._picker`）与 `menu` 的展开：略去不可用的模型。
   - 记住的主模型（`launch.use_remembered`、`launch.settle_remembered`）：不可用时这一次从 `main` 开始，提示写明不可用的原因。
   - 诊断：profile 一节的五个位置与 `menu`、模型一节对 `[models]` 条目的检查，都按不可用报出，不建议“删去这一节”。
   - 探测：可以探测不可用的模型，取它在 `Unusable` 里的元数据。
8. `claudex models` 在可用的模型之后另列“不可用”一组，每行写明原因与读数；这一组的行不以“两个空格加来源名”开头，补全脚本因此不会把它们补给启动选项。`--json` 每个模型加 `usable`（布尔）、`unusable_reason`（字符串或 null）与 `input_limit`（整数或 null），原有的 `context` 键删去（它的含义变成了输入上限，与 `input_limit` 重复），不可用的模型也在列表里；会话记录文件里的同名键一并改名为 `input_limit`。
9. 诊断的模型一节对每个不可用的模型报一行：被某个 profile 的五个位置用到记为问题，只被 `menu` 用到或者没有被用到记为提醒。原来的“缺少：上下文长度”并入这一行。取不到输入上限的原因是这一次的数据源缺席（订阅来源而网关没有运行、缓存里也没有这个 id，或者 OpenRouter 目录这一次没有取到）时，只记说明，写明没有取到数据、没有核对输入上限，不给出写 `context` 的办法，因为启动时数据源多半在场；启动时的判定不受影响。

**压缩**。

10. 去掉 `compact_factor` 键、启动设置里逐模型的 `autoCompactWindow`、常量 `MIN_COMPACT_WINDOW` 与 `MAX_COMPACT_WINDOW`，以及诊断里讲压缩窗口的一行。`compact_factor` 与更早的 `compact_window_factor` 改为专门的报错，写明 0.5 起不再需要、删去即可。
11. 启动时不再从环境里清掉 `CLAUDE_CODE_AUTO_COMPACT_WINDOW`：当初清掉它是为了不与逐模型的窗口相抵，0.5 不再写这些窗口，使用者可以用它自己控制压缩。

**例外**。

12. 写了 `behaves_as` 的模型，Claude Code 按所写的 Claude 型号计算窗口与预留，窗口可能小于 1M（实测见过 200000，项目档案“Claude Code 在专用启动设置与视图目录下的行为”§4.2）。诊断对写了 `behaves_as` 的模型报一行提醒，README 写明这一例外。
13. 截断之后接着写的那一次预留 128000：会话的输入已经超过总窗口减去 128000、又恰好碰上一次超长的回答时，这一次请求可能超出上游的限制。Claude Code 会按上游报出的上限重试（变更说明 2.1.330），这种重试在网关之后没有实测。README 写明这一情形。
14. 网关配置里通用来源的 `max-context-length` 照旧：写配置的 `context`，`openrouter` 类来源没有写时写目录给出的总窗口。这个值只用于网关对外报告的清单，不影响 claudex 的判定。

### 1.2 网关进程没有记录时

`claudex gateway stop` 与 `restart` 依据状态目录里的进程记录 `gateway-process.json` 找到网关进程。早先版本启动的网关没有这份记录时，0.4 的 `stop` 报“网关没有在运行”而什么也不做，`restart` 随后发现端口上的网关健康就沿用它，却打印“网关已拉起”。网关会热加载生成的配置，所以功能照常，但 `stop` 与 `restart` 对这个进程不起作用，输出又让使用者以为已经重启。改为：

1. `stop` 读不到记录、或者记录里的进程已经不在时，在 `/proc` 里找相符的进程：`/proc/<pid>/exe` 解析之后（去掉“ (deleted)”后缀）位于网关安装目录解析之后的路径之下，并且命令行里 `-config` 之后正是生成的配置。找到就照常结束它，返回真。没有找到而端口上的网关健康时，不结束任何进程，报错写明“端口 <port> 上的网关不是 claudex 启动的”与处理的办法，以退出码 1 结束；端口上也没有健康的网关时，照旧报“网关没有在运行”。找进程只读 `/proc`，不运行外部命令；读到的其他进程的命令行不写入任何输出、日志与报错。
2. `restart` 先 `stop`：`stop` 报错时 `restart` 随之中止，退出码 1。`stop` 成功之后 `ensure_running` 新启动进程时打印“网关已启动”；万一在两步之间另有一个 claudex 抢先启动了网关，`ensure_running` 会沿用它，这时打印“网关已在运行，没有重启”，退出码 1。
3. `gateway start` 的输出改为“网关已启动”“网关已在运行”，退出码照旧为 0。
4. `claudex doctor` 的网关一节在网关健康而没有进程记录时，用第 1 条的判据区分两种情形：找到相符的进程，记为提醒“网关在运行，但没有进程记录；claudex gateway restart 会找到它并重启”；找不到，记为问题“端口 <port> 上的网关不是 claudex 启动的”。

### 1.3 探测

1. 发给模型的请求使用单独的客户端，超时 120 秒（常量 `PROBE_TIMEOUT`）；管理接口照旧 5 秒。依据：实测里经网关送入约 87.6 万 token 的请求，首字用了约 15 秒（2026-12-05），探测的请求小得多，120 秒留足余量。
2. 一个模型的请求失败之后，立即对网关做一次健康检查：网关健康，就把这次失败（超时、连接中断、上游错误）记在这个模型的结果里，跳过这个模型其余的检验，接着探测下一个模型；网关不健康，整批中止。
3. 图片输入的检验照旧：上游接受带一张小图的请求即记为接受；结果的文字写成“上游接受带图片的请求”，不写“接受图片输入”，因为这一项不能说明上游读到了图片。
4. README 第 9 节注明：每个模型至多发出若干个请求，模型多或者上游慢时探测要较长的时间。

### 1.4 诊断报出凭据的状态

`doctor` 的“key 与登录”一节原来只看网关的凭据清单里有没有这一类的条目，所以凭据被网关停用之后仍然报“有凭据”。

1. 先从网关 v8.1.8 的源码读出凭据清单里与状态有关的字段与取值集合，写进项目档案“CLIProxyAPI v8：claudex 用到的配置与接口”，再按读数实现。这些字段包括 `disabled`、`status`、`status_message`、`unavailable`、`requires_sign_in`、`cooldowns`、`quota_blocked` 与 `tos_appeal_url`；源码里只在上游以违反服务条款为由拒绝时写入申诉链接，并把凭据设为停用。
2. 判定：停用（`disabled` 为真，或者 `status` 为 `disabled`）与需要重新登录（`requires_sign_in` 为真）记为问题；冷却中（`cooldowns` 非空或 `quota_blocked` 为真）只记提醒，不使 `doctor` 以失败结束；处于错误状态（`status` 为 `error` 而不在冷却、也不需要重新登录，例如访问令牌过期）同样只记提醒。停用与错误两类的行附上网关给出的 `status_message`。
3. 按来源汇总：同一类有几份凭据时，有一份可用就算这个来源可用，其余停用、冷却或处于错误状态的记提醒；处于错误状态的凭据不算可用。停用与需要重新登录的凭据，在这个来源另有可用的凭据时记提醒，否则记问题，与是否被 profile 用到无关。凭据全部处于错误状态、一份可用的都没有时，另报“来源 X 没有可用的凭据”，被某个 profile 的五个位置用到记为问题，否则记为提醒。
4. 申诉链接不为空时，写明上游以违反服务条款为由停用了这份凭据、申诉的入口记在网关的凭据记录里；链接本身不打印、不写入任何文件与缓存，因为它可能带有账户的标识。
5. 凭据可用、而这个订阅来源在网关的清单里一个模型都没有时：被某个 profile 的五个位置用到记为问题，否则记为提醒。
6. `quota.py` 选取凭据时与诊断采用同一个判断（一个函数）：在 `disabled` 与 `status == "disabled"` 之外，再排除需要重新登录与处于错误状态的凭据。

### 1.5 显示名

1. 显示名的取值次序：配置的 `name`；模型对应的 OpenRouter 目录条目的名字，去掉开头的“<厂商>: ”；网关模型定义的名字；上游 id。
2. 对应关系只经 `catalog`（以及 `openrouter` 类来源自身的条目），不按名字猜测，与参考单价、分数采用同一个条目。
3. 显示名出现在 `/model` 的标签、`ANTHROPIC_DEFAULT_<级别>_MODEL_NAME` 与状态栏的模型名里，三处随之变化。

### 1.6 给使用者看的文字

1. 状态栏的来源标签（`slots` 的 `limits_label`，或者 `after_limits` 的第一项）与 `/model` 的说明只写来源名，不写来源类型；`claudex models` 与诊断里需要类型时另写“类型 <type>”。
2. “<级别> 级”一律写成“<级别> 级别”，“这一次的 opus 级”写成“这一次的 opus 级别”。范围是程序的输出、README、`docs/architecture.md`、`docs/iteration.md` 与 `docs/surveys/`；`docs/decisions.md`、`docs/specs/`、`docs/plans/` 是不回头修改的记录，不改。`AA <分数>` 照旧。
3. 诊断里数据来源的一行按来源类型写：订阅来源“来源 X 的模型定义取自网关”或“……取自缓存”；`openrouter` 类来源“来源 X 的目录取自 OpenRouter”或“……取自缓存”；两者都取不到时写“没有取到模型定义，网关与缓存里都没有”或对应的目录；`openai`、`anthropic` 类来源没有外部数据，不写这一行。`claudex models` 的来源行写成“来源 X（类型 <type>）：<上面的说法>”，诊断与它共用同一个函数。profile 一节写“profile X 的 fable 级别”，“的”与英文之间加空格。
4. 其余面向使用者的字符串按下面几类订正：“写进”“并进”“加进”写“写入”“并入”“加入”；单音节动词带较长宾语时换成双音词（“用”写“使用”，“取”写“采用”或“选取”，“选”写“选择”，“改”写“修改”）；“拉起”写“启动”，“不认识的”写“无法识别的”，“不对”写“不正确”；拼接之后多出或缺少的空格；代入某些取值之后读不通的句子（选项表为空、范围没有上限、来源为空、`--fast` 的提示）。“所选→实际”的箭头记法保留。

### 1.7 额度

1. 网关从响应头记下的逐模型额度信号，`claudex quota` 里称“模型 <id>”，不再写“图像”，因为这些信号也来自文本模型；`quota --json` 里这一组的键由 `images` 改名为 `model_signals`。状态栏照旧不显示它们。
2. 重置时刻已经过去的窗口，`claudex quota` 写“已过期（记于 <时刻>）”，状态栏不显示，改写的 `rate_limits` 与附加行都不含它。记下的时刻：逐模型信号取信号的观测时刻，其余窗口取这个来源的读取时刻。
3. 取不到窗口长度时，标签写“主窗口”“次窗口”；Antigravity 的桶取不到名字时写“额度”。不再露出 `primary`、`secondary`、`bucket`。

### 1.8 兼容

0.x 不承诺兼容。不兼容的变化：

- 配置里的 `compact_factor` 报错，删去即可。
- 输入上限不足 900000 或者取不到的模型变为不可用。`openai`、`anthropic` 类来源的模型都要在 `[models]` 里写 `context` 才能使用；配置里引用不可用模型的 profile 启动时报错。`context` 的含义写明为输入上限；为了提前压缩而故意把 `context` 写小的旧用法会使模型不可用。
- 启动设置里不再有 `autoCompactWindow`；启动时不再清掉环境里的 `CLAUDE_CODE_AUTO_COMPACT_WINDOW`。
- `claudex models` 另列“不可用”一组；`--json` 每个模型的 `context` 改为 `input_limit`（输入上限），新增 `usable`、`unusable_reason`，不可用的模型也在列表里。
- 显示名改取 OpenRouter 目录的名字并去掉厂商前缀，`/model` 的标签、`ANTHROPIC_DEFAULT_<级别>_MODEL_NAME` 与状态栏的模型名随之变化。
- 状态栏 `slots` 的 `limits_label` 与 `after_limits` 里的来源只含来源名；键不变。
- `gateway stop` 会结束没有记录而身份相符的网关；端口上的网关不是 claudex 启动的时候报错，退出码 1；`restart` 随之中止，没有真正重启时退出码 1。
- `claudex doctor` 新增记为问题的情形（不可用的模型被五个位置用到、凭据停用或需要重新登录、订阅来源没有任何模型），原来退出码为 0 的环境升级之后可能为 1。
- `claudex quota --json` 的 `images` 改名为 `model_signals`；每个窗口新增 `recorded_at`。
- `claudex probe` 的图片一项改了文字。
- 若干输出的措辞变化。

版本号升到 0.5.0。附注 tag 的“兼容”一节依次写明：先删去配置里的 `compact_factor`，再运行 `claudex doctor` 检查各 profile 用到的模型，为 `openai`、`anthropic` 类来源的模型写 `context`。

### 1.9 验证

- 测试：输入上限的换算（配置照用、总窗口减 32000、带 `behaves_as` 减 128000、回答上限不参与）；阈值两侧各一例与取不到一例；不可用的模型在启动、`/model`、`menu`、记住的主模型、诊断的三处、`models` 的文本与 `--json`、探测里的表现，以及启动时不为不可用的模型等待；`compact_factor` 的报错；启动设置没有 `autoCompactWindow`、环境里的 `CLAUDE_CODE_AUTO_COMPACT_WINDOW` 被保留；没有记录的网关从 `/proc` 找到并结束、找不到时报错不结束、`restart` 的两种输出与退出码；探测里一个模型超时其余照常、网关不健康时整批中止；凭据状态各字段的判定、按来源汇总、申诉链接不出现在任何输出里；显示名的取值次序；额度的过期、窗口标签与 `model_signals`。每个新用例都先看它失败，再写实现。措辞的改动只在测试断言措辞时同步。
- 全量测试、ruff、ruff format、basedpyright、补全脚本的 shellcheck 与 shfmt 都为零。
- 发布之后由使用者重装，在真实会话里核对：`/model` 的标签与说明、状态栏的来源标签；`claudex doctor` 的模型、网关、凭据三节；`claudex probe` 跑完 Codex 的全部模型；`claudex gateway restart` 的输出。

## 2. 实施计划

- 目标：按第 1 节实现 claudex 0.5。
- 方法概述：分四批，先做影响面最大的 1M 约定（包括测试夹具的迁移），再做网关、探测与诊断，然后是显示名与额度，最后统一订正文字与文档，使文字的改动不与前三批的逻辑改动交叉。
- 范围外：见本文件头部。
- 分支：worktree `feat-context-1m`。
- 批次：4。

### Global Constraints

- 阈值 900000，按输入上限比较；配置的 `context` 是输入上限；外部的总窗口减去预留（32000，带 `behaves_as` 时 128000）；回答上限不参与（1.1 取值第 1 至 5 条）。
- 不可用的模型进 `Lineup.unusable`，不进 `Lineup.models`；凡是“在不在清单里”的判断处都先查 `unusable`，命中时按不可用报告（1.1 不可用第 6、7 条）。
- 共享夹具不得调低 `MIN_INPUT` 或两个预留常量；低于阈值或取不到上下文的模型只出现在专门的用例里（1.9）。
- 凭据的申诉链接不打印、不写入任何文件与缓存（1.4 第 4 条）；key 不进入命令行、日志、报错与缓存（`AGENTS.md`“本项目特有的约定”）。
- 找网关进程只读 `/proc`，不运行外部命令，不结束身份不符的进程，读到的其他进程的命令行不写入任何输出（1.2 第 1 条）。
- 测试全部离线，假网关与假服务的应答形状照项目档案的读数（`AGENTS.md`）；凭据状态字段的形状照项目档案“CLIProxyAPI v8：claudex 用到的配置与接口”新增的读数。
- 源码里不出现具体的模型名与网关的版本号（`AGENTS.md`）。
- 每批一个提交，提交之前全量测试与三项检查为零；每个新用例先看它失败（本 plan 的批次依赖图与 1.9）。

### 文件结构

| 文件 | 动作 | 职责与改法 | 消费者 |
| --- | --- | --- | --- |
| `src/claudex/config.py` | 修改 | 删去 `compact_factor` 的读取与默认值，`compact_factor`、`compact_window_factor` 改为专门的报错；文字按 1.6 | `launch.py`、`doctor.py`、`tests/test_config.py` |
| `src/claudex/lineup.py` | 修改 | `MIN_INPUT`、`RESERVE_DEFAULT`、`RESERVE_BEHAVES`；输入上限的换算与出处；`Unusable` 与 `Lineup.unusable`；显示名的取值次序（1.5） | `launch.py`、`doctor.py`、`cli.py`、`probe.py`、`tests/test_lineup.py` |
| `src/claudex/launch.py` | 修改 | 删去 `autoCompactWindow`、两个常量与 `CLEARED_ENV` 里的 `CLAUDE_CODE_AUTO_COMPACT_WINDOW`；`_missing`、`_lineup_for`、`_picker`、`use_remembered`、`settle_remembered` 按 1.1 第 7 条；`_describe` 只写来源名；文字 | `tests/test_launch.py` |
| `src/claudex/cli.py` | 修改 | `models` 的“不可用”一组与 `--json`；`gateway start`、`stop`、`restart` 的输出与退出码；`quota` 的标签与 `model_signals`；文字 | `tests/test_cli.py`、`src/claudex/templates/completion.bash` |
| `src/claudex/doctor.py` | 修改 | 删去压缩窗口一行与对 `launch.MIN_COMPACT_WINDOW` 的引用；模型一节的不可用行、`[models]` 检查、`behaves_as` 提醒；profile 一节的五个位置与 `menu`；网关一节缺记录的两种情形；凭据状态；数据来源一行；文字 | `tests/test_doctor.py` |
| `src/claudex/gateway/process.py` | 修改 | `stop` 在没有记录时从 `/proc` 找出网关进程并核对身份；端口上健康而找不到时报错 | `cli.py`、`doctor.py`、`tests/test_gateway_process.py` |
| `src/claudex/probe.py` | 修改 | 单独的客户端与超时；失败之后的健康检查；不可用模型的元数据；图片一项的文字 | `cli.py`、`tests/test_probe.py` |
| `src/claudex/quota.py` | 修改 | 凭据可用性的共用判断；逐模型信号的标签与改名；过期；窗口与桶的标签 | `statusline.py`、`doctor.py`、`cli.py`、`tests/test_quota.py` |
| `src/claudex/statusline.py` | 修改 | 来源标签只写来源名；不显示过期的窗口 | `tests/test_statusline.py` |
| 其余 `src/claudex/` 下的模块与 `gateway/` 下的模块 | 修改 | 只订正文字（1.6 第 4 条） | 对应的测试 |
| `src/claudex/templates/claudex.toml` 与 `examples/claudex.toml` | 修改 | 删去 `compact_factor` 一行；示例模型的 `context` 改为达标的输入上限并在注释里写明含义；文字按 1.6；两份逐字相同 | `tests/test_templates.py` |
| `tests/fake_gateway.py`、`tests/fake_services.py`、`tests/conftest.py` 与各测试文件的配置 | 修改 | 共享夹具里模型的上下文迁移到达标的取值；凭据清单的状态字段 | 全量测试 |
| `tests/` 下对应的测试文件 | 修改 | 第 1.9 节列出的用例 | 全量测试 |
| `README.md` | 修改 | 第 1 节“运行时取得”的限定；第 5 节删去 `compact_factor`、写明 1M 约定、`context` 的含义（输入上限）、哪些来源必须手写与查找真实上限的办法、`behaves_as` 与截断之后的两个例外；第 5.3 节的表（上下文、显示名两行与“取不到不是错误”一句）与示例；第 6、9、10、11、12 节随行为与措辞同步；第 14 节新增“从 0.4 升级”；第 3 节安装命令的 tag 在发布时改 | 使用者 |
| `docs/architecture.md` | 修改 | 1M 约定写进设计原则；第 93 行分工表里“按模型的压缩窗口”一项；网关进程的找法；第 3 行补上 0.4 与 0.5 两份设计的指向 | 维护者 |
| `docs/surveys/cliproxyapi.md` | 修改 | 凭据清单的状态字段与取值集合、TOS 停用时网关写入的字段（源码） | `doctor.py`、`tests/fake_gateway.py` |
| `docs/surveys/claude-code-launch-settings.md` | 修改 | 2.1.337 的预留读数（32000、128000、截断之后 128000）；启动设置不再写 `autoCompactWindow` | `lineup.py`、`launch.py` |
| `docs/specs/2026-12-05-context-and-wording-design.md` | 新建 | 本文件 | `docs/decisions.md` |
| `docs/decisions.md`、`docs/iteration.md` | 修改 | 记下 0.5 的决定；路线图加“会话里以 `/fast` 切换”一条 | 维护者 |
| `src/claudex/__init__.py` | 修改 | 发布时 `__version__` 改为 0.5.0 | README、tag |

### 批次依赖图

| 批次 | 内容 | 依赖 | 改动面 | 可并行性 |
| --- | --- | --- | --- | --- |
| 1 | 1M 约定（1.1）与夹具的迁移 | 无 | config、lineup、launch、cli 的 `models`、doctor 的模型与 profile 两节、两份模板、共享夹具、对应测试 | 串行 |
| 2 | 网关进程、探测与凭据状态（1.2、1.3、1.4） | 1（doctor 的模型一节、`Lineup.unusable`） | process、cli 的 `gateway`、probe、doctor 的网关与凭据两节、quota 的凭据判断、fake_gateway、对应测试、项目档案“CLIProxyAPI v8：claudex 用到的配置与接口” | 串行 |
| 3 | 显示名与额度（1.5、1.7） | 1（lineup） | lineup 的显示名、quota、statusline、cli 的 `quota`、对应测试 | 串行 |
| 4 | 文字与文档（1.6） | 1、2、3 | 全部模块的面向使用者的字符串、README、architecture、两份项目档案 | 串行 |

批 1 改动清单的数据结构，后面三批都建立在它之上，所以排在最前；共享夹具在批 1 开头迁移，后面各批的测试都依赖它。批 2 与批 3 都改 `doctor.py` 与 `quota.py` 的相邻部分，串行以免冲突；批 4 统一订正文字，排在最后，使措辞的改动不与逻辑改动交叉，每批也能独立回退。

### 任务

- [ ] **T1.0 夹具的迁移**：Modify `tests/fake_gateway.py`、`tests/fake_services.py`、`tests/conftest.py` 与各测试文件里的模型配置，使共享夹具里的模型在 1M 约定下都可用（网关定义与目录的 `context_length` 不小于 932000，`openai`、`anthropic` 类来源的测试配置写 `context`）；低于阈值或取不到的情形只留给 T1.1 以后的专门用例。
  验证：在改动实现之前运行全量测试仍为零（迁移不改变 0.4 的行为）。
- [ ] **T1.1 输入上限与可用性**：Modify `src/claudex/lineup.py`，加三个常量、输入上限的换算与出处、`Unusable` 与 `Lineup.unusable`；写了 `catalog` 的模型不从目录取上下文（1.1 取值与不可用第 6 条）。
  Interfaces：Produces=`lineup.Unusable`（`model`、`reason`、`input_limit`、`origin`）、`Lineup.unusable`、`lineup.MIN_INPUT`、`RESERVE_DEFAULT`、`RESERVE_BEHAVES`；`Lineup.get` 只查可用的模型。
  验证：`tests/test_lineup.py` 覆盖配置照用、总窗口减 32000、带 `behaves_as` 减 128000、回答上限不参与、阈值两侧与取不到、`catalog` 不提供上下文，每例先看失败。
- [ ] **T1.2 去掉压缩窗口**：Modify `src/claudex/config.py`、`src/claudex/launch.py`、`src/claudex/doctor.py`、两份模板（1.1 第 10、11 条）。
  验证：`tests/test_config.py` 的报错用例；`tests/test_launch.py` 断言启动设置没有 `autoCompactWindow`、环境里的 `CLAUDE_CODE_AUTO_COMPACT_WINDOW` 被保留（改写原来断言它被清掉的两处）；`tests/test_templates.py`。
- [ ] **T1.3 启动、`/model`、`menu` 与记住的主模型**：Modify `src/claudex/launch.py` 的 `_missing`、`_lineup_for`、`_picker`、`use_remembered`、`settle_remembered`（1.1 第 7 条）。
  Interfaces：Consumes=`Lineup.unusable`。
  验证：`tests/test_launch.py` 覆盖不可用的模型中止启动且报错带读数与出处、不进入等待、`/model` 与 `menu` 略去、记住的主模型不可用时回到 `main`，每例先看失败。
- [ ] **T1.4 `models` 与诊断**：Modify `src/claudex/cli.py` 的 `models`、`src/claudex/doctor.py` 的模型与 profile 两节（1.1 第 8、9、12 条）。
  Interfaces：Consumes=`Lineup.unusable`；Produces=`models --json` 的 `usable`、`unusable_reason`、`input_limit`。
  验证：`tests/test_cli.py` 覆盖“不可用”一组的行不被补全脚本的抽取规则匹配；`tests/test_doctor.py` 覆盖不可用模型的分级、`[models]` 检查不建议删去、`behaves_as` 的提醒。
- [ ] **T2.1 网关进程**：Modify `src/claudex/gateway/process.py` 的 `stop`，`src/claudex/cli.py` 的 `gateway start`、`stop`、`restart`，`src/claudex/doctor.py` 的网关一节（1.2）。
  Interfaces：Produces=`process.stop` 在没有记录而从 `/proc` 找到并结束网关时返回真；端口上健康而找不到相符的进程时抛出 `GatewayError`。
  验证：`tests/test_gateway_process.py` 用复制进版本目录的假网关（不用指向解释器的符号链接）覆盖“没有记录、身份相符”（找到并结束）与“端口上健康而找不到”（不结束、报错）；判据比较的是 `/proc/<pid>/exe` 与安装目录两侧都解析之后的路径；`tests/test_cli.py` 覆盖 `restart` 的输出与退出码；`tests/test_doctor.py` 覆盖网关一节的两种情形。
- [ ] **T2.2 探测**：Modify `src/claudex/probe.py`（1.3）。
  验证：`tests/test_probe.py` 覆盖一个模型超时之后网关健康则其余照常、网关不健康则整批中止、不可用的模型可以探测。
- [ ] **T2.3 凭据状态**：先读网关 v8.1.8 的源码，把凭据清单的状态字段与取值集合写进 `docs/surveys/cliproxyapi.md`；再 Modify `src/claudex/quota.py`（共用判断）、`src/claudex/doctor.py`（1.4）、`tests/fake_gateway.py`。
  Interfaces：Produces=`quota` 里判断凭据可用的函数，供 `doctor.py` 调用。
  验证：`tests/test_doctor.py` 覆盖停用、需要重新登录、冷却、几份凭据的汇总、申诉链接不出现在任何输出里；`tests/test_quota.py` 覆盖停用与需要重新登录的凭据不被选取。
- [ ] **T3.1 显示名**：Modify `src/claudex/lineup.py`（1.5）。
  验证：`tests/test_lineup.py` 覆盖四级取值次序与“<厂商>: ”前缀的去除；`tests/test_launch.py` 覆盖 `/model` 标签与 `_NAME` 变量随之变化。
- [ ] **T3.2 额度**：Modify `src/claudex/quota.py`、`src/claudex/statusline.py`、`src/claudex/cli.py` 的 `quota`（1.7）。
  验证：`tests/test_quota.py`、`tests/test_statusline.py`（过期窗口不进 `rate_limits` 与附加行）、`tests/test_cli.py`（`model_signals`）。
- [ ] **T4.1 文字**：Modify `src/claudex/` 下各模块的面向使用者的字符串（1.6）；同一个词在全部字符串里一致。
  验证：全量测试；以被改掉的旧说法（“写进”“并进”“拉起”“不认识的”“ 级”等）检索 `src/claudex/`，命中清单为空或逐条说明保留的理由。
- [ ] **T4.2 文档**：Modify `README.md`、`docs/architecture.md`、`docs/iteration.md`、`docs/surveys/claude-code-launch-settings.md`（文件结构一节所列）。
  验证：README 里的命令与 `claudex help` 一致；以旧说法检索 `README.md`、`docs/architecture.md`、`docs/iteration.md`、`docs/surveys/`，不检索 `docs/decisions.md`、`docs/specs/`、`docs/plans/`；README 与文档的措辞与 1.6 一致。
