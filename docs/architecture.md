# claudex 架构

本文件记载 claudex 的系统设计：它是什么、按哪些原则设计、由哪些模块组成、启动时按什么次序工作、数据放在哪里，以及 claudex 与 Claude Code、网关各自承担什么。设计的全文与理由见 `docs/specs/2026-12-01-rewrite-design.md`，其中选模型的部分先后由 `docs/specs/2026-12-02-profiles-design.md` 与 `docs/specs/2026-12-05-profile-slots-design.md` 取代，上下文与压缩的部分由 `docs/specs/2026-12-05-context-and-wording-design.md` 取代。

本文件把 Claude Code 请求模型时用的 fable、opus、sonnet、haiku 四个名字称为“级别”；“档位”只指推理强度（`low` 到 `max`）。

## 项目定位

claudex 以一份专用的启动设置运行 Claude Code，将模型请求经本机回环地址上的 CLIProxyAPI 网关转到使用者选定的后端：订阅来源（`codex`、`antigravity`，经网关的 OAuth 通道）与通用来源（`openrouter`、`openai`、`anthropic`，经 key）。一份 `claudex.toml` 写明来源、逐模型的例外与 profile（主会话与四个级别各使用哪个模型，以及 `/model` 里另外列出哪些模型）；claudex 生成网关的配置、按需启动网关、取得模型的清单与元数据、写出启动设置，再运行 `claude`。

能力的边界：

- 只管启动与配置，不代理请求：协议转换、凭据的轮换与冷却都在网关里。
- 只支持 Linux x86_64 与 CLIProxyAPI v8 的配置布局。
- 不改写使用者的 Claude 用户设置；与普通的 Claude Code 会话共用其余的全部配置。
- 费用是按 OpenRouter 标价折算的参考价，不是账单；智能指数采用 OpenRouter 目录转载的 Artificial Analysis 指数，只作参考；额度只接入 Codex、Antigravity 与 OpenRouter 三种来源。

## 核心设计原则

- **配置只写选择**。模型的显示名、上下文长度、推理档位与单价由 claudex 在运行时从网关与 OpenRouter 目录取得，配置里只写来源、profile 与少数例外；级别是 profile 里的位置，不是模型的属性，profile 逐个写明主会话与四个级别使用哪个模型，claudex 不推断、不替使用者挑选；模型与 OpenRouter 目录条目的对应只按配置与来源类型确定，不按名字猜测；代码里不出现任何具体的模型名与网关的版本号，所以上游上架或改名模型时 claudex 不必发布新版本。
- **只使用 1M 一级的模型**。Claude Code 对无法识别的网关 id 按 1M 的窗口计算上下文，claudex 与之一致：只使用单次请求的输入上限不少于 900000 token 的模型，不为每个模型进行窗口的兼容与调整，压缩交给使用者在 Claude Code 里控制。输入上限取配置的 `context`，或者取网关定义与目录的总窗口、减去 Claude Code 每次为回答预留的长度；不达标与取不到的模型单独记为不可用，凡是判断“在不在清单里”的地方都先查不可用的一组，报出原因与读数。
- **结构错误当场拦下，其余的只拦截本次**。配置文件的结构错误（语法、无法识别的键、不合规则的取值、profile 缺键、引用了来源已经排除的模型）对任何 profile 都在网络请求之前报错并指出位置；上游变化造成的失效与 key 的问题，只在涉及这一次启动用到的模型（四个级别、主模型与启动选项给出的模型）时拦截，不替换、不回退，其余的由诊断命令报告。唯一的例外是记住的主模型：它是状态而不是配置，此刻不可用时这一次回到 profile 的 `main` 并提示，记录仍然保留。网关配置的内容与所选的 profile 无关。
- **命令行严格**。只在完全识别输入时才启动会话，交给 `claude` 的参数只写在 `--` 之后，使一个拼错的词不会被当作提示词启动一个会话。
- **与普通会话共用，不改使用者的设置**。会话经视图目录读写 Claude 配置：除用户设置之外都是链接，用户设置由 claudex 持有，叠加 claudex 一侧的改动；claudex 任何时候都不写入使用者 Claude 配置目录里的用户设置 `settings.json`。使用者自己的状态栏程序（渲染器）也不必知道 claudex：适配器只改几个标准字段，特有的内容另起一行或经通用的显示槽位给出。
- **推理档位的换算可见**。只有一条规则（不超过所选档位的最高受支持档位），只有一个函数实现这条规则，网关规则、启动设置、`models` 的列表与状态栏都经这个函数取得；实际的档位总是显示出来，没有保证时标明。
- **凭据只在文件里**。key 只从 0600 的文件读取，只写入 0600 的网关配置，不进入命令行参数、日志、错误信息、启动设置与缓存。
- **能交给上游的交给上游**。见“与上游能力的分工”一节；Claude Code 或网关提供了等价的能力时，claudex 的对应部分退场。

## 技术栈

- Python 3.12 起，运行依赖只有 PyYAML；标准库完成 HTTP、文件锁、进程与 TOML 的解析。
- 以 uv tool 按 git tag 安装，提供 `claudex` 与 `claudex-client-key` 两个入口。
- 测试使用 pytest，全部离线：网关、`claude`、OpenRouter 与额度接口都由本地的假程序或假服务代替。

不选的方案：bash 启动器（0.1 的形态，解析配置与生成设置都要在 Python 与 shell 之间来回）；换用现成的同类工具（不支持按 profile 选四个级别的模型与视图目录这两项核心的需求，claudex 吸收了其中命令分发、在线的模型目录与分节诊断的做法）；为 claudex 另建一份独立的 Claude 配置目录（会话记录、规则与插件都会分成两份，与“体验一致”的要求相抵）。

## 模块

| 模块 | 职责 |
| --- | --- |
| `cli` | 命令分发、参数解析、退出码；命令表 `COMMANDS` 与启动选项表 |
| `config` | `claudex.toml` 与两份片段（`gateway.extra.yaml` 与 `claude.extra.json`）的解析与校验，模型引用的解析，旧写法的报错 |
| `profiles` | 状态目录里 `profiles.json` 的读写：各 profile 记住的主模型、归属与清除 |
| `paths` | 六个可写的根目录与全部文件路径，用到时求值 |
| `keys` | key 文件的生成、读取、权限与格式校验；`claudex-client-key` 的入口 |
| `effort` | 推理档位的名字、归一与换算，换算只有 `resolve` 一个函数 |
| `lineup` | 模型的清单与元数据：网关的模型定义、OpenRouter 目录、配置里的例外，带缓存 |
| `gateway.client` | 对本机网关的 HTTP 请求，包括管理接口；不经代理，带超时 |
| `gateway.render` | 生成网关配置，按输入的摘要判定是否重写，临时文件加改名写入 |
| `gateway.process` | 网关进程的启动、停止、身份核对与健康检查；进程记录不在时从 `/proc` 找出可执行文件与配置路径都相符的进程 |
| `gateway.install` | 网关二进制的下载、校验与版本切换 |
| `view` | 使用者 Claude 配置的定位，视图目录的同步：链接、并入与用户设置的叠加 |
| `launch` | 启动的校验、启动设置与会话记录的生成、`exec claude` |
| `doctor` | 分节的诊断与修复 |
| `quota` | 订阅额度与余额的读取与缓存 |
| `statusline` | 状态栏适配器与费用结算 |
| `probe` | 对一个模型的能力探测 |
| `output` | 异常的基类与面向使用者的输出 |

依赖的方向：`cli` 在最上层；`launch` 与 `doctor` 使用 `view`、`lineup` 与 `gateway`；`gateway` 与 `lineup` 使用 `config`、`keys` 与 `effort`；`paths` 与 `output` 在最下层，不依赖其他模块。

模型在网关里的 id 只由 `lineup.gateway_id_for` 定义：通用来源是 `<来源名>/<上游 id 把 / 换成 ->`，生成的网关配置以来源名作 `prefix`、以换过的上游 id 作别名，例如 `openrouter/moonshotai-kimi-k3.1-pro`；订阅来源就是上游的 id。网关的日志与管理接口里出现的是这个 id，按它找回配置里的模型引用。

## 启动次序

1. 解析参数：遇到无法识别的词时，以退出码 2 结束。
2. 读取并校验 `claudex.toml` 与两份片段；这时还没有任何网络请求。
3. 确定这次的四个级别与主模型：四个级别读取所选 profile 的键，再套用启动选项的替换。在视图目录的锁之下读出上一次会话在 `/model` 里保存的模型，恰好属于一个 profile 时记入 `profiles.json`；主模型依次采用启动选项、所选 profile 记住的主模型、`main`。记住的主模型所在的来源缺 key 时，这一步就回到 `main`。
4. 获取不依赖网关的元数据：配置里的例外与 OpenRouter 目录（在线或缓存）。
5. 准备网关：配置的输入有变化时重新生成，网关尚未运行时启动，等到健康检查通过。
6. 获取 `/v1/models` 与模型定义，得到清单与全部元数据，并将输入上限不达标或取不到的模型分到不可用的一组。
7. 核对这次的四个级别与主模型都在清单里并且可用；记住的主模型只按第一次取到的清单核对，不在清单里或者不可用就回到 `main`；刚改写过网关配置时，在限定的时间内轮询等其余这些模型出现，不可用的模型不等待。
8. 同步视图目录，写出启动设置与会话记录，整理环境变量，`exec claude --settings <文件>`。

会话里运行的状态栏命令是 `python -P -m claudex.statusline`：它读取会话记录，改写输入里的标准字段，调用使用者的渲染器，按 `extras` 另画一行或填写显示槽位；额度缓存过期时在后台启动一次 `claudex quota --refresh`。

## 数据的位置

| 根目录 | 缺省 | 内容 |
| --- | --- | --- |
| 配置目录 | `~/.config/claudex/` | `claudex.toml`、两份片段、key 文件 |
| 数据目录 | `~/.local/share/claudex/` | 网关的 OAuth 凭据目录 `auth/` |
| 状态目录 | `~/.local/state/claudex/` | 网关配置与摘要、进程记录与锁、网关日志、`sessions/` 下的启动设置、会话记录与费用结算状态、额度缓存、各 profile 记住的主模型 `profiles.json`、视图目录的根 `claude-view/` |
| 缓存目录 | `~/.cache/claudex/` | 网关模型定义与 OpenRouter 目录的缓存 |
| 网关的各个版本 | `~/.local/lib/cliproxyapi/` | 每个版本都有一个子目录 |
| 网关的链接 | `~/.local/bin/` | `cli-proxy-api` |

每个根目录各有一个 `CLAUDEX_*_DIR` 环境变量，前四个根目录另外读取 `XDG_*_HOME`。配置目录与数据目录只由 `claudex init` 建立，其余按需建立，目录的权限为 0700，含凭据的文件为 0600。状态目录里的网关配置、启动设置、会话记录与缓存都可以由配置重建；不能重建的有两样，即 `profiles.json` 里记住的主模型，以及视图目录用户设置里 claudex 一侧的改动（例如权限规则与按模型保存的推理档位）；这两样丢失之后回到配置写明的起点，不影响启动；使用者的 Claude 配置目录由 Claude Code 管理，claudex 不建立它，只将视图目录里 Claude Code 新建的条目并入其中。

## 与上游能力的分工

| 事项 | 谁承担 | 说明 |
| --- | --- | --- |
| 协议转换、OAuth、凭据的轮换与冷却 | 网关 | claudex 只生成配置 |
| `/model` 的清单 | Claude Code 的 `modelPicker` | claudex 只写这个键 |
| 上下文的窗口与压缩 | Claude Code（对无法识别的 id 按 1M 计算） | claudex 只判定模型是否达到 1M 一级，不写窗口 |
| 按模型的推理强度上限 | Claude Code 的 `modelSettings` | claudex 只写取值 |
| 推理档位的改写 | 网关的 `requests.payload` 规则 | 通用来源的规则由 claudex 生成；订阅来源由网关按模型定义换算 |
| 模型的选择不写入使用者的设置 | Claude Code 的 `CLAUDE_CONFIG_DIR` | claudex 建立并同步视图目录，其余的配置以链接共用 |
| 会话里主模型与推理强度的保存 | Claude Code 的 `/model` 与 `/effort` | claudex 在下一次启动时读出保存的主模型并按 profile 记住；推理强度按模型留在视图目录的用户设置里 |
| 模型的评测分数 | OpenRouter 目录转载的 Artificial Analysis 指数 | claudex 只读取并缓存 |
| 状态栏的渲染 | 使用者的渲染器 | claudex 只改几个标准字段；特有的内容另起一行，或者经通用的显示槽位交给渲染器 |
| 模型的清单与定义 | 网关的管理接口 | claudex 只读取并缓存 |
| 网关的版本 | 使用者 | claudex 提供安装命令，不自动升级 |
| 费用的估算 | claudex | Claude Code 的原生费用对第三方模型没有意义 |
| 订阅额度的汇总 | claudex | 网关没有统一的额度接口 |

## 改动时要守住的约束

- 不写使用者的用户设置；对使用者 Claude 配置目录的写入只有“将视图目录里不是链接的条目并入其中”一种，并且不覆盖已有的内容。
- key 不进入命令行参数、日志、错误信息、启动设置、会话记录与缓存；涉及 key 的测试断言这一点。
- 网关配置以临时文件加改名写入，是否重写按输入的摘要判定，不比较文件的内容。
- 推理档位的换算只经 `effort.resolve`。
- 测试不联网、不读写真实的根目录与 Claude 配置、不运行真实的 `claude`。
