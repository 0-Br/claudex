# Claude Code 在专用启动设置与视图目录下的行为

本档案记载 Claude Code 在两种安排之下的行为：一份以 `--settings` 传入的专用启动设置，模型请求经 `ANTHROPIC_BASE_URL` 发往本机的网关；一个由 `CLAUDE_CONFIG_DIR` 指向的视图目录，其中通过链接与普通会话共用历史和指令。读数出自官方文档、变更说明与对一个假网关的实验。各节回答下面的问题：

- §1“要点”：哪些行为已经实测，哪些只有文档，哪些没有核实。
- §2“读数怎样得到”：实验的形态，读数在什么条件下成立。
- §3“`/model` 的清单：`modelPicker` 与四个级别的变量”：选择器里列出哪些行，显示名与说明从哪里来。
- §4“不认识的模型 id、`behavesAs` 与 `modelSettings`”：网关的模型 id 按什么规格对待，怎样按模型设定压缩窗口与推理强度。
- §5“主模型由谁决定：`model`、`ANTHROPIC_DEFAULT_MODEL` 与 `availableModels`”：几处设置同时出现时会话以哪个模型启动。
- §6“会话里的选择保存到哪里”：`/model`、`/effort` 的保存写入哪个文件，以及能否关掉这项保存。
- §7“`CLAUDE_CONFIG_DIR` 与由链接组成的配置目录”：经链接读写配置、会话记录与 `.claude.json` 的表现。
- §8“项目一级的设置与权限规则的保存位置”：项目设置在哪里，从主目录启动时权限规则写入哪个文件。
- §9“请求、鉴权与网关的模型发现”：请求发往哪个路径，凭据放在哪些请求头里。
- §10“状态栏的输入”：状态栏命令收到的字段、刷新时机、主对话转录中的响应边界，以及断流对计量的影响。

网关一侧的配置、推理档位的夹紧与管理接口不在本档案里，见调研档案“CLIProxyAPI v8：claudex 用到的配置与接口”。先读 §1“要点”。

## 1. 要点

核对：2026-12-01

- `modelPicker` 写在 `--settings` 传入的文件里生效；`replaceBuiltInOptions` 为真时，`/model` 只列出 Default 一行与自己写的各行，每行的 `model` 照字面发给网关（§3“`/model` 的清单：`modelPicker` 与四个级别的变量”）。
- Claude Code 不认识的模型 id 按 1000000 的窗口对待，五个推理档位照原样发出，单次输出的上限是 32000，回答在 32000 处截断之后接着写的那一次请求，输出的上限是 128000；行里写入 `behavesAs` 之后改按所写型号的规格对待。`modelSettings` 的键可以直接写成网关的模型 id，`autoCompactWindow` 与 `maxEffortLevel` 照常生效（§4“不认识的模型 id、`behavesAs` 与 `modelSettings`”）。
- `--settings` 文件里的 `model` 优先于用户设置里的 `model`，用户设置里的 `model` 又优先于环境变量 `ANTHROPIC_DEFAULT_MODEL`；`availableModels` 一旦设置，会把不在其中的选择器行滤掉（§5“主模型由谁决定：`model`、`ANTHROPIC_DEFAULT_MODEL` 与 `availableModels`”）。
- 文档写明 `/model` 的回车选择写入用户设置的 `model`，没有查到能关掉这次写入的开关（§6“会话里的选择保存到哪里”）。
- `CLAUDE_CONFIG_DIR` 指向一个由链接组成的目录时，Claude Code 经链接照常读写主配置，会话记录与 `.claude.json` 都落在链接所指的位置，两种启动方式的会话可以互相 `--continue`；主配置里还没有的条目被建在这个目录里（§7“`CLAUDE_CONFIG_DIR` 与由链接组成的配置目录”）。
- 项目一级的设置不随 `CLAUDE_CONFIG_DIR` 改变；从主目录启动时，当前目录的 `.claude` 就是主配置目录，“以后不再询问”的规则写入它的 `settings.local.json`（§8“项目一级的设置与权限规则的保存位置”）。
- 以上实测的读数都取自 Claude Code 2.1.332 的非交互会话，客户端不获取远端的特性开关。交互界面里 `/model` 的回车与 `/effort` 的保存经视图目录写在哪里，2026-12-05 在 2.1.336 的交互会话里读到，见 §6“会话里的选择保存到哪里”；信任对话框写在哪里，交互会话在 `.claude.json` 里记下的内容带不带网关的模型 id，状态栏输入里网关会话的部分字段怎样取值，仍未核实，各条写在 §7.5“没有核实的几件”与 §10.3“网关会话里没有核实的几件”。
- 状态栏的用量快照可能包含流式开头的输入估计，同一个响应的用量又可能在转录中出现多次。计量时需要区分刷新、内容块与完成响应，见 §10.4“主对话的响应与用量”。

## 2. 读数怎样得到

核对：2026-11-29

实测的读数取自几组实验，形态相同：一个临时的假主目录（下文写作 `<假主目录>`），其中 `.claude/` 扮演使用者的主配置目录，主目录下另有 `.claude.json`；以 `env -i` 只带必要的环境变量运行 `claude -p --settings <启动设置> --input-format stream-json --output-format stream-json --verbose --strict-mcp-config --permission-prompts none --no-session-persistence`（权限实验另带 `--permission-prompt-tool stdio`）；`ANTHROPIC_BASE_URL` 指向同一进程里的一个假网关，代理变量指向不通的端口，并设置 `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`（实测，2026-11-29 与 2026-12-01，Claude Code 2.1.332；来源 12、13、14、15、16）。

- 选择器与窗口的读法：先经 stream-json 的控制通道发送 `initialize` 请求，读取应答里的模型清单；再发送 `get_context_usage`，读取窗口的 `maxTokens` 与 `autocompactSource`；最后发送一句用户消息，读取假网关收到的请求体（实测，2026-11-29，2.1.332；来源 12）。
- 启动设置里四个级别指定为虚构的 id：`ANTHROPIC_DEFAULT_FABLE_MODEL=gw/alpha`、`_OPUS_MODEL=gw/beta`、`_SONNET_MODEL=gw/gamma`、`_HAIKU_MODEL=gw/delta`，各带一个 `_NAME`。下文各节的 `gw/…` 都指这组虚构的 id（实测，2026-11-29，2.1.332；来源 12）。
- 全部用例都以退出码 0 结束（实测，2026-11-29 与 2026-12-01，2.1.332；来源 12 至 16）。

读数成立的条件有两条。其一，会话是非交互的，交互界面本身没有看过；文档写明 `-p` 模式下 `/model` 只对当前会话生效，所以保存一类的行为只能在交互会话里核对。其二，客户端不获取远端的特性开关，特性开关打开之后行为是否相同，未核实：缺少一组联网的交互会话读数，需要在真实的会话里核对。

下文的几个名称：“主配置目录”指使用者的 Claude 配置目录（实验里是假主目录下的 `.claude/`），其中的 `settings.json` 称为“主设置”；“隔离目录”指以 `CLAUDE_CONFIG_DIR` 指向的另一个配置目录，其中放什么随实验而定（§7.2）；“视图目录”是隔离目录的一种，借助链接共享主配置的部分条目（§7.3“视图目录中的共享条目与跨目录接续”）。

“文档”指 `code.claude.com/docs/en/` 下各页的原始 Markdown，“变更说明”指 Claude Code 仓库的 `CHANGELOG.md`；两者取得的日期写在各句的括注与文末的来源里。

## 3. `/model` 的清单：`modelPicker` 与四个级别的变量

核对：2026-11-29

### 3.1 `modelPicker`

`modelPicker` 写在 `--settings` 传入的文件里生效（实测，2026-11-29，2.1.332；来源 12）。文档写明 `modelPicker` 只从三处读取，并且整份取最高的一处：“Claude Code reads the key from managed settings, `--settings`, and user settings, and ignores it in project and local settings … The highest of those three that sets the key supplies the whole lineup, and Claude Code never combines lineups from two sources.”（官方文档，2026-11-29，对照 2.1.332；来源 2）。所以 `--settings` 里的 `modelPicker` 整个取代使用者用户设置里的同名键，两边的行不合并。

- 值是一个对象，`options` 是一组行，每行“with a required `model` and optional `label`, `description`, and `behavesAs`”；行的 `model` “is taken verbatim, so it accepts anything `--model` accepts: an alias …, an Anthropic model ID, or a provider-format ID for … an LLM gateway”（官方文档，2026-11-29，对照 2.1.332；来源 2）。
- `replaceBuiltInOptions` 为真时，文档写的是“show only these rows, **Default**, and a row for the model the session is already using”，并且“Claude Code hides every other row: the built-in lineup, the rows it adds for `availableModels` entries, the models gateway discovery found, and `ANTHROPIC_CUSTOM_MODEL_OPTION`.”（官方文档，2026-11-29，对照 2.1.332；来源 2）。
- 实测：`replaceBuiltInOptions` 为真时，清单是 Default 一行加自己写的各行，四个级别不再各占一行；行的 `label` 与 `description` 照写，没有写 `description` 的行显示“Custom model (<id>)”（实测，2026-11-29，2.1.332；来源 12）。
- 实测：不设 `replaceBuiltInOptions` 时，清单是 Default、四个级别各一行，再加自己写的行；与某个级别同 id 的行不重复出现。完全不写 `modelPicker` 时只有 Default 与四个级别共五行（实测，2026-11-29，2.1.332；来源 12）。
- 文档还写明 `availableModels` 仍然作用于这些行，并丢弃“a row Claude Code can't serve”；一行都不剩时“Claude Code keeps the built-in lineup”（官方文档，2026-11-29，对照 2.1.332；来源 2）。

### 3.2 四个级别的变量与显示名

四个级别的别名 `fable`、`opus`、`sonnet`、`haiku` 分别由 `ANTHROPIC_DEFAULT_FABLE_MODEL`、`_OPUS_MODEL`、`_SONNET_MODEL`、`_HAIKU_MODEL` 决定落到哪个 id；文档写明“Each value must be a full model name, or the equivalent identifier for your API provider.”（官方文档，2026-11-29，对照 2.1.332；来源 1）。设了其中一个变量时，“the `/model` picker shows one row for that model in place of the family's built-in rows”（官方文档，2026-11-29；来源 1）。

- `_NAME` 与 `_DESCRIPTION` 在网关之后生效：“The `_NAME` and `_DESCRIPTION` variables also take effect when `ANTHROPIC_BASE_URL` points to an LLM gateway.”（官方文档，2026-11-29，对照 2.1.332；来源 1）。实测中 `_NAME` 成为这个级别那一行的显示名；没有设 `_DESCRIPTION` 时说明是“Custom Opus model”一类的缺省文本（实测，2026-11-29，2.1.332；来源 12）。`_DESCRIPTION` 设了之后的显示没有实测，只有文档的记载。
- `_SUPPORTED_CAPABILITIES` 在网关之后不生效：“They have no effect behind an `ANTHROPIC_BASE_URL` gateway.”（官方文档，llm-gateway-protocol 页，2026-11-29，对照 2.1.332；来源 5）。让网关的 id 取得某个 Claude 型号的能力，文档给的办法是 `modelOverrides` 或选择器行的 `behavesAs`（官方文档，2026-11-29；来源 1、2），见 §4“不认识的模型 id、`behavesAs` 与 `modelSettings`”。
- 网关的模型发现（`CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY=1`）请求网关的 `GET /v1/models?limit=1000`，但只保留 id 里含 `claude` 或 `anthropic` 的条目，原文“Claude Code keeps an entry when its `id` contains `claude` or `anthropic` anywhere in the string, matched case-insensitively, and ignores the rest.”（官方文档，llm-gateway-protocol 页，2026-11-29，对照 2.1.332；来源 5）。所以 id 里没有这两个词的第三方模型，不能靠模型发现进入 `/model`。

## 4. 不认识的模型 id、`behavesAs` 与 `modelSettings`

核对：2026-11-29

### 4.1 不认识的 id

Claude Code 不认识的模型 id（例如网关上的 `gw/beta`）经 `--model` 或别名选中、行里不带 `behavesAs` 时，实测读到下面几项（实测，2026-11-29，2.1.332；来源 12）：

| 项 | 读数 |
| --- | --- |
| 上下文窗口 | 1000000；`get_context_usage` 的 `autocompactSource` 是 `unknown-model` |
| 单次输出的上限 | 请求里的 `max_tokens` 是 32000，2.1.337 上读到的数值与此相同。一次回答以 `stop_reason=max_tokens`、输出 32000 结束之后，接着写的那一次请求的 `max_tokens` 是 128000（实测，2026-12-05，2.1.337；来源 19） |
| 缺省的推理强度 | `high` |
| 推理档位 | `low`、`medium`、`high`、`xhigh`、`max` 五档都照原样写入 `output_config.effort` |
| 思考与上下文管理 | `thinking` 是 `{"type": "adaptive"}`，请求带 `context_management` |
| 诊断 | 标准错误多一行 `[claude-code:unrecognized_model] {"model":…}` |
| `[1m]` 后缀 | 带与不带窗口都是 1000000，发给网关的 id 都不带后缀 |

文档与变更说明的对应条目：

- 窗口：变更说明 2.1.323 写“Changed the context window assumed for a model ID that Claude Code doesn't recognize from 200K to 1M”（变更说明，2026-11-29；来源 11）；llm-gateway-protocol 页写“Claude Code assumes a 1M token context window by default since v2.1.323”（官方文档，2026-11-29；来源 5）。
- 输出上限：变更说明 2.1.327 写“a reply cut at 32,000 output tokens now continues with a limit of 128,000”（变更说明，2026-11-29；来源 11）。
- 请求的字段：文档写 Claude Code “treats model names it doesn't recognize, such as gateway aliases, as current models that receive the field”，指 `thinking: {"type": "adaptive"}`（官方文档，llm-gateway-protocol 页，2026-11-29；来源 5）。
- 诊断：errors 页写“Claude Code still sends the request with the ID as you configured it, and doesn't exit or switch models.”，并写这一行在交互会话或后台会话里写入调试日志：“In an interactive session or a background session, Claude Code writes it to the debug log instead”（官方文档，2026-12-01；来源 9）。交互会话里这一行不出现在界面上，未核实：缺少一次交互会话的读数。
- `[1m]`：“Claude Code strips the suffix before sending the model ID to your provider.”（官方文档，2026-11-29；来源 1）。

两个环境变量改变不认识的 id 的窗口：`CLAUDE_CODE_MAX_CONTEXT_TOKENS=300000` 使窗口变成 300000，对全部不认识的 id 一起生效；`CLAUDE_CODE_AUTO_COMPACT_WINDOW=200000` 使 `get_context_usage` 的 `maxTokens` 变成 200000，`autocompactSource` 是 `env`（实测，2026-11-29，2.1.332；来源 12）。

### 4.2 `behavesAs` 与 `modelOverrides`

`behavesAs` 写在 `modelPicker` 的一行里，文档原文：“Set it to the ID of a model your Claude Code version already knows … Claude Code then applies that known model's capabilities and effort defaults to the entry instead of treating its model as unknown. The entry's label and the model ID Claude Code sends in requests don't change.”（官方文档，2026-11-29，对照 2.1.332，要求 2.1.257 以上；来源 2）。

- 实测，`behavesAs` 写入一个 1M 窗口、单次输出上限 128000 的当前 Claude 型号：结果里的 `canonicalModel` 变成所写的型号，`max_tokens` 变成 128000，缺省的推理强度变成 `medium`，清单里标出支持 Fast，标准错误里没有“不认识”的那一行。经别名选中同一个 id（`--model fable`）时同样生效（实测，2026-11-29，2.1.332；来源 12）。在 2.1.337 上，`behavesAs` 写入一个当前的 Claude 型号时，请求的 `max_tokens` 同样是 128000，标准错误里没有“不认识”的那一行（实测，2026-12-05；来源 19）。
- 实测，`behavesAs` 写入一个较旧的、窗口 200000、档位里没有 `xhigh` 的 Claude 型号：窗口变成 200000，清单里的档位没有 `xhigh`，`--effort xhigh` 发出的是 `high`（实测，2026-11-29，2.1.332；来源 12）。文档对这一点的说法是“If you set a level the active model does not support, Claude Code falls back to the highest supported level at or below the one you set.”（官方文档，2026-11-29；来源 1）。
- 由此，`behavesAs` 不只改变窗口与档位，也改变单次输出的上限；上游的模型不接受所写型号的输出上限时，请求会被上游拒绝。变更说明 2.1.326 与 2.1.330 有按错误里报出的上限自动重试的条目（变更说明，2026-11-29；来源 11），这种重试在网关之后是否起作用，未核实：缺少一次上游以输出上限拒绝请求的读数，维护者可以使用假网关返回这类错误来核对。
- `modelOverrides: {"<Claude 型号的 id>": "gw/beta"}` 同样使 `gw/beta` 的 `canonicalModel` 变成那个 Claude 型号，这时 `modelSettings` 以那个 Claude 型号的 id 为键的条目对它生效（实测，2026-11-29，2.1.332；来源 12）。文档另写明，给网关的 id 加一条以它为值的 `modelOverrides` 条目，可以消去 `[claude-code:unrecognized_model]` 那一行：“To stop the `[claude-code:unrecognized_model]` diagnostic line for an ID such as a gateway alias, add an entry with that ID as its value.”（官方文档，2026-11-29；来源 1）。

### 4.3 `modelSettings`

`modelSettings` 是以模型名为键的对象，每个条目可以有 `effortLevel`、`maxEffortLevel` 与 `autoCompactWindow`。文档写明 `effortLevel` 取“one of `"low"`, `"medium"`, `"high"`, or `"xhigh"`”，`autoCompactWindow` 是“a token count of `100000` or more, or `"auto"`”（官方文档，2026-11-29，对照 2.1.332；来源 2）；`maxEffortLevel` 自 2.1.267 起，“caps the effort level on every provider … users can still pick a lower level”（变更说明，2026-11-29；来源 11）。窗口另受模型窗口的封顶：“Whichever way you set the window, Claude Code caps it at the model's context window.”（官方文档，2026-11-29；来源 1）。

在同一模型上，用户设置保存 `effortLevel: low`，启动设置指定 `maxEffortLevel: medium` 时，模拟上游收到 `low`；命令行另选 `xhigh` 时收到 `medium`。默认强度与上限可以同时生效，上限不会替代较低的保存值（实测，2026-12-19，2.1.353；来源 24）。

`modelSettings` 的键可以直接写成网关的模型 id，实测读数如下（实测，2026-11-29 与 2026-12-01，2.1.332；来源 12）：

| 写法 | 结果 |
| --- | --- |
| `{"gw/beta": {"effortLevel": "low"}}` | 缺省的推理强度变成 `low` |
| `{"gw/beta": {"maxEffortLevel": "medium"}}` | `--effort xhigh` 发出的是 `medium` |
| `{"gw/beta": {"autoCompactWindow": 150000}}` | `maxTokens` 变成 150000，`autocompactSource` 是 `settings` |
| 会话经别名 `sonnet` 启动（`model: "sonnet"` 与 `ANTHROPIC_DEFAULT_MODEL=sonnet`），以 sonnet 级的网关 id 为键写入 `autoCompactWindow: 160000` 与 `maxEffortLevel: "medium"` | `--effort xhigh` 发出 `medium`，`maxTokens` 是 160000，来源是 `settings`；经别名选中时以网关 id 为键的条目生效 |
| 行里带 `behavesAs` 的模型，以它的网关 id 为键写入 `autoCompactWindow: 170000` 与 `maxEffortLevel: "low"` | 两项都生效；带 `behavesAs` 时以网关 id 为键的条目仍然生效 |
| 用户设置里 `modelSettings.<网关 id>.effortLevel` 为 `low`，`--settings` 文件里同一个键只写 `autoCompactWindow: 160000` | 两者合并生效：发出 `low`，窗口 160000 |

文档写明 Claude Code 自己写入时，“writes each entry under the model's canonical name … and matches that model's alias, date-suffixed, `[1m]`, and recognized provider-specific IDs to the same entry.”（官方文档，2026-11-29，对照 2.1.332；来源 2）。对一个不认识的网关 id，`/effort` 的保存以这个网关 id 为键；选择器的行带 `behavesAs` 时同样以网关 id 为键，不落到所写 Claude 型号的条目上（实测，2026-12-05，2.1.336；来源 18）。`/autocompact` 保存时以什么为键，未核实：缺少一次交互会话的读数。

交互会话里 `/context` 的分母取 Claude Code 对这个模型 id 假定的窗口：不认识的 id 是 1M，不取启动设置里 `modelSettings` 的 `autoCompactWindow`；`/context` 另列一项 `Compact buffer`。自动压缩关闭时，`autoCompactWindow` 不影响 `/context` 与状态栏的任何显示，`/config` 的压缩窗口一项仍显示它，并注明来自命令行参数。状态栏按上游报告的输入算出的上下文占用，与 `/context` 的本地估算可以相差几个点（实测，2026-12-05，2.1.337；来源 20）。

## 5. 主模型由谁决定：`model`、`ANTHROPIC_DEFAULT_MODEL` 与 `availableModels`

核对：2026-11-29

文档写明的次序是：会话中的 `/model`，启动选项 `--model`，环境变量 `ANTHROPIC_MODEL`，设置里的 `model`，最后是 `ANTHROPIC_DEFAULT_MODEL`；原文“`ANTHROPIC_MODEL` exported in your shell applies over the `model` key from any file, while `ANTHROPIC_DEFAULT_MODEL` applies only when no file sets `model`.”（官方文档，2026-11-29，对照 2.1.332；来源 1、3）。`--settings` 在设置文件之间的位置是“Claude Code applies it above your user, project, and local files and below managed settings.”（官方文档，settings 页，2026-12-01；来源 3）。

实测的几种组合，假主目录里放入一份合成的用户设置（实测，2026-12-01，2.1.332；来源 12）：

| 用户设置 | 启动设置 | 结果 |
| --- | --- | --- |
| `model` 是一个 Claude 型号的 id | 只设 `ANTHROPIC_DEFAULT_MODEL=fable` | 会话以用户设置的 id 启动，并原样发给网关；用户设置的 `model` 优先于这个环境变量 |
| `model: "gw/saved"` | 同时写 `model` 与 `ANTHROPIC_DEFAULT_MODEL` | 会话以启动设置的 `model` 启动，Default 一行指向同一个模型，用户设置的 `model` 不起作用 |
| `model: "gw/saved"` | 不写 `model` | `gw/saved` 被原样发出 |

Default 一行的指向（实测，2026-11-29，2.1.332；来源 12）：

- 不设 `ANTHROPIC_DEFAULT_MODEL` 时，Default 一行解析到 opus 级别指定的 id 并加上 `[1m]`（读到 `gw/beta[1m]`），与以 `model: "fable"` 启动的模型不是同一个。
- 设置 `ANTHROPIC_DEFAULT_MODEL` 为一个别名或 id、同时不写 `model` 键时，Default 一行指向这个模型，说明里带“Set by ANTHROPIC_DEFAULT_MODEL”，会话启动的模型也是它。

`availableModels` 一旦设置，不在其中的 `modelPicker` 行被滤掉；经 `--model` 选一个不在其中的 id 时，会话换成缺省的模型，没有报错（实测，2026-11-29，2.1.332；来源 12）。不设 `availableModels` 时，清单之外的 id 经 `--model` 照常可用（实测，2026-11-29，2.1.332；来源 12）。文档在 `ANTHROPIC_CUSTOM_MODEL_OPTION` 一节写的是另一种结果：“Otherwise Claude Code filters the custom entry from the picker and rejects a `--model` selection of it like any other excluded model.”（官方文档，2026-11-29，对照 2.1.332；来源 1）；变更说明 2.1.323 又写“Fixed `claude -p` silently using another model in text output when settings block the requested one; it now warns on stderr”（变更说明，2026-11-29；来源 11）。实测使用的是 stream-json 输出，读到的是换成缺省模型而不报错，与文档的“rejects”不一致；交互会话与文本输出下是拒绝、换模型还是警告，未核实，缺少这两种形态的读数。几处设置文件里的 `availableModels` 取并集去重，受管设置里设了就以受管设置为准（官方文档，2026-11-29，原文未摘录；来源 3）。

## 6. 会话里的选择保存到哪里

核对：2026-12-05

本节前面几条读数出自文档；最后一段是交互会话的实测读数。

- `/model` 的回车写入用户设置的 `model`：“`/model` saves your choice as the default for new sessions by writing the `model` field in your user settings.”；按 `s` 只对当前会话生效：“`s`: switch model for this session only and leave your default unchanged.”；直接输入 `/model <name>` 等同回车：“Typing `/model <name>` directly behaves like `Enter`.”（官方文档，model-config 页，2026-12-01，对照 2.1.332；来源 1）。
- 高一层的设置有 `model` 时，选择仍然保存：“A `model` value in project or managed settings, the `ANTHROPIC_MODEL` variable in your shell, or an organization default set to override user choices applies again at every new-session launch. Your `/model` choice is still saved.”（官方文档，2026-12-01；来源 1）。这一段没有点名 `--settings`；同一页另写“In the terminal, a new session still starts on the model that the `--model` flag, `ANTHROPIC_MODEL`, managed settings, or `--settings` sets, even with override on.”（官方文档，2026-12-01；来源 1）。
- 用户设置文件不可写时只对当前会话生效：“If you can't write to that file, for example because another tool generates it or links it to a read-only copy, the change applies to the current session and is gone in the next one.”（官方文档，settings 页，2026-12-01；来源 3）。这是写不进去时的后果，不是一个开关。
- `-p` 模式：“If you set a model with `/model` in non-interactive mode, with the `-p` flag, your choice applies to the current session only.”（官方文档，2026-12-01；来源 1）。
- `/effort` 与 `/model` 选择器里的推理强度，回车保存到用户设置的 `modelSettings`：“Claude Code saves the level per model, under the `modelSettings` key in your user settings”；`/autocompact` 保存到同一处的 `autoCompactWindow`（官方文档，2026-12-01，对照 2.1.332；来源 1、2）。`max` 只对当前会话生效：“Unless you set it through the `CLAUDE_CODE_EFFORT_LEVEL` environment variable, Claude Code applies max to the current session only.”（官方文档，2026-12-01；来源 1）。

能否让 `/model` 的回车不写用户设置：在 cli-reference、env-vars、settings、settings-reference 与 model-config 各页里，以 `persist`、`saved to`、`without saving`、`not save`、`read-only`、`setting-sources`、`CLAUDE_CONFIG_DIR`、`bare` 等词检索，没有查到这样的设置键、环境变量或启动选项（官方文档，2026-12-01，对照 2.1.332；来源 1、2、3、4、10）。`--setting-sources` 的说明只写“Comma-separated list of setting sources to load”，没有写它是否影响保存（官方文档，2026-12-01；来源 10）。

两种 hook 与保存有关：

- `ConfigChange` 在设置文件变动之后触发，阻止的是新设置应用到运行中的会话，不阻止写文件；并且本会话自己的保存不触发 `ConfigChange`：“Rules and settings you save with **Yes, and don't ask again**, `/permissions`, or `/model`, in the session you saved them from. If another open session loads the same file, the hooks run there.”（官方文档，hooks 页，2026-12-01；来源 8）。实测中，启动设置里登记一条 `ConfigChange` 的 hook，三种权限规则的写入（本地项目设置、共享项目设置、用户设置）发生之后等 5 秒，hook 一次都没有触发（实测，2026-12-01，2.1.332，非交互会话；来源 14）。
- `PreModelSwitch` 在切换模型之前运行，可以拦下切换，自 2.1.251 起；文档写明目标没有规范名时，例如只有网关认识的 id，每个 `PreModelSwitch` hook 都运行，不看匹配器（官方文档，hooks 页，2026-12-01；来源 8）。文档没有写 `PreModelSwitch` 能将保存改成只对当前会话生效。

经 `CLAUDE_CONFIG_DIR` 改指到视图目录、以 `--settings` 传入写了 `model`、`modelPicker`（`replaceBuiltInOptions` 为真）与 `modelSettings` 的启动设置时，交互会话里保存的读数如下（实测，2026-12-05，2.1.336；来源 18）：

- `/model` 里选一行按回车，`model` 写入视图目录里的用户设置，值是这一行的网关 id；启动设置里写了 `model` 不妨碍写入，主配置目录的用户设置与启动设置都不变。按 `s` 时不写入。
- 直接输入 `/model <级别别名>`（例如 `/model opus`）时，界面写“Set model to <这一级别的显示名> and saved as your default”，用户设置里写入的是别名本身（`"model": "opus"`），不是解析之后的 id。
- 在选择器里选 Default 一行按回车，用户设置里的 `model` 键被删去。
- 直接输入一个网关不认识的 id 时，Claude Code 先以这个 id 向网关发送一次验证请求；验证失败时界面报错而不写入。
- `/effort` 的保存写入同一份用户设置的 `modelSettings`，键是当时主模型的网关 id，带 `behavesAs` 的行同样如此。
- 从没保存过档位的网关模型，请求里的档位是 `high`；带 `behavesAs: "claude-opus-5-5"` 的行是 `medium`，即所写 Claude 型号的缺省。

信任对话框写在哪里，未核实。文档对 `CLAUDE_CONFIG_DIR` 只写“All settings, session history, and plugins are stored under this path.”（官方文档，env-vars 页，2026-12-01；来源 4）。变更说明 2.1.327 有一条“Fixed `/statusline` writing to `~/.claude/settings.json` when `CLAUDE_CONFIG_DIR` points to another folder”（变更说明，2026-11-29；来源 11），说明较早的版本里至少有一个命令不跟随这个变量。

## 7. `CLAUDE_CONFIG_DIR` 与由链接组成的配置目录

核对：2026-11-29

`CLAUDE_CONFIG_DIR` 的文档原文是“Override the configuration directory (default: `~/.claude`). All settings, session history, and plugins are stored under this path. … Set it in your shell, user settings, or managed settings. … Ignored in project and local settings”（官方文档，env-vars 页，2026-12-01，对照 2.1.332；来源 4）。

### 7.1 不改指时的对照

不设 `CLAUDE_CONFIG_DIR`、以 `claude -p` 运行一次，主配置目录里有三处被改动：`backups/` 下 `.claude.json` 的备份、`plugins/store/` 下一个文件、`projects/` 下这次会话的记录；主目录下的 `.claude.json` 也被改写（实测，2026-12-01，2.1.332；来源 13）。带两个已安装插件、不联网的一次运行另改动了 `telemetry/`（实测，2026-12-01，2.1.332；来源 16）。

### 7.2 改指到另一个目录

`CLAUDE_CONFIG_DIR` 指向另一个目录时，用户设置与 `.claude.json` 都从那个目录读取（实测，2026-12-01，2.1.332；来源 13、15）。

- 隔离目录里放置指向主配置的 `CLAUDE.md`、`rules`、`skills` 三个链接，`settings.json` 与 `.claude.json` 各放一份副本：从主目录的子目录、主目录本身、主目录之外三处启动，`CLAUDE.md` 与规则的标记在请求里各出现一次，`settings.json` 里的 hook 各触发一次，skill 可见；主配置目录与主目录的 `.claude.json` 一个字节都没有变；Claude Code 新建的 `plugins/`、`projects/`、`sessions/` 都落在隔离的目录里（实测，2026-12-01，2.1.332；来源 13）。
- 不放 `CLAUDE.md` 与 `rules` 的链接时，从主目录或它的子目录启动，标记仍然各出现一次，因为主目录的 `.claude/` 被当作上层目录的项目 `.claude/` 读入；从主目录之外启动时标记为零。放了链接之后没有重复读入（实测，2026-12-01，2.1.332；来源 13）。
- 从主目录本身启动、隔离目录里不放 `settings.json` 时，主配置的 hook 仍然触发一次，因为主配置的 `settings.json` 这时被当作项目设置读入；同时放副本时 hook 也只触发一次（实测，2026-12-01，2.1.332；来源 13）。

### 7.3 视图目录中的共享条目与跨目录接续

在 2.1.353 的非交互对照中，先保持配置目录不变只换模型，再保持模型不变只换配置目录，最后在同一目录继续。无论从普通配置还是视图开始，主指令标记在各次请求中都依次出现 1、1、2、2 次，项目指令和规则标记各保持 1 次。去掉视图里主指令与规则的链接后，两种标记都消失了，项目指令仍在。跨目录接续可能再次带入主指令，这个实验没有测量一般情况下的额外 token 数（实测，2026-12-19；来源 24）。

以下是另一组实验。以 `CLAUDE_CONFIG_DIR` 指向临时视图目录，其中 `settings.json` 是独立副本，其他顶层条目链接到主配置目录，`.claude.json` 链接到主目录中的同名文件（实测，2026-12-01，2.1.332；来源 15）。

- 会话记录写在主配置目录的 `projects/` 下（经链接），视图目录里没有多出不是链接的条目，主配置目录的 `settings.json` 没有被改动过（实测，2026-12-01，2.1.332；来源 15）。
- 接续：视图会话之后，以普通方式（不设 `CLAUDE_CONFIG_DIR`）在同一目录 `--continue`，接上了视图会话，会话标识相同，请求里的消息数由 2 变 4；再以视图方式 `--continue`，接上同一个会话，消息数为 6（实测，2026-12-01，2.1.332；来源 15）。
- `.claude.json` 经链接被 Claude Code 第一次改写：链接保留，链接所指的文件被写入，键由 1 个变成 10 个，文件的 inode 变了，即写入是对链接所指的真实路径做改名替换（实测，2026-12-01，2.1.332；来源 15）。
- 主配置目录里还没有的条目（实验里是 `plugins/`、`sessions/`、`telemetry/`），Claude Code 在视图目录里建成真实的目录，不建在主配置目录里（实测，2026-12-01，2.1.332；来源 15）。
- 非交互的会话从一个新目录启动时，没有在 `.claude.json` 里写项目条目（实测，2026-12-01，2.1.332；来源 15）。
- 视图会话对 `.claude.json` 的改动：先以普通方式运行一次，文件里有 `firstStartTime`、`firstStartVersion`、`hasCompletedOnboarding`、`hasResetAutoModeOptInForDefaultOffer`、`machineID`、`migrationVersion`、`opusProMigrationComplete`、`pluginUsage`、`seenNotifications`、`userID` 十个顶层键；随后两次视图会话（模型是网关的 id）没有新增任何键，文件里检索不到网关的模型 id 与档位名（“档位名”指级别的别名还是推理档位，未核实：原始记录没有保存），没有 `projects` 一项；另一次逐键比较取值，第二次普通会话与随后的视图会话都没有改动任何已有键的取值（实测，2026-12-01，2.1.332；来源 15）。

### 7.4 插件目录

一份带两个已安装插件的插件目录放入假主配置目录，主设置写同样的 `enabledPlugins`，从子目录启动，不联网（实测，2026-12-01，2.1.332；来源 16）：

| 隔离目录里的 `plugins` | 插件是否加载 | 主配置目录 |
| --- | --- | --- |
| 整个 `plugins` 链接到主配置 | 两个插件与其中的 skill 都在 | `plugins/store/` 下一个文件被改写 |
| 自己的 `plugins/` 里链接 `cache` 与 `marketplaces`，两份清单各抄一份 | 照常加载 | 没有变化 |
| 只抄两份清单，不放任何链接 | 照常加载；会话在自己的 `plugins/` 下建了 `store/` | 没有变化 |
| 什么都不放 | 只有内置的插件 | 没有变化 |

两份清单的形状：`installed_plugins.json` 是 `{"version": 2, "plugins": {"<名>@<市场>": [{"scope", "installPath", …}]}}`，`installPath` 是绝对路径；`known_marketplaces.json` 的每一项都有绝对路径的 `installLocation`（实测，2026-12-01，2.1.332；来源 16）。联网时插件与市场的自动更新写在哪里，未核实：实验没有联网。

### 7.5 没有核实的几件

下面几件都要在真实的交互会话里读取，维护者在一个假主目录里以视图目录运行交互会话就能核对。

- 交互会话在 `.claude.json` 里按项目记下的状态与用量带不带模型 id：上面的读数只取自非交互会话，缺少交互会话的读数。
- 登录凭据被刷新、使用者的 `CLAUDE.md` 在会话里被改写时，视图目录里的链接是否保留：缺少这两种写入发生之后的读数。Claude Code 改写 `.claude.json` 的办法是对链接所指的路径做改名替换（§7.3“视图目录中的共享条目与跨目录接续”），其余文件是否同样如此没有读数。
- 正在运行的会话保存一项设置之前是否重读设置文件：缺少读数。文档与变更说明里相关的只有 2.1.323 一条“Fixed a setting saved in a running session undoing a hand edit made to `settings.json` moments earlier”（变更说明，2026-11-29；来源 11）。
- Claude Code 以“写临时文件再改名”保存设置时使用什么临时文件名：没有取得读数。

## 8. 项目一级的设置与权限规则的保存位置

核对：2026-12-01

项目一级的设置不随 `CLAUDE_CONFIG_DIR` 改变，始终是当前目录下的 `.claude/settings.json`（共享项目设置）与 `.claude/settings.local.json`（本地项目设置）（实测，2026-12-01，2.1.332；来源 14）。

权限规则的保存位置用下面的实验读到：隔离的配置目录同 §7.2，加上 `--permission-prompt-tool stdio`；假网关让模型调用一次 Bash，权限请求经控制通道到达实验脚本，脚本答允许，并带一条写往指定位置的规则（实测，2026-12-01，2.1.332；来源 14）。

- Claude Code 在权限请求里自己给出的“以后不再询问”的建议，位置是本地项目设置，即 `destination: "localSettings"`。
- 隔离的会话从主目录启动：规则写往本地项目设置时，文件落在主配置目录的 `settings.local.json`，隔离目录里没有；写往共享项目设置时，主配置目录的 `settings.json` 被直接改写；写往用户设置时，落在隔离目录的 `settings.json`，主配置不变；只对本次会话生效时什么文件都不写。
- 隔离的会话从主目录的子目录启动、规则写往本地项目设置时，文件落在那个子目录的 `.claude/settings.local.json`，主配置不变。
- 启动时加上 `--setting-sources user` 不能阻止写入，规则仍然写入主配置目录的 `settings.local.json`。
- 主配置目录里预先放一条本地规则时：普通会话从主目录启动会读到它（不再询问），从子目录启动读不到（照常询问）；隔离的会话从主目录启动同样读到它。

由此，当前目录下的 `.claude` 正好是主配置目录时（从主目录启动），主配置目录里的 `settings.json` 同时是用户设置与共享项目设置，存入共享项目设置的规则直接改写它；本地项目设置的规则对此后从主目录启动的普通会话同样生效。在其他目录里启动时，这类规则写入那个目录自己的 `.claude/`。

交互会话的读数与此一致：从主目录启动时，`/status` 的 Setting sources 把主目录的 `.claude/settings.json` 列为共享项目设置，用户设置里的键因此也以项目设置的身份生效，例如 `/config` 的自动压缩一项注明被共享项目设置压住；交互会话照常弹出信任框，不经 `CLAUDE_CONFIG_DIR` 启动的普通会话从主目录启动时同样如此（实测，2026-12-05 与 2026-12-06，2.1.337；来源 20）。

## 9. 请求、鉴权与网关的模型发现

核对：2026-11-29

- 推理请求发往网关的 `/v1/messages?beta=true`（实测，2026-11-29，2.1.332；来源 12）。文档的 API 格式表将 `/v1/messages` 列为必需的端点、`/v1/messages/count_tokens` 列为可选的端点，并写明推理请求发往 `/v1/messages?beta=true`（官方文档，llm-gateway-protocol 页，2026-11-29，原文未摘录；来源 5）。token 计数的端点缺席时，“Claude Code falls back to a character-based estimate of context usage.”（官方文档，2026-11-29；来源 5）。
- `apiKeyHelper` 的输出同时出现在 `authorization` 与 `x-api-key` 两个请求头里（实测，2026-11-29，2.1.332；来源 12）。文档原文“Each variable sends the credential in a different HTTP header: `ANTHROPIC_AUTH_TOKEN` in `Authorization: Bearer`, `ANTHROPIC_API_KEY` in `x-api-key`, and `apiKeyHelper` in both.”，并写“Claude Code caches the helper's output for five minutes by default”，缓存时长由 `CLAUDE_CODE_API_KEY_HELPER_TTL_MS` 改变；遇到 401 或 403 时重新运行 helper（官方文档，llm-gateway-connect 页，2026-11-29，对照 2.1.332；来源 6）。
- 设置文件 `env` 里的变量与 shell 导出的同名变量冲突时，以设置文件为准：“A value here overwrites the same variable exported in your shell”（官方文档，settings 页，2026-11-29；来源 3）。
- `ANTHROPIC_CUSTOM_HEADERS` 里的头随请求带上，格式是 `Name: Value`，多条以换行分隔（官方文档，llm-gateway-connect 页，2026-11-29，原文未摘录；来源 6）。
- Anthropic Messages 格式的网关会收到 `HEAD /api/hello` 的预热探测，配了 HTTP 代理或客户端证书时跳过（官方文档，llm-gateway-protocol 页，2026-11-29，原文未摘录；来源 5）。
- `ANTHROPIC_BASE_URL` 指向 `api.anthropic.com` 以外的主机时，Remote Control 一类的功能被关闭：“Whenever `ANTHROPIC_BASE_URL` points at a host other than `api.anthropic.com`, Claude Code turns off features such as Remote Control, whatever the gateway forwards.”（官方文档，feature-availability 页，2026-11-29；来源 7）。
- 网关的模型发现只保留 id 里含 `claude` 或 `anthropic` 的条目，见 §3.2“四个级别的变量与显示名”。

## 10. 状态栏的输入

核对：2026-11-05

状态栏由设置键 `statusLine` 设定（`type: "command"` 与 `command`），Claude Code 将一段 JSON 经标准输入交给命令，显示命令打印到标准输出的内容（官方文档，2026-11-29，对照 2.1.332；来源 7）。除显示字段外，`session_id` 和 `transcript_path` 可用于定位主对话，见 §10.4“主对话的响应与用量”。

### 10.1 刷新与取消

命令在会话启动时运行一次，此后在新的助手消息到达、`/compact` 结束、权限模式变化、vim 模式切换、`statusLine.command` 改变、`refreshInterval` 到点、`rate_limits` 的某个窗口到达 `resets_at`、仍然有效的 `prompt_cache` 到达 `expires_at` 时再次运行；后两种的原文是“A rate-limit window in the data your script last received reaches its `resets_at` time”与“A warm prompt cache in the data your script last received reaches its `expires_at` time”（官方文档，2026-11-05；来源 7）。事件驱动的更新按 300 毫秒防抖；“If a new update triggers while your script is still running, Claude Code cancels the in-flight script.”（官方文档，2026-11-05；来源 7）。命令读不到终端的宽度，要读取环境变量：“Read the `COLUMNS` and `LINES` environment variables instead.”（官方文档，2026-11-05；来源 7）。

### 10.2 六组字段

| 字段 | 口径（文档的转述，原文未摘录） | 出现的条件 |
| --- | --- | --- |
| `model.id`、`model.display_name` | 当前模型的 id 与显示名 | 文档没有写缺席的条件 |
| `cost.total_cost_usd` | 客户端按标价估算的会话花费，受管设置的 `modelPricing` 生效时按那张表；`/clear` 开始新会话时归零 | 文档没有写缺席的条件 |
| `cost.total_duration_ms`、`cost.total_api_duration_ms`、`cost.total_lines_added`、`cost.total_lines_removed` | 会话总时长、等待 API 的总时长、增删的行数 | 同上 |
| `effort.level` | 会话设定的推理强度，取 `low`、`medium`、`high`、`xhigh`、`max`；不含 skill、subagent 与 `ultrathink` 临时设置的强度；设了模型不支持的档位时显示实际运行的档位；有 `CLAUDE_CODE_EFFORT_LEVEL` 时显示它 | 当前模型不支持推理强度参数时整个 `effort` 缺席 |
| `rate_limits.five_hour`、`rate_limits.seven_day` | Claude 订阅的用量窗口，各有 `used_percentage`（0 到 100）与 `resets_at`（Unix 秒） | 见表下 |
| `rate_limits.spend_limit` | Claude apps gateway 设了花费上限时的窗口，另有可能缺席的 `used_usd`、`limit_usd`、`period` | 见表下 |
| `prompt_cache` | 主对话的提示缓存统计，键见表下 | 主对话第一次 API 响应之后；要 2.1.251 或更新 |
| `context_window.total_input_tokens`、`.total_output_tokens` | 取自最近一次 API 响应，输入含缓存的读写 | 文档没有写缺席的条件 |
| `context_window.context_window_size` | 窗口的最大 token 数 | 同上 |
| `context_window.used_percentage`、`.remaining_percentage` | 本地会话从 2.1.336 起，已用比例的分母在开启自动压缩时为自动压缩窗口，关闭时为 `context_window_size`；剩余比例为 100 减去已用比例 | 会话早期可能为 `null` |
| `context_window.current_usage` | 最近一次 API 调用的 `input_tokens`、`output_tokens`、`cache_creation_input_tokens`、`cache_read_input_tokens` | 首次响应之前为 `null`；`/compact` 后至下次调用之前可为 `null` 或全零 |

表里的口径出自 statusline 页字段表的转述（官方文档，2026-11-29，对照 2.1.332；其中 `context_window` 的口径于 2026-12-19 复核；来源 7）。

`rate_limits` 的出现条件，原文是“appears only for claude.ai Pro, Max, and Ultra subscribers, or behind a Claude apps gateway that sets a spend limit for you. Even then, it appears only after the first API response in the session. Each window (`five_hour`, `seven_day`, `spend_limit`) may be independently absent, and Claude Code drops a window once its `resets_at` time passes.”（官方文档，2026-11-05；来源 7）。按型号的额度不在状态栏的输入里：2.1.280 与 2.1.281 的程序里，状态栏载荷的构造段只放入 `five_hour`、`seven_day` 与 `spend_limit`，程序里按型号的 `model_scoped` 属于 `/usage` 面板（源码，2026-09-24，2.1.280 与 2.1.281；来源 17）；以后的版本有没有变，可以使用 `LC_ALL=C grep -aoE '.{80}model_scoped.{120}' <程序>` 检查，2.1.332 上没有检查。

`prompt_cache` 的键是 `warm`、`caching_observed`、`ttl`（取 `"5m"` 或 `"1h"`）、`expires_at`、`requests`、`misses`、`expected_rebuilds`、`hit_ratio`、`cache_write_tokens`、`miss_recache_tokens`、`last_miss_at`、`last_miss_cause`、`miss_causes` 与 `recache_tokens_if_cold`；`last_miss_cause` 与 `miss_causes` 自 2.1.260 起（官方文档，2026-11-05 与 2026-11-29；来源 7）。`ttl` 与 `expires_at` 按 Claude 后端的缓存时限给出，`warm` 与 `expires_at` 一起决定上面那条按缓存到期的刷新；各键在别的后端上的含义，文档没有写。

### 10.3 网关会话里没有核实的几件

以下细节未核实。可在隔离的交互会话中让状态栏命令只输出相应字段，用预设值作对照：

- `model.id` 是否带 `[1m]` 一类的后缀，`model.display_name` 对不认识的 id 与 `modelPicker` 行的 `label` 取什么。
- 不认识的 id 之下 `effort` 是否出现：§4.1 读到这样的 id 照常发出档位，但状态栏是否把它当作支持推理强度的模型没有读数；所选的档位高于 `maxEffortLevel` 时界面与 `effort.level` 怎样显示。
- `cost.total_cost_usd` 对不认识的 id 采用什么价格，是否包含 subagent 的花费。一次交互实验的估价比同组非交互主对话高 0.00104 美元，恰好与两次辅助请求的预设用量对应，但不足以推断一般规则（实测，2026-12-19，2.1.353；来源 21）。
- 经网关、以 `apiKeyHelper` 鉴权的会话里 `rate_limits` 是否出现。文档写明网关应当原样转发 `anthropic-ratelimit-unified-*` 响应头（官方文档，llm-gateway-protocol 页，2026-11-29，原文未摘录；来源 5），但会话的输入里有没有这个字段，取决于网关与上游是否给出这些头。
- `context_window.context_window_size` 对不认识的 id 是否是 1000000，带 `modelSettings` 的 `autoCompactWindow` 时是否改变。旁证是 §4.3“`modelSettings`”末段 `/context` 与 `/config` 的读数；状态栏输入里的这个字段本身没有读取。

### 10.4 主对话的响应与用量

官方状态栏字段表中，`session_id` 标识会话，`transcript_path` 指向会话转录。`prompt_id` 对应用户提示，一次提示可以引起多次请求。`cost.total_duration_ms` 跨接续累计，但不包括会话没有运行的时间，不能用来反推本次启动时刻。`cost.total_cost_usd` 是客户端估价。字段表没有列出按响应区分的请求标识或逐模型累计用量（官方文档，2026-12-19；来源 7）。

同一组模拟请求中，交互状态栏的 `current_usage` 既出现过流式开头的输入估计，也出现过最终读数。两个连续响应的最终用量可以完全相同。独立的非交互对照中，三次主请求在转录里分别留下 4、4、2 个助手内容块，按响应各取一次用量，普通输入、缓存读、缓存写和输出合计为 `3000, 28000, 0, 320`，与预设和非交互的 `result.usage` 相同。这个结果事件不属于交互状态栏输入（实测，2026-12-19，2.1.353；来源 21）。

在模拟 Messages 服务返回两个文本块的实验中，同一响应的两个 `assistant` 块有相同的 `requestRef`，`apiBlockIndex` 依次递增。按块累加会把同一份用量计算两次。隔离测试另行构造了两个块之间插入工具返回、不同请求复用同一消息标识的情况，用于验证响应分组（实测与测试，2026-12-19；来源 22、23）。

完整的转录行和 `end_turn` 也可能出现在断流之后。模拟服务在最终用量到达前断开，客户端写出了 `end_turn`，但保留的仍是开头的 60000 输入和零输出。相反，最终增量已经到达、仅缺 `message_stop` 时，客户端记录了最终用量。首次响应因 `max_tokens` 结束、后续请求失败时，首次响应的最终用量仍在。整个进程的退出码不能用于判断每个响应是否完成（实测，2026-12-19，2.1.353；来源 23）。

## 来源

1. 官方文档：model-config 页，`curl -fsSL https://code.claude.com/docs/en/model-config.md`，2026-11-29 与 2026-12-01。
2. 官方文档：settings-reference 页，`curl -fsSL https://code.claude.com/docs/en/settings-reference.md`，2026-11-29 与 2026-12-01。
3. 官方文档：settings 页，`curl -fsSL https://code.claude.com/docs/en/settings.md`，2026-11-29 与 2026-12-01。
4. 官方文档：env-vars 页，`curl -fsSL https://code.claude.com/docs/en/env-vars.md`，2026-11-29 与 2026-12-01。
5. 官方文档：llm-gateway-protocol 页，`curl -fsSL https://code.claude.com/docs/en/llm-gateway-protocol.md`，2026-11-29。
6. 官方文档：llm-gateway-connect 页，`curl -fsSL https://code.claude.com/docs/en/llm-gateway-connect.md`，2026-11-29。
7. 官方文档：statusline 页与 feature-availability 页，`curl -fsSL https://code.claude.com/docs/en/statusline.md`、`curl -fsSL https://code.claude.com/docs/en/feature-availability.md`，2026-11-05 与 2026-11-29；2026-12-19 重读 statusline 页的刷新、字段表与上下文用量说明。
8. 官方文档：hooks 页，`curl -fsSL https://code.claude.com/docs/en/hooks.md`，2026-12-01。
9. 官方文档：errors 页，`curl -fsSL https://code.claude.com/docs/en/errors.md`，2026-12-01。
10. 官方文档：cli-reference 页，`curl -fsSL https://code.claude.com/docs/en/cli-reference.md`，2026-11-29 与 2026-12-01。
11. 官方文档：变更说明，`gh api repos/anthropics/claude-code/contents/CHANGELOG.md -H 'Accept: application/vnd.github.raw'`，2026-11-29（首节 2.1.332）；版本的发布日期取自 `gh api 'repos/anthropics/claude-code/releases?per_page=100' --paginate` 的 `published_at`。
12. 实测：假网关实验，选择器、窗口、档位与主模型的先后，`claude -p` 加 stream-json 的控制请求，形态见 §2“读数怎样得到”，2026-11-29 与 2026-12-01，Claude Code 2.1.332；实验脚本与原始记录不随仓库保存，读数以本档案为准。
13. 实测：隔离配置目录的实验，假主目录里带标记的 `CLAUDE.md`、规则、skill 与 hook，2026-12-01，Claude Code 2.1.332；原始记录不随仓库保存。
14. 实测：权限规则保存位置的实验，`--permission-prompt-tool stdio` 应答权限请求，另含 `ConfigChange` 与 `--setting-sources user` 两组，2026-12-01，Claude Code 2.1.332；原始记录不随仓库保存。
15. 实测：视图目录的实验，含 `--continue` 互相接续、全新 `.claude.json` 经链接的改写与 `.claude.json` 键名的两次比较，2026-12-01，Claude Code 2.1.332；原始记录不随仓库保存。
16. 实测：插件目录的实验，四种放法，不联网，2026-12-01，Claude Code 2.1.332；原始记录不随仓库保存。
17. 源码：Claude Code 2.1.280 与 2.1.281 的程序里状态栏载荷的构造段，`LC_ALL=C grep -aoE '.{80}model_scoped.{120}' <程序>`，2026-09-24。
18. 实测：交互会话里的保存实验，共两轮，使用假主目录、视图目录与本地的假网关，由维护者在终端里操作，另有一个进程每 0.2 秒记录一次视图目录用户设置的变化，2026-12-05，Claude Code 2.1.336；原始记录不随仓库保存。
19. 实测：输出上限的实验，隔离的假主目录，`claude -p` 只连接本机的假网关，假网关记下每次请求的 `max_tokens`，实验分三种情形：不认识的 id、`modelPicker` 行写了 `behavesAs` 的 id、第一次回答报告在 32000 处截断；2026-12-05，Claude Code 2.1.337；原始记录不随仓库保存。
20. 实测：经网关的交互会话，从主目录启动，读 `/context`、`/config`、`/status` 与状态栏，另在不经 `CLAUDE_CONFIG_DIR` 的普通会话里从主目录启动、看是否弹出信任框，2026-12-05 与 2026-12-06，Claude Code 2.1.337；原始记录不随仓库保存。
21. 实测：临时配置目录、CLIProxyAPI 8.1.31 与模拟 Responses 上游。按工具返回推进三次主响应，普通输入均为 1000，缓存读依次为 9000、9000、10000，缓存写均为 0，输出依次为 100、100、120。比较交互状态栏的用量变化、独立非交互转录与 `-p --output-format stream-json --verbose` 的结果，2026-12-19，Claude Code 2.1.353。
22. 合成测试：`tests/test_statusline.py` 的 `test_settle_counts_equal_requests_and_retracts_conflicting_group` 与 `test_legacy_message_ids_are_scoped_to_the_call_boundary`，分别构造含请求引用和无请求引用的多块响应，2026-12-19。
23. 实测：临时配置目录、回环模拟 Messages 服务，分别以 `claude -p` 对照正常结束、输出上限、流内错误、最终增量前断开、最终增量后断开和客户端中断。首次响应发送两个内容块，开头用量为 60000 输入、零输出，最终为 10 普通输入、80 缓存读、零缓存写、20 输出，后续请求返回 400。比较各块的终止原因与用量，2026-12-19，Claude Code 2.1.353。
24. 实测：临时主配置和视图目录、回环模拟 Messages 服务，使用 `claude -p --strict-mcp-config --no-chrome --tools ''` 配合 `--session-id` 和 `--resume`。分别为主指令、用户规则与项目指令设置独立标记，统计各次请求中的出现次数；另以同一网关模型核对默认档位与上限，2026-12-19，Claude Code 2.1.353。
