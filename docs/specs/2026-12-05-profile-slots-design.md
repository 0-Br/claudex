# claudex 0.4：profile 的五个位置与模型的参考信息

- 日期：2026-12-05。
- 说明：claudex 0.3 的“模型带级别、profile 按级别自动取默认”改为 profile 直接写明五个位置，另加记住主模型、参考单价与分数，发布 0.4.0；取代 `docs/specs/2026-12-02-profiles-design.md` 的 profile 设计，其余沿用 `docs/specs/2026-12-01-rewrite-design.md`。
- 范围外：网关配置的生成规则、额度的读取、推理档位的换算规则、视图目录的链接与并入；OpenRouter 的逐次真实扣费；直接调用 Artificial Analysis 的接口；会话中途整套切换四个级别。

## 1. 设计

### 1.1 目标

0.3 让模型带级别，profile 按级别自动选默认。使用之后的结论是：级别是 Claude Code 的位置，不是模型的属性；同一个模型在不同的 profile 里可以放不同的位置，也可以同时占几个位置。0.4 因此让 profile 直接写出每个位置放哪个模型，去掉自动选择、借用与成员；`/model` 只列出使用者点名要看的模型；主模型与推理强度像 Claude Code 自己那样被记住；每个模型带上 OpenRouter 目录给出的参考单价与 Artificial Analysis 的智能指数。

### 1.2 配置

```toml
default_profile = "a"              # 有两个以上 profile 时必填

[sources.sub]
type = "codex"

[sources.or]
type = "openrouter"
models = ["vendor/model-c"]

[models."sub/model-a"]
catalog = "vendor/model-a"         # 对应 OpenRouter 目录的条目：参考单价与分数都取自它

[profiles.a]
main   = "sub/model-a"             # 主会话的起点
fable  = "sub/model-a"
opus   = "sub/model-b"
sonnet = "sub/model-b"             # 一个模型可以占几个位置
haiku  = "or/vendor/model-c"
menu   = ["sub", "or/vendor/model-c"]   # 可选：/model 里另外可见的来源或模型
```

1. `[profiles.<名>]` 只接受 `main`、`fable`、`opus`、`sonnet`、`haiku`、`menu` 六个键。前五个必填，每个是一个模型引用（`<来源名>/<上游 id>`），指向配置里已有的来源；同一个模型可以出现在几个键里。
2. `menu` 可选，是一个非空的列表，每一项是来源名或模型引用：含 `/` 的是模型引用，不含的是来源名。来源名表示这个来源在清单里的全部模型。同一个模型经几项出现时只算一次。
3. 在读配置时就能判定的错误，一律在任何网络请求之前报错，写明 profile 与键：缺键；不认识的键；引用的来源不存在；引用指向一个来源已经排除的模型，即通用来源的 `models` 里没有这个上游 id，或者订阅来源写了 `models` 而其中没有它，或者被 `exclude` 匹配。
4. `[models."<引用>"]` 只接受 `context`、`efforts`、`name`、`catalog`、`input`、`behaves_as`。下面这些旧写法各有专门的报错，写明 0.4 的写法：模型条目里的 `tier`（删去，级别写在 profile 里）与 `price`（改名 `catalog`）；profile 里的 `sources`、`models`（改为 `menu` 与五个位置）；profile 的 `main` 写成级别名（0.4 起写模型引用）；更早版本的顶层 `tiers` 与模型键 `openrouter`（直接指向 0.4 的写法）。`main` 保留键名而改变了取值的含义，原因见 `docs/decisions.md` 2026-12-05 的条目。
5. 级别只存在于 profile 里。配置的其余部分、诊断与 `/model` 都不再有“模型的级别”“借用”“成员”“定不出的默认”这些概念。

### 1.3 启动时这一次用哪些模型

- 四个级别采用所选 profile 的四个键，可以被 `--fable` 等启动选项替换，`--all` 一次替换四个级别与主模型。
- 主模型按次序采用第一个给出的值：`--model` 或 `--all`；这个 profile 记住的主模型（1.5），前提是它此刻可用；这个 profile 的 `main`。`--model` 接受级别名（采用这一次所给位置上的模型）或模型引用。
- 启动选项给出的模型可以是清单里的任何模型，不受 `menu` 的限制。
- 这一次用到的模型（主模型与四个级别）有一个不可用，即所在的通用来源缺少 key、或者不在清单里，就中止启动，写明是哪个模型、出自哪个 profile 的哪个键或哪个启动选项；不替换、不回退。记住的主模型是唯一的例外，具体情形见 1.5。
- 主模型以具体的网关 id 写入启动设置的 `model` 与 `ANTHROPIC_DEFAULT_MODEL`，不再写级别名。

### 1.4 `/model`

`/model` 只列出下面这些行，依次为：主模型；fable、opus、sonnet、haiku 四个位置的模型；`menu` 各项按书写的次序，来源展开成它在清单里的模型、按清单的次序。同一个模型只出现一次，说明里写出它这一次担任的全部角色（“主模型”“opus 级”“这一次的 opus 级”等）、来源与来源类型，有分数时写“AA <智能指数>”；四个级别的说明同样写进 `ANTHROPIC_DEFAULT_<级别>_MODEL_DESCRIPTION`。`menu` 里此刻不在清单的模型不列出，由 `claudex doctor` 报出。

### 1.5 记住主模型与推理强度

Claude Code 在会话里按回车保存 `/model` 的选择时，将 `model` 写入它的用户设置；保存 `/effort` 的档位时，将档位写入用户设置 `modelSettings` 里当时主模型的 id 之下；`/model` 里按 `s` 不写（交互实验，见项目调研档案“Claude Code 在专用启动设置与视图目录下的行为”§6）。claudex 会话的用户设置是视图目录里的那一份（README 第 8 节），所以这些保存只落在 claudex 一侧。

**主模型**

- 读出与记录：每次启动时，在确定这一次的主模型之前，claudex 在视图目录的锁之下读出视图用户设置里的 `model`，并在同一次锁之内完成归属与记录。随后的视图同步本来就按底稿重写用户设置、不带 `model`，所以每一次保存只被读出一次。
- 换成模型引用：通用来源的网关 id 带来源名前缀，直接换；订阅来源的网关 id 就是上游 id，几个订阅来源可能都“可以有”同一个 id，所以按网关模型定义的缓存（其中每个模型带所属的通道）只取确实出现在其通道里的订阅来源；缓存里没有这个 id 时换不出引用，按归属不到处理。`menu` 列出的订阅来源是否含有一个 id，按同一份缓存判断。这一步在网络请求之前，只用缓存。
- 归属：读出的值换成模型引用之后，恰好只有一个 profile 的五个位置或 `menu` 含有它，就记在那个 profile 名下；有几个 profile 含有它，或者一个都没有，就不记录，启动时提示一行，写明这个模型与原因。记录存放在状态目录的 `profiles.json`，每个 profile 一条，写明记住的模型引用与记下时配置里的 `main`。这样，刚保存的选择在紧接着的下一次启动就生效。
- 保存值的其他形态有三种。
  - 直接输入 `/model <级别名>` 时写入的是级别名（例如 `opus`），它只说明“那一场会话的某个位置”，不对应任何一个模型；claudex 不记录，启动时提示一行，请在菜单里选择具体的模型。
  - 在菜单里选择 Default 一行时 Claude Code 删去 `model` 键，与“没有保存”无从区分；claudex 不改动已有的记录，要回到起点就使用 `claudex profile reset`。
  - 输入一个网关不认识的 id 时，Claude Code 先向网关验证，验证失败不写入；网关认识而不属于任何 profile 的 id，按上面的归属规则不记录。
- 使用：记住的主模型此刻不可用（所在来源缺 key、不在清单里，或者已经不在这个 profile 的五个位置与 `menu` 里），这一次从 `main` 开始，提示一行；记录保留，模型恢复之后下一次照常使用。判断在等待清单之前完成，不为记住的主模型等待网关。
- 配置里这个 profile 的 `main` 与记录里的不同（使用者改了起点），删去记录并提示一行。
- 每次启动打印一行，写明这一次的 profile、主模型及其来由（启动选项、上次保存或 `main`），以及视图用户设置里为这个主模型保存过的推理强度（没有时写“缺省”）。
- `claudex profile reset <名>` 删去一个 profile 的记录（配置里已经没有这个 profile、但留有记录时同样可以删除）；`claudex profile reset --all` 删去全部记录。reset 在视图目录的锁之下进行，并同时处理视图用户设置里还没有读出的保存：这个保存归属到被重置的 profile（`--all` 时不论归属）就从视图用户设置里去掉，使“回到起点”在下一次启动时成立。`claudex models` 显示所选 profile 记住的主模型，`claudex doctor` 显示全部 profile 的，并报出配置里已经删去、只剩记录的 profile。
- 记录文件的一切写入（记下、删去、reset）都在视图目录的锁之内。启动时的视图同步在重写用户设置之前，同样在锁内把此刻视图里还没有读出的保存按上面的规则记下，所以一次启动读出之后、同步之前另一场会话保存的选择不会丢失（只影响下一次启动）。
- `profiles.json` 读不出时（损坏、格式不对），不中止启动：这一次从 `main` 开始，提示一行，写明文件的位置与删去它的办法；`claudex models` 同样只提示。
- 已知的限制：两场会话在下一次启动之前先后保存，只有最后一次保存留下，与 Claude Code 自己只有一个 `model` 键相同；几个 profile 共用的模型不能靠回车记住，要使用 `--model` 或修改 `main`。

**推理强度**

- 视图用户设置里 `modelSettings` 的改动按 claudex 一侧的改动保留，不再被丢弃。于是每个网关模型各记各的档位，与 Claude Code 按模型保存的语义相同；同一个模型在几个 profile 里共用它的档位。
- `modelSettings` 按条目（模型名）求差异与判断冲突：使用者的主设置整块新增或删去 `modelSettings` 时，只有同一个模型名的条目两边都改过才算冲突，claudex 一侧其余条目照常保留。
- 带 `behaves_as` 的模型同样按网关 id 保存档位，不落在所写 Claude 型号的条目上，所以不会与使用者原生给这个 Claude 型号保存的档位相混。
- 从没保存过档位的模型按 Claude Code 的缺省发送：不带 `behaves_as` 的是 `high`，带 `behaves_as` 的采用所写 Claude 型号的缺省。
- 已知的限制：claudex 在启动设置里为每个模型写的 `autoCompactWindow` 位于更高一层，会话里 `/autocompact` 的保存对这个模型不起作用；`claude.extra.json` 里为某个网关 id 写的 `effortLevel` 同样压过会话里保存的档位。推理强度不另设 claudex 的记录，`claudex profile reset` 不清除档位；要清除，按 README 第 8 节删去视图目录里的用户设置，这同时放弃 claudex 一侧的其余改动（例如权限规则）。

### 1.6 参考单价与分数

- 每个模型对应 OpenRouter 目录里的一个条目：配置里写了 `catalog` 就取它；`openrouter` 类来源的模型采用上游 id 去掉 `:` 之后的变体后缀；其余来源的模型不写 `catalog` 就没有条目，不显示费用与分数。claudex 不设来源一级的对应规则。
- 状态栏的费用一律按这个条目的单价折算，一律标“≈”（包括 `openrouter` 类来源）；没有条目的模型不显示费用。
- 分数采用这个条目的 `benchmarks.artificial_analysis.intelligence_index`（OpenRouter 转载的 Artificial Analysis 智能指数），一个模型只有一个值，不分推理档位；目录里没有就不显示。分数随目录一起缓存 24 小时；缓存文件带上分数之后，旧格式（没有分数字段）的缓存当作过期，在线取不到时仍然可以使用、只是没有分数。显示在 `/model` 的说明与 `claudex models` 里，状态栏不显示。

### 1.7 诊断

- profile 一节：逐个 profile 列出五个位置与 `menu`，标出不在清单里的模型、记住的主模型，以及配置里已经删去、只剩记录的 profile。
- key 一节：来源的 key 有问题时，被某个 profile 的五个位置用到记为问题，只被 `menu` 用到记为提醒；另外报出配置目录里没有对应来源的 key 文件。
- 凭据：经网关管理接口的凭据清单（`provider` 字段）报出没有对应类型订阅来源的凭据；网关没有运行时写“没有核对”。诊断只报告这些凭据，不删除。
- 视图一节照旧列出 claudex 一侧的设置改动；保存过档位的模型各成一条，属于正常的情形。

### 1.8 兼容

0.x 不承诺兼容。0.4 不能读取 0.3 的配置：1.2 第 4 条列出的旧写法都报错并写明新的写法，README 的升级一节给出从 0.3、0.2、0.1 改到 0.4 的步骤，并写明重装与改写配置要在同一步完成（重装之后、改写之前，任何命令都在读配置时报错，状态栏的额度停在旧缓存）。其余变化：

- `[profiles]` 的 `main` 改为必填的模型引用，含义从“级别名”变为“模型”。
- `claudex models --json`：每个模型都去掉 `tier`、`defaults`、`borrowed`，新增 `roles`（在所选 profile 里担任的位置）、`menu`（是否因 `menu` 可见）与 `aa_intelligence`；顶层去掉 `unresolved`，新增 `remembered_main`。`claudex models` 的文本输出随之改版。
- 状态栏的 `slots.cost_prefix` 对 `openrouter` 类模型由空变为“≈”。
- OpenRouter 目录的缓存格式加入分数，旧缓存当作过期。
- 0.3 会话存放在视图用户设置里的 `model` 与网关模型的档位，第一次以 0.4 启动时按 1.5 读入。

版本号升到 0.4.0。
