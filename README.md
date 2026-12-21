# claudex

claudex launches Claude Code through a local CLIProxyAPI gateway, so the models Claude Code requests by the names fable, opus, sonnet and haiku can be served by backends you choose: subscription channels proxied by the gateway (Codex, Antigravity), OpenRouter, or any OpenAI- or Anthropic-compatible endpoint. One `claudex.toml` names the sources and defines profiles; a profile names the model for each of the four levels and for the main session, plus the models to list in Claude Code's `/model` picker. claudex only uses models that accept at least 900,000 input tokens per request, generates the gateway configuration, starts the gateway when needed, remembers the main model you save in `/model` for each profile, and shows the effective reasoning effort, an estimated cost and subscription quota in the status line, with the Artificial Analysis intelligence index (as republished by OpenRouter) in the model list. claudex shares your Claude Code transcripts, rules, skills, subagents, hooks and plugins without writing to your usual user settings file. Claude Code still saves project settings in the project directory. If you start in your home directory, saving a shared project rule can change your user settings (see Section 8). It is an unofficial personal project and is not affiliated with or endorsed by Anthropic, OpenAI, Google or OpenRouter. Routing a subscription through a gateway may conflict with the providers' terms of service, so use it at your own risk. The rest of this document is in Chinese.

## 1. 这是什么

claudex 以一份专用的设置启动 Claude Code，将模型请求经本机回环地址上的 [CLIProxyAPI](https://github.com/router-for-me/CLIProxyAPI) 网关（一个开源的模型 API 代理程序）转到您选定的后端。claudex 能做的事：

- Claude Code 按 fable、opus、sonnet、haiku 四个名字请求模型，本文将这四个名字称为“级别”。profile 写明主会话与四个级别各使用哪个模型，以及 `/model` 里另外列出哪些模型；启动时选一个 profile。级别只是 profile 里的位置，同一个模型在不同的 profile 里可以放在不同的级别，也可以同时占几个级别。
- 会话里在 `/model` 按回车保存的主模型，按 profile 记住，下次使用同一个 profile 启动时从这个主模型开始；`/effort` 保存的推理强度按模型记住。
- 模型的显示名、上下文长度与支持的推理档位尽量由 claudex 在运行时取得，配置里只写选择；无法取得的才在配置里补写（第 5.3 节）。
- claudex 只使用一次请求最多能送入不少于 900000 token 输入的模型，不足或无法取得的模型不可用（第 5.3 节）。压缩由您在 Claude Code 里自己控制，claudex 不为模型设置压缩窗口。
- 后端不支持所选的推理档位时，按固定的规则换成不超过所选档位的最高一档，并在状态栏里显示实际使用的档位。
- 状态栏显示按 OpenRouter 标价折算的参考费用与订阅来源的额度；`/model` 与 `claudex models` 显示 Artificial Analysis 的智能指数，取自 OpenRouter 的目录，只作参考。
- 会话与您平时直接运行的 `claude` 共用同一份 Claude 配置：会话记录、`CLAUDE.md` 与规则、skill、subagent、hook、插件都是同一份。claudex 启动器不改写您的用户设置。Claude Code 仍按项目目录保存项目设置。从主目录启动时，保存到共享项目设置的规则可能写入您的用户设置文件（第 8 节）。

本项目处在 0.x 阶段：配置的格式、命令与文件的布局可能在任何一次发布里改变，不承诺向后兼容。

来源分为两类：

| 类别 | `type` | 网关里的接法 | claudex 另外做的事 |
| --- | --- | --- | --- |
| 订阅来源 | `codex`、`antigravity` | 网关的 OAuth 通道，以 `claudex login` 登录 | 模型清单与元数据取自网关；读取额度 |
| 通用来源 | `openrouter` | OpenAI 兼容接口，地址固定为 OpenRouter | 元数据与单价取自 OpenRouter 目录；读取账户余额 |
| 通用来源 | `openai` | OpenAI 兼容接口，地址自填 | 无 |
| 通用来源 | `anthropic` | Anthropic 兼容接口，地址自填 | 无 |

## 2. 前置条件

- Linux x86_64，有 `/proc`。启动、停止或重启网关需要 Linux 5.3 起提供的进程描述符接口（`pidfd_open` 与 `pidfd_send_signal`），运行环境也须允许使用。只读查询不需要进程控制权限。
- [uv](https://docs.astral.sh/uv/)，以及 uv 管理的 Python 3.12 或更新的版本。
- Claude Code：`claude` 命令在 `PATH` 上，并且至少运行过一次，以建立 Claude 配置目录（claudex 只使用这个目录，不负责建立）。
- CLIProxyAPI 网关 v8 的二进制，由 `claudex gateway install` 下载安装（第 3 节）。

## 3. 安装

```bash
uv tool install --managed-python --python 3.14 "claudex @ git+https://github.com/0-Br/claudex@v0.6.0"
```

安装之后，`claudex` 与 `claudex-client-key` 两个命令在 uv tool 的命令目录里（通常是 `~/.local/bin`）。运行依赖只有 PyYAML。升级时换掉 tag，加上 `--reinstall` 重新运行同一条命令。

然后建立配置、安装网关：

```bash
claudex init                 # 建立配置目录与数据目录，生成两枚本机 key 与初始的 claudex.toml
claudex gateway install      # 下载最新的正式发布，核对校验和，装进版本目录并建立链接
```

`claudex gateway install <版本>` 安装指定的版本；已经装过的版本都保留，回到旧版本的办法是以旧的版本号再运行一次。claudex 任何时候都不自动安装或升级网关。

## 4. 一个最小的例子

假设您已按第 3 节初始化 claudex 并安装网关，希望使用 OpenRouter 上的两个模型。以下是 `~/.config/claudex/claudex.toml` 的完整示例。`vendor/model-c` 和 `vendor/model-d` 都是占位值，请在启动前换成实际的模型 id。

```toml
[sources.or]
type = "openrouter"
models = ["vendor/model-c", "vendor/model-d"]

[profiles.daily]
main = "or/vendor/model-d"
fable = "or/vendor/model-d"
opus = "or/vendor/model-d"
sonnet = "or/vendor/model-c"
haiku = "or/vendor/model-c"
```

保存示例后，先为来源 `or` 写入 OpenRouter 的 key，再查询上游的模型 id。下面的 `key.txt` 指您保管的、只含一行 key 的文件，请替换为实际路径。若已为 `or` 写入 key，请跳过第一条命令。

```bash
claudex key set or < key.txt
claudex models or --upstream
```

`--upstream` 只列出上游的模型 id。请从中选择两个输入上限均不少于 900000 token 的模型（总窗口与输入上限的区别见第 5.3 节）。在 `models` 列表里填入两个完整的上游 id，再替换 `main`、`fable`、`opus`、`sonnet`、`haiku` 中对应的占位值，保留这五处的 `or/` 前缀。

```bash
claudex models or --refresh --json
```

请在 `models` 中找到两个 `ref`，检查 `input_limit` 是否都不小于 900000，`usable` 是否都为 `true`。`gateway` 为 `not_running` 时，清单只列候选模型，启动时还会核对网关的实际登记。如果缺少记录或模型不可用，请检查模型 id 与目录条目（第 5.3 节）。若网关已在运行，`--refresh` 不会将新配置写入网关，配置同步的时机与影响见第 12 节。

确认后运行 `claudex`。首次启动时，提示应显示 profile `daily`，主模型是您填入 `main` 的模型。在 Claude Code 中输入 `/model`，应能看到所选的两个模型。

## 5. 配置

### 5.1 文件

| 文件 | 内容 |
| --- | --- |
| `claudex.toml` | 来源、逐模型的例外、profile、状态栏，必需 |
| `gateway.extra.yaml` | 可选，并入生成的网关配置，CLIProxyAPI v8 的原生格式 |
| `claude.extra.json` | 可选，作为 Claude Code 启动设置的基底，Claude Code 设置文件的原生格式 |
| `client.key`、`management.key` | 网关的下游 key 与管理 key，由 `claudex init` 生成 |
| `keys/<来源名>.key` | 通用来源的上游 key，由 `claudex key set` 写入 |

这些文件都在配置目录 `~/.config/claudex/` 里。初始的 `claudex.toml` 带有全部键的注释，与仓库里的 `examples/claudex.toml` 相同；两份片段的示例也在 `examples/` 下。

### 5.2 `claudex.toml`

```toml
default_profile = "daily"        # 有两个以上 profile 时必填；只有一个时可以省略

[gateway]                        # 可选
port = 8317

[sources.sub]                    # 订阅来源：type 取 codex 或 antigravity，每种至多一个
type = "codex"
exclude = ["model-x-*"]          # 可选，与 models 二选一

[sources.or]                     # 通用来源：type 取 openrouter、openai 或 anthropic
type = "openrouter"
models = ["vendor/model-c", "vendor/model-d:floor"]

[sources.plan]
type = "anthropic"
base_url = "https://example.invalid/anthropic"
models = ["model-e", "model-f"]

[models."plan/model-f"]          # 逐模型的例外，全部可选
context = 1000000                # 输入上限：一次请求最多能送入的输入
efforts = ["low", "high"]
name = "Model F"
catalog = "vendor/model-f"       # 对应的 OpenRouter 目录条目：参考单价与分数取自这个条目

[profiles.daily]                 # 五个位置都必填，各写一个模型引用
main = "sub/model-b"             # 主会话的起点
fable = "or/vendor/model-d:floor"
opus = "sub/model-b"             # 同一个模型可以占几个位置
sonnet = "plan/model-f"
haiku = "or/vendor/model-c"
menu = ["plan", "sub/model-a"]   # 可选：/model 里另外列出的来源或模型

[profiles.sub]
main = "sub/model-b"
fable = "sub/model-b"
opus = "sub/model-b"
sonnet = "plan/model-f"
haiku = "or/vendor/model-c"
menu = ["sub"]

[statusline]                     # 可选
renderer = "my-statusline"
extras = "line"                  # 可选，取 line 或 slots，默认 line
```

规则：

- 顶层只接受 `default_profile`、`gateway`、`sources`、`models`、`profiles`、`statusline`。任何一层出现无法识别的键都报错，并指出键的位置。
- 来源名取 `[a-z0-9-]+`。订阅来源不写 `models` 时取网关给出的这个通道的全部文本模型；写 `models` 时只取所列的；写 `exclude` 时从全部里去掉匹配的，支持 `*` 通配。通用来源必须写 `models`，`openai` 与 `anthropic` 类还要写 `base_url`。
- 模型引用写作 `<来源名>/<上游的模型 id>`，在第一个 `/` 处切开。配置中填写上游原名。对通用来源，claudex 将上游 id 中的斜杠换成短横线，再加上来源名前缀，作为网关里的 id。例如 `or/vendor/model-c` 在网关里是 `or/vendor-model-c`。同一来源不能同时列出 `vendor/model-c` 与 `vendor-model-c`，因为两者的网关 id 相同。请保留其中一个，或将它们放在不同来源中。
- `[models."<引用>"]` 的键都是例外，只在自动取到的值不正确或者无法取得时写：`context` 是输入上限，即一次请求最多能送入的输入（第 5.3 节）；`efforts` 是受支持的推理档位，取 `low`、`medium`、`high`、`xhigh`、`max` 的子集，空列表表示不支持推理档位；`name` 是显示名；`catalog` 是这个模型对应的 OpenRouter 目录条目，参考单价与分数都取自这个条目；`input` 是接受的输入类型，只用于 `openrouter` 与 `openai` 类来源；`behaves_as` 让 Claude Code 按某个 Claude 型号的规格对待这个模型。
- `[profiles.<名>]` 写明启动时怎样使用模型，名字取 `[a-z0-9-]+`。`main`、`fable`、`opus`、`sonnet`、`haiku` 五个键都必填，各是一个模型引用：`main` 是主会话的起点，其余四个是四个级别各自使用的模型。同一个模型可以出现在几个键里。级别只存在于 profile 里，模型本身没有级别。
- `menu` 可选，是一个非空的列表，列出 `/model` 里另外可见的模型：每一项是来源名或模型引用，含 `/` 的是模型引用，不含的是来源名；来源名表示这个来源在清单里的全部模型。
- 至少要有一个 profile。只有一个时，这个 profile 就是默认的 profile；有两个以上时必须写 `default_profile`。

下面的错误在任何网络请求之前报错，不启动会话，报错写明位置与改法：语法错误；无法识别的键；不合规则的取值；profile 缺了五个键之一；模型引用或 `menu` 指向配置里没有的来源；profile 引用了来源已经排除的模型（通用来源的 `models` 里没有这个模型，或者订阅来源写了 `models` 而其中没有这个模型、或者这个模型被 `exclude` 匹配）；`default_profile` 不是已有的 profile。旧版本的写法（顶层的 `compact_factor`，模型条目里的 `tier` 与 `price`，profile 里的 `sources`、`models`，把 `main` 写成级别名，顶层的 `[tiers]`）各有专门的报错，写明新的写法。

### 5.3 模型的元数据

每个模型都有五项元数据，每一项都按下表的次序采用第一个有值的。无法取得上下文的模型不可用（见下文的约定）；其余几项无法取得不是错误，例如没有目录条目的模型不显示费用与分数。`claudex doctor` 逐个列出缺了哪一项。

| 元数据 | 取值的次序 |
| --- | --- |
| 显示名 | 配置里的 `name`；模型对应的 OpenRouter 目录条目的名字，去掉开头的“<厂商>: ”；网关模型定义里的名字；模型的 id |
| 输入上限 | 配置里的 `context`；订阅来源取网关模型定义的上下文长度，`openrouter` 类来源取目录的上下文长度，两者都减去下文的预留；其余没有 |
| 推理档位 | 配置里的 `efforts`；订阅来源取网关的模型定义；`openrouter` 类来源取目录写明的档位；其余没有 |
| 目录条目（参考单价与分数） | 配置里的 `catalog`；`openrouter` 类来源取模型 id 去掉 `:` 之后的变体后缀；其余没有 |
| 输入类型 | 配置里的 `input`；其余没有 |

**上下文的约定**。claudex 只使用输入上限不少于 900000 token 的模型。几个量的含义：

- 总窗口：一次请求里输入与输出合计的上限。网关的模型定义与 OpenRouter 目录给出的上下文长度都是总窗口。
- 预留：Claude Code 在每次请求里为回答预留的长度。对 claudex 的模型，预留通常是 32000；写了 `behaves_as` 的模型按所写的 Claude 型号预留，claudex 按 128000 计算（Claude Code 2.1.337 实测）。
- 输入上限：一次请求最多能送入的输入，也就是会话最长能增长到多少。claudex 按输入上限判断模型是否足够大，因为会话里增长的是每次请求的输入。

claudex 这样取得输入上限：配置里写了 `context` 就直接采用；否则采用总窗口减去预留之后的值。厂商另外报出的回答上限（例如 OpenRouter 目录里托管商的最大输出）不参与计算，因为这个上限只说明回答最多能写多长，不是每次都预留的长度。

- `openai` 与 `anthropic` 类来源没有外部数据，这两类来源的模型都要在 `[models]` 里写 `context` 才能使用。数值采用厂商文档或接口给出的上限：厂商直接给出输入上限的照抄；只给出总窗口的，写总窗口减去 32000，写了 `behaves_as` 的模型减去 128000。
- 写了 `catalog` 的模型只从目录采用名字、参考单价与分数，不采用上下文：上下文以网关与各来源为准。
- 不可用的模型不列入 `/model`；被本次的主模型、四个级别或启动选项用到时，启动报错，写明读数、出处与改法。`claudex models` 另列“不可用”一组，`claudex doctor` 会逐个报出这些模型。
- `context` 只用来声明真实的上限。为了提前压缩而将 `context` 写小，会使模型不可用；要提前压缩，请在 Claude Code 里使用 `/autocompact` 或环境变量 `CLAUDE_CODE_AUTO_COMPACT_WINDOW`。

下面两个例外需要注意：

- 写了 `behaves_as` 的模型，Claude Code 按所写的 Claude 型号计算窗口，窗口可能小于 1M，状态栏与压缩也随之按那个窗口计算。`claudex doctor` 对这类模型给出一行提醒。
- 一次回答写满 32000 被截断时，Claude Code 以 128000 的上限接着写。会话的输入已经接近总窗口减去 128000、又恰好遇到一次超长的回答时，该请求可能超出上游的限制。Claude Code 会按上游报出的上限重试，但是这种重试经过网关之后是否奏效，尚未核实。

目录条目没有来源一级的对应规则：直连的来源与 OpenRouter 上的名字往往不同（例如版本后缀），claudex 不按名字猜测，要显示费用与分数的模型逐个写 `catalog`。

分数是这个条目的 `benchmarks.artificial_analysis.intelligence_index`，即 [Artificial Analysis](https://artificialanalysis.ai)（一家独立的模型评测机构）的智能指数，由 OpenRouter 在目录里转载。一个模型只有一个值，不区分推理档位，只作参考；目录里没有就不显示。

订阅模型的定义优先从本机网关读取。网关未运行或某个通道的请求失败时，claudex 才使用该通道的缓存。刚启动时，网关可能已经接受请求，但还没有登记完模型。此时，空的或明显不完整的定义不会覆盖已有的可用缓存，旧模型也不会混入网关成功返回的清单。

OpenRouter 目录缓存 24 小时，`claudex models --refresh` 可以提前刷新。目录请求失败时使用已有缓存，不论缓存有多旧。没有分数字段的旧格式目录缓存当作过期。

### 5.4 两份片段

`gateway.extra.yaml` 按 CLIProxyAPI v8 的布局写网关自己的设置，claudex 将这份文件并入生成的网关配置：映射逐层合并；`api-keys` 与 `requests.payload` 之下的各个列表，片段的项在前，claudex 生成的项在后。监听的地址与端口、两枚本机 key、OAuth 凭据目录、缓存库的位置，以及与 claudex 来源同名的上游项，由 claudex 生成，片段里写了会报错。旧布局的写法（顶层的 `host`、`port`、`auth-dir`、`openai-compatibility` 等）同样报错，并指向 v8 的写法。

网关片段使用字符串键，值应能用 JSON 表示。日期一类的文本请加引号，避免 YAML 将它解析为日期对象。需要逐层合并的配置项应当写成映射。例如只需保留 claudex 生成的监听设置时，可以省略 `server`，也可以写 `server: {}`。单独写一行 `server:` 表示空值，会遮蔽生成的设置，因此 claudex 会报错。

`claude.extra.json` 是 Claude Code 启动设置的基底。claudex 生成的键覆盖其中的同名键，其余原样保留。`modelSettings` 以网关模型 id 为键，同一模型内按字段合并。例如，`examples/claude.extra.json` 为 `or/vendor-model-c` 设置了 `effortLevel` 和 `autoCompactWindow`。claudex 写入这个模型的 `maxEffortLevel` 时，会保留前两项；如果片段也指定了 `maxEffortLevel`，以 claudex 生成的上限为准。

请在 `claudex.toml` 里选定模型，使用 `claudex key set` 或 `claudex login` 配置来源。`claude.extra.json` 的 `env` 不接受 `ANTHROPIC_API_KEY`、`ANTHROPIC_AUTH_TOKEN` 或 `ANTHROPIC_MODEL`。自定义请求头中也不能包含 `Authorization` 或 `x-api-key`，无论来自片段还是继承的环境。存在冲突时，claudex 会在准备网关之前报错。

`env.ANTHROPIC_CUSTOM_HEADERS` 可以写入其他自定义请求头，每行一个。片段里的设置优先于继承的环境变量。`X-Claudex-Tier` 是保留头，claudex 会从两处去掉这个头，只在指定 `--fast` 时添加一次。

## 6. 启动与选模型

```bash
claudex                              # 用默认的 profile 启动
claudex --profile sub                # 本次使用 profile sub
claudex --model opus                 # 主模型采用本次 opus 级别上的模型，四个级别不变
claudex --model sub/model-b          # 主模型采用这个模型
claudex --sonnet or/vendor/model-c   # 仅本次将 sonnet 级别替换为这个模型
claudex --all plan/model-e           # 四个级别与主模型都采用这个模型
claudex --fast                       # 对 Codex 来源的请求使用 Fast
claudex -- --resume                  # -- 之后的参数原样交给 claude
```

claudex 只在完全识别输入时才启动会话：第一个参数是命令名就执行这个命令；是启动选项或者 `--` 就启动；没有参数也启动；其余一律报错，退出码 2，并列出相近的命令名。启动之后，`--` 之前只接受下表的启动选项，要交给 `claude` 的参数一律写在 `--` 之后。

| 启动选项 | 作用（只对本次启动生效） |
| --- | --- |
| `--profile <名>` | 本次启动使用指定的 profile；省略时使用默认的 profile。名字不存在是用法错误，报错列出已有的 profile |
| `--model <级别名或模型引用>` | 主模型采用本次该级别上的模型，或者采用所给的模型；四个级别不变 |
| `--fable <模型引用>`，`--opus`、`--sonnet`、`--haiku` 同形 | 将该级别替换为所给的模型 |
| `--all <模型引用>` | 四个级别与主模型均采用所给的模型；不能与 `--model` 和四个级别的选项同时使用，可以与 `--profile` 同时使用 |
| `--fast` | 为本次会话中所有发往 Codex 来源的请求申请 Fast，包括辅助任务和 subagent 的请求 |

启动选项给出的模型可以是清单里任何可用的模型，不受 `menu` 限制。

`--fast` 按每次请求的来源生效。例如主模型来自 OpenRouter、某个 subagent 使用 Codex 时，只有后者会经此选项请求 Fast。会话中切换模型后也按新请求的来源判断。启动提示和状态栏标记只说明 claudex 请求了 Fast，不表示上游已提供加速。未指定 `--fast` 时，claudex 不增加优先服务档，也不会取消客户端或网关另外指定的 `speed` 或 `service_tier`。

刚启动网关或改写网关配置后，模型可能还没有登记完毕。claudex 会为本次必需的模型短暂等待，清单齐全后立即继续。等待期间，您上次保存的主模型恢复可用时，claudex 仍会采用它，但不会只为这条记录或菜单里的可选模型延长等待。已知输入上限不足的模型不等待。

主模型按下面的次序采用第一个有的：`--model` 或 `--all`；所选 profile 记住的主模型（下面的“记住主模型”），前提是这个模型当前可用；profile 的 `main`。启动时打印一行，写明本次的 profile、主模型及其来由（启动选项、上次保存或 `main`），以及主模型保存过的推理强度。未保存时提示使用默认值；档位集合为空时，按第 7 节说明是否发送档位。带 `--fast` 时还会说明将向 Codex 请求 Fast。例如，未指定 Fast 时可能显示 `claudex：本次启动使用 profile daily，主模型 sub/model-b（取自上次保存），推理强度 medium`。

启动时，claudex 先校验配置和两份片段，根据 profile、启动选项和上次会话保存的选择确定候选模型，再按需生成配置并启动网关。取得清单与元数据后，claudex 核对来源，记录能确定归属的选择，检查本次使用的模型是否可用。通过检查后才同步视图目录（第 8 节）、生成启动设置并运行 `claude`。

订阅别名也可以带斜杠，例如 `oa/model-h`。即使通用来源已经启用强制前缀，claudex 仍会核对完整的网关 id。来源冲突或无法核实的模型不能用于启动或探测，也不列入菜单。只有其他 profile 或菜单使用的模型发生这类问题时，本次启动不受影响。请使用 `claudex doctor` 查看原因。

网关刚启动时，凭据可能已经出现，模型却尚未登记。若这份凭据可能影响本次选择，claudex 会在剩余的启动时间内复查。到期时注册仍为空，且别名、配置或模型定义中有同名线索，claudex 就会拒绝使用受影响的模型。没有同名线索时，按当时已登记的来源判断。管理接口查询失败不等于注册为空，此时无法确认来源。

对订阅模型，claudex 还会核对登记了这个模型的凭据。例如，一个账户需要重新登录，另一个账户只提供不同的模型，前一个账户的模型就不能用于启动或探测。只要还有一份可用凭据提供同一模型，您就可以继续使用它。临时冷却不等于停用。

`/model` 只列出下面这些模型，依次为：主模型；fable、opus、sonnet、haiku 四个级别本次所用的模型；`menu` 各项按书写的次序，来源展开成这个来源在清单里的模型。同一个模型只列一次，说明里写出这个模型的来源名与本次担任的全部角色（例如“主模型”“opus 级别”“本次的 opus 级别”），有分数时写“AA <智能指数>”。`menu` 里当前不在清单或者不可用的模型不列出，由 `claudex doctor` 报告。在会话的 `/model` 里切换照常生效；按回车保存的选择按下面的规则记住。

**记住主模型**。在会话的 `/model` 里选一行并按回车，Claude Code 将这个选择存入 claudex 一侧的设置副本（第 8 节）；按 `s` 只对这一场会话生效，不保存。下次启动 claudex 时，claudex 在视图目录的锁之下读出上次会话的保存，按下面的规则记入状态目录的 `profiles.json`：

- 恰好只有一个 profile 的五个位置或 `menu` 含有这个模型，就记在那个 profile 名下，下次使用这个 profile 启动时主模型从这个模型开始；
- 有几个 profile 含有这个模型、一个都没有，或者保存的是 `/model opus` 这类级别名（只表示那一场会话的某个级别，对应不到具体的模型）时，不记录，启动时提示一行；
- 在 `/model` 里选 Default 一行时，Claude Code 删除保存的值，与“未保存”无法区分，已有的记录不变；
- 记住的主模型当前不能使用（所在的来源缺少 key、不在清单里、输入上限不达标，或者已经不在这个 profile 的五个位置与 `menu` 里）时，本次从 `main` 开始并提示一行，记录保留，下次照常使用；
- 您修改了这个 profile 的 `main` 时，记录被删除，并提示一行；
- `claudex profile reset <名>` 删除一个 profile 的记录。当前视图里尚未读取的选择只属于这个 profile 时，一并清除。`claudex profile reset --all` 删除全部共享记录，并清除当前视图里尚未读取的选择。
- 不同来源可以提供同名的模型。claudex 会根据网关实际登记的模型核对来源，不凭定义缓存或菜单推断。只有来源与所属 profile 都能唯一确定时，才会记下这次选择。
- `profiles.json` 无法读取时，本次从 `main` 开始，提示一行，写明文件的位置与删除这个文件的办法，不中止启动。

同一个状态目录中的不同视图共用 `profiles.json`。同一视图中的两场会话在下次启动之前先后保存时，只留下最后一次保存。几个 profile 共用的模型不能靠回车记住，请使用 `--model` 或者修改 `main`。

重置不会启动网关。重置只处理共享记录和当前视图里的保存，不清除其他视图里尚未读取的选择。若当前视图的设置无法读取，或者单项重置时缺少判断已保存模型归属的依据，claudex 会报错并保留原记录和设置。清除视图保存失败时，claudex 会尝试恢复共享记录，恢复失败会另行提示。请检查视图设置；若缺少订阅模型定义，可在网关运行时使用 `claudex models` 核对模型，再重试。重置不阻止正在运行的 Claude Code 会话再次保存模型。

下面几种情形中止启动，报错写明原因与解决办法：配置的结构错误；本次的四个级别、主模型或启动选项给出的模型不在清单里（列出相近的模型与临时替换的写法），或者不可用（写明输入上限的读数与出处）；记住的主模型除外，这种情形回到 `main`；这些模型所在的通用来源缺少 key 文件，或者 key 文件的权限、格式不正确；数据目录不存在；您的 Claude 配置目录不存在，或者您的用户设置有内容而无法解析；网关的二进制不存在、端口被其他程序占用、正在运行的网关所用的端口与配置不同，或者网关在限定的时间内未就绪；`claude` 不在 `PATH` 上，或者无法找到 `claudex-client-key`。其余的问题不拦启动，由 `claudex doctor` 报告，例如其他 profile 用到的模型不在清单里、只被 `menu` 用到的来源，其 key 有问题。

## 7. 推理强度

Claude Code 有 `low`、`medium`、`high`、`xhigh`、`max` 五个推理档位，后端的模型未必全都支持。claudex 不维护映射表，只使用一条规则：实际档位是不超过所选档位的最高一个受支持档位；所选的档位低于最低的受支持档位时，取最低的一档。例如模型只支持 `low` 与 `high`，选 `xhigh` 时实际是 `high`，选 `medium` 时实际是 `low`。

- 通用来源上，claudex 为每个不受支持的档位在网关配置里生成一条改写的规则；所选的档位高于最高档时，启动设置另外封住上限。
- 订阅来源上，档位的换算由网关按网关的模型定义进行。
- 状态栏显示实际的档位；所选与实际不同时写成“所选→实际”；下面两种情形在档位之后加问号，表示没有保证：实际的档位要靠订阅来源上网关自己的换算，或者无法取得模型的档位集合。
- `claudex models` 对每个模型列出受支持的档位与五个档位各自的换算结果。
- 配置里写 `efforts = []` 时，通用来源的网关规则会去掉档位字段，状态栏不显示档位。这不表示关闭了所有推理。订阅来源由网关自行处理，不能保证省略档位字段，状态栏在所选档位后加问号。
- 无法取得档位集合的模型，档位原样发给上游；可以使用 `claudex probe` 探测之后写入 `[models]`。
- 会话里 `/effort` 保存的档位，Claude Code 按模型的 id 存入 claudex 一侧的设置副本（第 8 节），claudex 保留这个档位：每个模型各记各的档位，同一个模型在几个 profile 里共用。带 `behaves_as` 的模型同样按自己的 id 保存，不会落到所写的 Claude 型号上。从没保存过档位的模型按 Claude Code 的默认发送：不带 `behaves_as` 的是 `high`，带的取所写 Claude 型号的默认。`claude.extra.json` 里为某个模型写的档位压过会话里保存的档位。

## 8. 与普通 Claude 会话的关系

claudex 的会话与您直接运行 `claude` 启动的会话（以下简称普通会话）共用同一份 Claude 配置：会话记录、`CLAUDE.md` 与规则、skill、subagent、hook、插件、输入历史与 `.claude.json` 都是同一份，两种会话可以交替使用，也可以同时运行。

Claude Code 会将 `/model` 中按回车选定的模型写入用户设置。为了避免普通会话将网关模型 id 发往官方后端，claudex 通过视图目录共享会话记录和指令，单独维护用户设置。

每份 Claude 配置在 claudex 状态目录的 `claude-view/` 下都有一个视图目录。共享条目通过链接指向您的 Claude 配置目录（`CLAUDE_CONFIG_DIR` 所指的目录，未设置时为 `~/.claude`）和配套的 `.claude.json`。

**用户设置**

- 视图目录的 `settings.json` 是您的用户设置去掉模型一类的键（`model`、`availableModels`、`modelOverrides`、`modelPicker`、`apiKeyHelper`、`env` 里的 `ANTHROPIC_*`）之后，再叠加上 claudex 一侧的改动。
- 在 claudex 的会话里存入用户设置的内容（例如权限规则，以及 `/effort` 按模型保存的档位）只在 claudex 一侧生效，下次启动时保留；要让普通会话也使用这些内容，请您自己写入用户设置。`modelSettings` 按模型逐条比较：您在普通会话里给 Claude 型号保存档位，与 claudex 一侧给网关模型保存的档位互不影响。`/model` 回车保存的模型不留在设置副本里，claudex 在下次启动时读出这个模型、按 profile 记住（第 6 节）。
- 您在用户设置里的新改动，下次启动 claudex 时流入 claudex 一侧。同一项设置两边都改过而取值不同时，以您的用户设置为准，claudex 一侧的改动丢弃，启动时提示一行（只写设置项的名字，不写取值）。列表按逐条的新增与删除处理，两边改了不同的条目时各自生效。
- 如需放弃 claudex 一侧的全部设置改动，删除视图目录里的 `settings.json`，下次启动时将按您的用户设置重新生成；`claudex doctor` 会列出这个 `settings.json` 的完整路径。

**登录凭据与运行文件**

- `.credentials.json` 默认通过链接共享。如果视图目录已有独立的登录文件，claudex 会保留原文件，即使普通配置中没有同名文件，也不会将它移过去。两份文件分开不表示登录失效。请使用 `claudex doctor` 查看登录文件的位置，无需手工合并。
- 更新记录 `.last-update-result.json` 与 MCP 授权缓存 `mcp-needs-auth-cache.json` 由两侧分别维护。下次正常启动时，claudex 只移除视图目录中指向普通配置同名文件的旧链接，不删除目标文件。指向其他位置的链接只报告，不删除。`claudex doctor --fix` 不提前拆分这两种链接。

**其他条目与接续**

Claude Code 在视图目录里新建的其他文件或目录，claudex 会在下次启动时尝试并入您的 Claude 配置目录，并在原处建立链接，不覆盖已有内容。遇到同名冲突时，原文件会保留在视图目录中，启动时会提示您运行 `claudex doctor` 查看原因和处理办法。claudex 不写入您的用户设置。

- 会话记录是共用的，`claude --resume` 与 `claudex -- --resume` 列出同一批会话；使用哪一个命令接回，此后的请求就发往哪一边的后端。
- 会话记录、输入历史与 `.claude.json` 里会出现网关的模型 id，这是共用存档的直接结果。
- 在普通会话和 claudex 之间接续时，Claude Code 可能再次带入用户级 `CLAUDE.md` 的内容。claudex 保留指令和规则的共享链接，不改写历史消息。
- 项目一级的设置不经视图目录：从主目录启动时，当前目录的 `.claude` 就是您的 Claude 配置目录，Claude Code 会将权限提示里“以后不再询问”的规则写入其中的 `settings.local.json`，存入项目设置的规则则直接写入您的用户设置。这是 Claude Code 对项目一级设置的写入，两种会话本来就共用，claudex 不拦也不提示。
- 同步时有几个很短的窗口会使某一项改动落空，例如另一个 claudex 会话恰好在同步时保存了一项设置；这些窗口写在设计文档里。

## 9. 命令

| 命令 | 作用 |
| --- | --- |
| `claudex init` | 建立配置目录、数据目录与其中的 `auth/`，生成两枚本机 key 与初始的 `claudex.toml`；已有的文件不覆盖 |
| `claudex doctor [--fix] [--json]` | 分节的诊断（第 10 节） |
| `claudex models [来源名] [--profile <名>] [--upstream] [--refresh] [--json]` | 列出各来源的模型、元数据、推理档位的换算与智能指数，标明数据取自在线还是缓存；不可用的模型另列一组，写明原因与读数（`--json` 里每个模型都带 `usable`、`unusable_reason`、`input_limit`）；标出默认 profile 的五个位置、`menu` 与记住的主模型，带 `--profile` 时改为标出那个 profile 的；带 `--upstream` 时列出一个通用来源的上游实际提供的模型 |
| `claudex profile reset <名>`、`claudex profile reset --all` | 删除一个 profile 或全部 profile 记住的主模型（第 6 节）；配置里已经没有、只留有记录的 profile 名同样可以删除 |
| `claudex quota [--refresh] [--json]` | 订阅额度与余额（第 11 节） |
| `claudex key set <来源名>` | 从标准输入读入通用来源的 key |
| `claudex login <来源名>` | 订阅来源的 OAuth 登录，凭据由网关写入数据目录的 `auth/` |
| `claudex probe <模型引用>…` | 探测模型能否应答，以及接口是否接受工具声明、各推理档位和带图片的请求。接受声明不代表模型已经正确调用工具，接受图片也不代表模型能识别图片。发给模型的每个请求都至多等待 120 秒；一个模型失败时，如果网关健康，就只将失败记在这个模型上并接着探测下一个；如果网关不健康，就整批中止。每个模型要发出若干个请求，模型多或者上游慢时要较长的时间 |
| `claudex gateway start`、`stop`、`restart`、`status`、`install [版本]` | 网关的启停、状态与安装（第 12 节） |
| `claudex completion bash` | 输出 bash 的补全脚本 |
| `claudex version`、`claudex help` | 版本与用法，也可以写作 `--version`、`-V`、`--help`、`-h` |
| `claudex-client-key` | 向标准输出写一行网关的下游 key，供 Claude Code 的 `apiKeyHelper` 与其他本机工具使用；出错时非零退出，标准输出为空 |

来源名、模型引用或 profile 名以短横线起头时，可以在位置参数之前写 `--`，例如 `claudex models --json -- -oa`、`claudex probe -- -oa/model-h`、`claudex login -- -sub` 和 `claudex key set -- -oa`。请将选项放在 `--` 之前。`claudex profile reset -- --all` 只重置名为 `--all` 的 profile，`claudex profile reset --all` 则删除全部记录。直接启动会话时，`claudex --` 之后的参数仍原样交给 Claude Code。

`claudex probe` 只在接口明确拒绝所检验的参数时报告不接受。遇到认证失败、限流、服务错误或无法确定原因的拒绝时，探测会跳过该模型剩余的检验，不建议据此修改配置。

`claudex models` 指定来源时，只列出该来源的模型、不可用项、缺失项和元数据来源。所选 profile 的信息仍完整保留。`models` 与 `doctor` 都不启动网关；已有的网关刚启动时，两个命令只在启动窗口的剩余时间内等候本次所需的数据。`probe` 在发送模型请求之前等候路由登记，不会在等候期间重复发送探测请求。

退出码：0 成功，1 失败，2 用法错误。不接受位置参数的命令收到多余参数时，claudex 会在执行操作之前报错。正式的结果写到标准输出，提示与错误写到标准错误；`--json` 的输出不带任何修饰；设置了 `NO_COLOR` 或者输出不是终端时不使用颜色。

## 10. 诊断

`claudex doctor` 分节检查，每一节都独立，一节出错不影响其余各节。每条结果都以 `[OK]`、`[!]`、`[X]`、`[i]` 之一起头，分别表示正常、提醒、问题与说明；问题与提醒之后跟一行解决办法。有 `[X]` 时退出码为 1。

| 节 | 检查的内容 |
| --- | --- |
| 配置 | `claudex.toml` 与两份片段能否解析；0.1 留下的文件 |
| key 与登录 | 各 key 文件是否存在、权限与格式（被某个 profile 的五个位置用到的来源有问题记为问题，只被 `menu` 用到的记为提醒）；配置目录里没有对应来源的 key 文件；各订阅来源的凭据：停用或需要重新登录记为问题，冷却中或处于错误状态记为提醒，同一类有几份凭据时有一份可用即可，这时其余停用的记为提醒；凭据全部处于错误状态时，这个来源被某个 profile 的五个位置用到记为问题，否则记为提醒；上游以违反服务条款为由停用凭据时写明这一点，申诉的入口留在网关的凭据记录里，不打印；凭据可用而这个来源在网关里一个模型都没有时，被某个 profile 的五个位置用到记为问题，否则记为提醒；网关里没有对应订阅来源的凭据（经网关的管理接口核对，网关未运行时写“未核对”；只报告，不删除） |
| 网关 | 二进制与版本；进程与端口；健康检查；网关在运行而没有进程记录时，区分 claudex 启动的（提醒）与不是 claudex 启动的（问题）；生成的配置是否与输入一致 |
| 模型 | 订阅来源的模型定义与 OpenRouter 目录取自在线还是缓存；清单之外的引用；不可用的模型（被某个 profile 的五个位置用到记为问题，其余记为提醒；网关未运行或者没有目录缓存、本次未取得数据时仅记说明）；写了 `behaves_as` 的模型及其窗口例外；缺少元数据的模型 |
| profile | 逐个 profile 列出五个位置与 `menu`，标出不在清单里或者不可用的模型（不拦启动）；各 profile 记住的主模型；配置里已经删除、只剩记录的 profile |
| Claude Code | 检查 `CLAUDEX_CLAUDE_BIN` 指定的文件或 `PATH` 上的 `claude` 是否可执行，另报版本查询结果；检查能否找到状态栏渲染器的程序 |
| 视图 | 共享链接是否完整；独立登录文件的位置和待拆分的旧链接；其他未能并入您配置的条目与处理办法；claudex 一侧的设置改动（只写键的路径与改动的种类）；您的用户设置里的 `model` 是不是网关的模型 id；用户设置里有没有从主目录启动时会作为项目设置生效的模型一类的键 |

同一来源的多份凭据按本次清单中的顺序编号。诊断不显示凭据标识和上游返回的状态原文。

视图中可以并入主配置的文件会列为说明，留到下次正常启动时处理。`doctor --fix` 不会提前并入这些文件。修复后仍然缺失或指错的链接会列为问题。

网关未运行时，依赖网关的各项标为说明，不算问题。`--fix` 只修复几类确定的问题：收紧文件与目录的权限，删除残留的进程记录，重新生成与输入不一致的网关配置，刷新缓存，重建视图目录里缺失或指错的链接，删除 0.1 遗留的状态文件。`--fix` 不触碰 claudex 一侧的设置改动，不搬动视图目录里不是链接的条目，对您的 Claude 配置只读取。

## 11. 状态栏、费用与额度

启动设置的状态栏命令是 claudex 的适配器。适配器将 Claude Code 给状态栏的输入里几个标准的字段改成网关会话的口径，再交给您自己的状态栏程序（以下简称渲染器）照常渲染；渲染器取 `[statusline]` 的 `renderer`，没有写时取您的用户设置里 `statusLine.command` 的值。渲染器收到的是改写过的输入，其中没有以 claudex 命名的字段，所以渲染器不必知道 claudex。改写的只有这几处：`model.display_name` 换成清单里的显示名；`cost.total_cost_usd` 换成按单价结算的费用；`effort.level` 换成实际的档位；`rate_limits` 去掉，或者在 `extras = "slots"` 时换成订阅来源的额度；`prompt_cache` 里的 `warm`、`ttl`、`expires_at` 去掉，因为这三项按 Claude 的缓存时限推算，对别的后端不成立。

claudex 特有的内容有五项：来源；档位（所选与实际不同、或者没有保证时）；额度；Fast 的标记；费用是估算的口径。显示的办法由 `extras` 决定：

- `line`（默认）：适配器在渲染器的输出之后另画一行，以 `claudex` 起头。任何渲染器都适用。
- `slots`：适配器将这些内容填入输入里一个可选的 `slots` 对象，由渲染器画在自己的版面里，不另画一行。只在您的渲染器识别 `slots` 时选用。

`slots` 对象有四个键，都可以省略，名字与含义只按位置约定：

| 键 | 类型 | 含义 |
| --- | --- | --- |
| `after_model` | 字符串的列表 | 跟在模型名与推理强度之后的短标记（档位、Fast） |
| `limits_label` | 字符串 | 写在 `rate_limits` 各个窗口之前的标签，说明这组额度属于谁 |
| `after_limits` | 字符串的列表 | 跟在额度之后的短标记（来源、写不进 `rate_limits` 的窗口、余额） |
| `cost_prefix` | 字符串 | 放在金额前的估算标记“≈”；只计入部分用量时还包含“部分” |

`extras = "slots"` 时，订阅来源里时长与 5 小时、7 天相差不到十分之一的用量窗口写入 `rate_limits.five_hour` 与 `rate_limits.seven_day`，格式与 Claude Code 的这个字段相同：`used_percentage` 是已用的百分比（0 到 100），`resets_at` 是重置时刻的 epoch 秒，没有时不写；一个位置上有几个窗口时取已用比例最高的一个，其余以“名字 已用比例”的短标记放入 `after_limits`。

没有渲染器，或者渲染器失败、超时、无输出时，适配器自己输出一行（显示名、推理强度与费用）代替，并按 `line` 的办法另起一行写出特有的内容。

**费用**是当前会话主对话的参考金额，不是账单。状态栏刷新时，claudex 从 Claude Code 指定的主对话转录中读取新增记录，按已完成响应的最终用量结算。同一次响应包含多个内容块时只计一次；两次响应的用量相同也分别计入。流式开头的输入估计、辅助任务和 subagent 的用量不计入。费用缓存不保存对话正文或工具内容。

普通输入、缓存读取、缓存写入和输出分别使用响应所属模型对应的 OpenRouter 目录单价（第 5.3 节），不计 Fast、长上下文、时段或折扣等倍率。订阅额度、OpenRouter 实际路由到的托管商价格和直连来源的账单可能与参考金额不同。

接续会话时，只要该会话的费用缓存仍然有效，已核实的累计金额就会保留。旧版按状态栏快照累计的金额和无法核实归属的旧分组都不会沿用。重建缓存时，若无法核实历史响应的来源和当时的单价，claudex 不会按本次启动的价格补算。多个请求交错时，归属尚未确定的内容块不另计一笔。存在无法归属或缺少对应单价的用量时，金额旁会标明“部分”。例如，普通输入 10000 token，每百万 token 为 8 美元，另有 490000 token 的缓存读取但没有缓存读价，参考金额为 0.08 美元，标为部分估算。若缓存读价明确为零且没有其他缺项，金额相同，但不标“部分”。完全没有计价依据时不显示金额，也不使用客户端的美元估价代替。

**额度**由 `claudex quota` 读取：Codex 来源的用量窗口与 credits，以及网关最近一次从响应头记下的逐模型额度信号（`quota` 里写作“模型 <id>”，`--json` 里的键是 `model_signals`，状态栏不显示）；Antigravity 来源的额度；`openrouter` 类来源的购买余额（累计购买减去累计使用，不另加有使用限制的赠送额度）。订阅来源的额度经网关的管理接口以已存的凭据代发请求取得。Antigravity 的额度按模型家族分组，每组都有 5 小时与每周两个桶，桶里不列出模型，所以当前模型在 Antigravity 来源上时，状态栏显示这个来源的全部桶，窗口名带组名。无法取得窗口长度时，窗口写作“主窗口”“次窗口”。

Codex 的账户额度和逐模型信号分别更新。逐模型窗口的时长为零时，`claudex quota` 不显示该窗口；使用比例为零且时长有效的窗口照常显示。某个信号无效时，命令会提示对应的模型，保留其他有效窗口。`--json` 输出的 `model_signal_errors` 列出信号异常的模型 id。只要账户额度读取成功，状态栏就显示新读数，不会因为逐模型信号异常而标为“额度旧值”。

状态栏只读取额度缓存。缓存超过 60 秒或损坏时，适配器会在后台请求刷新。账户额度中的比例越界或不是有限数时，该来源刷新失败，其他来源不受影响。刷新失败后，状态栏保留仍然有效的旧读数，并标明上次成功读取的时间；没有成功读数时不以零代替。`claudex quota` 将到达重置时刻的窗口标为“已过期”并写明记录时间，状态栏不再显示这类窗口。

## 12. 网关

网关由 claudex 按需启动，以独立的进程在后台常驻，会话退出时不停止；网关只监听 `127.0.0.1`。网关的配置由 claudex 生成，放在状态目录里，权限 0600；配置的输入（`claudex.toml` 里与网关有关的部分、`gateway.extra.yaml`、各 key 文件与元数据）未变化时不重写，网关写回配置的内容不会引起下次重写。

claudex 默认启用两项网关设置：

- `routing.force-model-prefix`：通用来源使用带前缀的模型 id，避免同名的订阅请求误入通用来源。如果其他程序也在使用这个网关，请检查它们是否仍在使用通用来源的不带前缀的别名。此开关不能区分多个不带前缀的同名来源。
- `client.claude.show-codex-commentary`：将 Codex 写给您阅读的工具调用前后说明显示为普通正文，不将推理摘要改成正文。展开详情时可能同时看到用于历史回放的标记块和正文副本。若希望关闭，在 `gateway.extra.yaml` 中将此项设为 `false`，并确认网关进程没有设置 `CPA_VISIBLE_CODEX_COMMENTARY=1`。

安装软件不会立即应用新的配置。新版 claudex 首次同步时可能触发共享网关热加载，影响其他会话后续的请求。若有其他程序共用网关，请先安排好切换时间。

修改 `gateway.extra.yaml` 中的 OAuth 别名、原名保留方式和排除条件，或为通用来源增加带前缀的模型，都可能影响已有会话。claudex 会在写入前核对这些名称。网关未运行时，`claudex models` 展示的是候选模型，未核对运行中的注册。网关正在运行但配置无法读取时，清单不会将未核实的模型列为可用。

如果修改可能改变模型的来源，而网关又无法提供足以区分新旧路由的注册信息，claudex 会拒绝在线写入整份新配置，原配置继续生效。例如，删除一个只提供同名模型的无前缀来源后，另一个来源仍然提供这个模型，清单可能完全不变。遇到这种提示，反复启动会话不能完成切换。请先确认其他会话可以中断，再在独立终端运行 `claudex gateway restart`。普通设置和可以核实的路由变化仍可热加载。

旧版本留下的网关进程记录仍可用于识别进程，但没有启动时的路由摘要。若 claudex 提示无法核实某个同名模型的来源，请先检查来源与别名。确需重新启动时，请选择不会影响其他会话的时机。无需手工修改或删除进程记录。

重启前，claudex 先核对二进制与生成网关配置所需的本地输入。预检失败时不停止原网关。通过检查后，claudex 只向已确认身份的进程发送终止信号，再使用核对过的输入启动网关。预检不能保证网关接受全部原生设置；如果新进程启动失败，claudex 不自动回滚。

网关命令：

- `claudex gateway start`：网关未运行时启动，等到就绪；输出“网关已启动”或“网关已在运行”。
- `claudex gateway stop`、`restart`：结束网关（`restart` 再启动），会中断正在经网关通信的会话，所以在终端里运行时先请您确认，带 `--yes` 时不询问。claudex 按状态目录里的进程记录找到网关；记录不在时（例如网关是更早的版本启动的），到 `/proc` 里查找可执行文件与配置路径都相符的进程，找到之后结束这个进程。端口上的网关不是 claudex 启动的时，claudex 不结束这个网关，而是报错并以退出码 1 结束，`restart` 随之中止。`restart` 只在确实新启动了网关时输出“网关已启动”；另一个 claudex 在这期间已经启动了网关时，输出“网关已在运行，未重启”，并以退出码 1 结束。
- `claudex gateway status`：已安装的版本、正在运行的版本、进程与端口，以及发布页上最新的正式发布。安装了新版本之后，运行 `claudex gateway restart` 才生效。
- `claudex gateway install [版本]`：从发布页下载 Linux x86_64 的归档，按 `checksums.txt` 核对 SHA-256，核对归档成员的路径，解出二进制放入以版本命名的目录，再将链接 `cli-proxy-api` 改为指向这个二进制。不启动也不停止网关。

网关的工作目录是 claudex 的状态目录，网关的日志与管理面板写在其下。网关的启动输出在状态目录的 `gateway-boot.log` 里。

## 13. 文件与环境变量

| 位置 | 默认 | 环境变量 | 内容 |
| --- | --- | --- | --- |
| 配置目录 | `~/.config/claudex/` | `CLAUDEX_CONFIG_DIR` | `claudex.toml`，两份片段，key 文件 |
| 数据目录 | `~/.local/share/claudex/` | `CLAUDEX_DATA_DIR` | 网关的 OAuth 凭据目录 `auth/` |
| 状态目录 | `~/.local/state/claudex/` | `CLAUDEX_STATE_DIR` | 网关配置、进程记录与锁、网关日志、启动设置与会话记录、额度缓存、费用结算状态、各 profile 记住的主模型 `profiles.json`、视图目录的根 `claude-view/` |
| 缓存目录 | `~/.cache/claudex/` | `CLAUDEX_CACHE_DIR` | 网关模型定义与 OpenRouter 目录的缓存 |
| 网关的各个版本 | `~/.local/lib/cliproxyapi/` | `CLAUDEX_GATEWAY_DIR` | 每个版本一个子目录 |
| 网关的链接 | `~/.local/bin/` | `CLAUDEX_BIN_DIR` | 指向当前版本二进制的链接 `cli-proxy-api` |

表中 `CLAUDEX_*_DIR` 若为相对路径，以调用 claudex 时的工作目录为准。前四个在设置了对应的 `XDG_CONFIG_HOME`、`XDG_DATA_HOME`、`XDG_STATE_HOME`、`XDG_CACHE_HOME` 且为绝对路径时，以该变量所指的路径为根。配置目录、数据目录与 `auth/` 只由 `claudex init` 建立，权限 0700；状态与缓存目录在写入时按需建立，权限 0700。启动设置、会话记录与费用缓存七天未被状态栏刷新时，在下次启动时删除。费用缓存丢失后，claudex 只能根据转录重新核算有归属依据的部分。

`CLAUDEX_SESSION_STARTED_AT` 由 claudex 在启动客户端前设置，供状态栏区分本次启动与接续前的请求。无需手工设置。

`CLAUDEX_CLAUDE_BIN` 可以指定 `claude` 可执行文件的路径。未指定时，claudex 使用 `PATH` 上的第一个 `claude`。如果指定的文件不存在或不可执行，启动会报错，不会改用其他安装版本。

`CLAUDEX_MAIN_CLAUDE_DIR` 与 `CLAUDEX_MAIN_CLAUDE_JSON` 指定您的 Claude 配置目录与配套的 `.claude.json`。claudex 在启动设置里写下这两个变量，使会话里再运行的 claudex 找到同一份配置。

## 14. 升级

**从 0.5 升级**时，先检查下面几项。更早版本还需要完成对应小节的配置修改。

- 请核实系统允许使用进程描述符（第 2 节），检查额外片段和自定义请求头中是否有保留的认证项（第 5.4 节）。带认证的直连请求请配置最终地址，避免依赖重定向。
- 检查同一通用来源是否包含换算后重名的模型（第 5.2 节）。正常模型的 id 不变。其他程序若共用网关，请让它们使用完整的带前缀 id。
- 安装与切换网关进程是两件事。请为首次同步配置预留时间，因为同步可能触发热加载。不能核实来源切换时，按第 12 节的说明择时重新启动。不要在依赖该网关的会话里中断网关。
- Codex 公开说明默认显示；如需关闭，见第 12 节。要申请 Fast，请使用 `--fast`，不要在自定义头里手工设置 `X-Claudex-Tier`。
- 无需迁移登录凭据或手工删除旧链接。下次正常启动时，视图会按第 8 节的规则处理两种运行文件。接续旧会话时，已无法核实的费用不会计入新金额，详见第 11 节。
- 不接受位置参数的命令会拒绝多余的参数。`models` 指定来源时，`origins` 和 `missing` 也只包含该来源的信息。订阅模型需要有登记了该模型的可用凭据。

如果需要修改配置，请在升级时一并修改。配置无法解析时，依赖配置的命令都会报错，状态栏的额度也无法刷新。

### 14.1 从 0.4 升级

0.5 规定 claudex 只使用输入上限不少于 900000 的模型（第 5.3 节），并去掉了逐模型的压缩窗口。按下面的次序做：

1. 删除 `claudex.toml` 里的 `compact_factor`。保留这个键时，claudex 无法读入配置，后面的诊断也无法运行。
2. 运行 `claudex doctor`，查看模型与 profile 两节报出的不可用模型。
3. `openai` 与 `anthropic` 类来源的模型，在 `[models]` 里写 `context`（输入上限）；`context` 原来为了提前压缩而写小的，改成真实的上限。
4. 仍然不达标的模型，从 profile 里换掉。

| 内容 | 变化 | 升级之后要做的事 |
| --- | --- | --- |
| `claudex.toml` 的 `compact_factor` | 去掉，写了会报错 | 删除 |
| `[models]` 的 `context` | 含义写明为输入上限；不达标或无法取得上下文的模型不可用 | 按上面的步骤补写或换模型 |
| 启动设置 | 不再写逐模型的 `autoCompactWindow`；启动时不再清掉环境里的 `CLAUDE_CODE_AUTO_COMPACT_WINDOW` | 要提前压缩时在 Claude Code 里设置 |
| 显示名 | 写了 `catalog` 的模型改取 OpenRouter 目录的名字并去掉厂商前缀；`/model` 的标签与状态栏的模型名随之变化 | 想使用别的名字时写 `name` |
| 状态栏 | `slots` 的 `limits_label` 与 `after_limits` 里的来源只写来源名；过期的额度窗口不显示 | 无 |
| `claudex models --json` | `context` 改为 `input_limit`（含义是输入上限）；每个模型都新增 `usable`、`unusable_reason`，不可用的模型也在列表里 | 读取这份输出的脚本将 `context` 改为 `input_limit`，按需使用新的键 |
| `claudex quota --json` | `images` 改名为 `model_signals`；每个窗口新增 `recorded_at`（记下读数的时刻，无法取得时为 null） | 读取这份输出的脚本改用新的键 |
| `claudex gateway stop`、`restart` | 没有进程记录的网关也能结束；端口上的网关不是 claudex 启动的、或者 `restart` 未重启时退出码为 1 | 无 |
| `claudex doctor` | 新增几种记为问题的情形：不可用的模型被 profile 的五个位置用到、凭据停用或需要重新登录、订阅来源在网关里没有任何模型；原来退出码为 0 的环境可能变为 1 | 按诊断给出的办法处理 |
| `claudex probe` | 图片一项写作“上游接受带图片的请求”；一个模型失败不再中止整批 | 无 |

### 14.2 从 0.3 升级

0.4 将级别从模型移到 profile 里：模型不再带级别，profile 直接写明主会话与四个级别各使用哪个模型。0.3 的写法在读配置时报错，并写明新的写法。先完成下面的改动，再照 14.1 的步骤操作。

| 内容 | 变化 | 升级之后要做的事 |
| --- | --- | --- |
| `claudex.toml` 的模型条目 | `tier` 去掉；`price` 改名 `catalog` | 删除 `tier`；`price` 改写成 `catalog` |
| `claudex.toml` 的 profile | `sources`、`models` 去掉；`main` 与 `fable`、`opus`、`sonnet`、`haiku` 五个键都必填，`main` 由级别名改为模型引用；新增可选的 `menu` | 按表下的步骤改写 |
| `/model` | 只列主模型、四个级别与 `menu`，不再列出全部模型 | 想在 `/model` 里看到的来源或模型写入 `menu` |
| 主模型与推理强度 | `/model` 回车保存的主模型按 profile 记住，`/effort` 保存的档位按模型保留（第 6、7 节） | 无 |
| 费用与分数 | 费用一律标为估算，`slots` 的 `cost_prefix` 对 `openrouter` 类模型由空变为“≈”；`/model` 与 `claudex models` 显示智能指数 | 直连来源的模型要显示费用与分数时写 `catalog` |
| `claudex models --json` | 每个模型去掉 `tier`、`defaults`、`borrowed`，新增 `roles`、`menu`、`aa_intelligence`；顶层去掉 `unresolved`，新增 `remembered_main` | 读取这份输出的脚本改用新的键 |
| 命令 | 新增 `claudex profile reset` | 无 |

改写 profile 的步骤：

1. 对每个 profile，写出 `main` 与四个级别的键，每个键写一个模型引用。0.3 里自动取得的默认，可以在升级之前使用 0.3 的 `claudex models` 查出；`main` 写成原来那个级别上的模型。
2. 原来使用 `sources` 列出的来源，如果还想在 `/model` 里看到这些来源的全部模型，写入 `menu`；原来使用 `models` 列出的单个模型同样写入 `menu`。
3. 删除 `sources`、`models` 与模型条目里的 `tier`。

## 15. 局限、安全与备份

局限：

- 只支持 Linux x86_64 与 CLIProxyAPI v8 的配置布局（第 2 节）。
- claudex 是个人维护的非官方项目；经网关使用订阅可能与各家的服务条款相抵，风险由您自己承担。
- 费用是按 OpenRouter 标价折算的估算，不是账单；额度只接入 Codex、Antigravity 与 OpenRouter（第 11 节）。
- 后端不支持的推理档位按第 7 节的规则换算，订阅来源上的换算没有保证。
- 只使用输入上限不少于 900000 的模型；预留的长度取自 Claude Code 2.1.337 的实测，Claude Code 改变预留之后，判定可能偏宽或偏严。写了 `behaves_as` 的模型与回答被截断之后的那一次请求是两个例外（第 5.3 节）。
- 与普通会话共用配置带来的几处后果见第 8 节末尾。
- 记住主模型有两处限制：两场会话在下次启动之前先后保存时，只留下最后一次保存；几个 profile 共用的模型不能靠回车记住（第 6 节）。

安全与备份：

- key 只从权限为 0600 的文件读取，只写入权限为 0600 的网关配置，不进入命令行参数、日志、错误信息、启动设置与缓存。
- 网关只监听回环地址；claudex 对本机网关的请求不经环境里的代理。
- claudex 访问本机网关、直连上游查询模型或查询 OpenRouter 余额时不跟随 HTTP 重定向。请配置最终服务地址。订阅额度由网关代为查询，网关向服务商发出的请求和网关自己的日志由网关管理。
- 生成的网关配置、key 文件、OAuth 凭据目录与网关的日志都含凭据或凭据的片段，备份与同步时请排除这些文件与目录。
- 视图目录可能含有独立的登录凭据。即使跳过链接，备份工具也可能收录这些文件；跟随链接时还会读到共享的凭据、会话记录和其他配置。请将视图目录与 Claude 配置目录同样保护。
- 下载的网关归档先核对校验和与成员的路径，再解包。

## 16. 开发

```bash
uv sync --locked --group dev
uv run --locked python -m pytest
ruff check . && ruff format --check .
basedpyright --pythonpath .venv/bin/python
```

测试全部离线：网关由一个假的可执行程序代替，`claude` 由假的脚本代替，OpenRouter 目录、网关的发布页与各额度接口由本地的假服务代替；全部可写的根与 Claude 配置目录都指向临时目录。设计与实施计划在 `docs/specs/` 与 `docs/plans/`，架构在 `docs/architecture.md`。

## 17. 反馈与贡献

问题与建议请在 GitHub 的 [issue](https://github.com/0-Br/claudex/issues) 里提出。claudex 目前不接受外部的代码贡献。

## 18. 许可证

见 [LICENSE](LICENSE)。claudex 由 [0-Br](https://github.com/0-Br) 个人维护。
