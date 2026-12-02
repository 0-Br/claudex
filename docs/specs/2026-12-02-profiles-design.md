# claudex 的 profile：设计与执行计划

- 日期：2026-12-02。
- 说明：claudex 0.2 的四档表改为“模型带级别、profile 是一组模型、四个级别各有默认”的设计，发布 0.3.0；以 `docs/specs/2026-12-01-rewrite-design.md` 为底，只写改变的部分。
- 范围外：会话中途切换 profile（记进 `docs/iteration.md` 的路线图）；状态栏的显示、会话记录与 `slots` 的格式；网关配置的内容；推理档位的换算；视图目录。

## 1. 设计

### 1.0 名词

Claude Code 按 `fable`、`opus`、`sonnet`、`haiku` 四个名字请求模型，本设计把这四个名字称为“级别”，例如“opus 级”“四个级别”。“档位”只指推理强度（`low` 到 `max`），两者不混用。0.2 的文字里把前者写作“档”“四档”，0.3 一律改为“级别”，配置键照旧写作 `tier`。

### 1.1 配置

```toml
default_profile = "daily"        # 有两个以上 profile 时必填；只有一个时可以省略

[models."sub/model-a"]
tier = "fable"                   # 模型的级别：fable、opus、sonnet、haiku 之一，可选
[models."sub/model-b"]
tier = "opus"
[models."or/vendor/model-d"]
tier = "fable"
[models."plan/model-e"]
tier = "sonnet"
[models."or/vendor/model-c"]
tier = "haiku"

[profiles.daily]                 # profile 名取 [a-z0-9-]+
models = ["or/vendor/model-d", "sub/model-b", "plan/model-e", "or/vendor/model-c"]

[profiles.sub]
sources = ["sub"]                # 成员：这个来源的全部模型
main = "opus"                    # 主会话从哪一个级别的默认起步，缺省 fable
sonnet = "plan/model-e"          # 成员里没有 sonnet 级的模型，写明用哪个
haiku = "or/vendor/model-c"
```

示例里 `daily` 的四个级别都由成员自动取得（每个级别恰好一个）；`sub` 的 fable、opus 由来源 `sub` 里标了级别的两个模型取得，sonnet、haiku 写明。

规则：

1. `[models."<引用>"]` 新增可选的 `tier`，即模型的级别。级别是模型的全局属性，只写在配置里；claudex 不按模型名推断级别。没有级别的模型照常进清单，可以在 `/model` 里选，不能成为任何 profile 某个级别的默认（1.2）；启动选项可以临时把它放进某个级别（1.3），因为那是使用者在命令行上明写的一次性替换。
2. `[profiles.<名>]` 的键：`sources`（来源名的列表）、`models`（模型引用的列表）、`main`（级别名，缺省 `fable`）、`fable`、`opus`、`sonnet`、`haiku`（模型引用，这个级别写明的默认）。成员是三者的并集：`sources` 所列来源的模型、`models` 所列的模型、四个级别写明的默认。
3. 至少要有一个 profile；只有一个时它就是默认，有两个以上时必须写 `default_profile`，取值必须是已有的 profile 名。
4. `[tiers]` 去掉：配置里出现 `[tiers]` 时报错，写明改为 `[profiles.<名>]`（四个级别的键与 `main` 原样搬进去）并给模型写 `tier`。`profiles` 与 `default_profile` 在 0.2 里是报错的旧键，0.3 重新启用，含义与 0.1 相同。0.1 的 profile 与新写法同形，0.1 配置靠已有的旧键报错（来源里以表写出的模型条目、`mcp_deny`、`compact_window_factor` 等）；只用字符串列表与四个级别的键写成的 0.1 配置会在 1.2 报“写明的默认没有级别”，这条报错另附一句“0.3 起级别写在 `[models]` 的 `tier` 里，见 README 的升级一节”。
5. 结构的校验在任何网络请求之前完成，结构错误对任何 profile 都拦下启动：键与取值的类型、引用指向已有的来源、`sources` 里的来源名已有、`main` 与 `tier` 是级别名、`default_profile` 已有、profile 的三种成员写法都为空。1.2 的判定不属于结构校验：所选的 profile 定不出默认时拦下这一次启动，其余 profile 定不出时只由 `claudex doctor` 报告。

### 1.2 各级别的默认

各级别的默认只依据配置确定，在取得清单之前完成；网关此刻给出哪些模型不改变结果。对所选 profile 的每个级别：

1. profile 写明了这个级别：取写明的模型。这个模型必须带级别，否则报错；它的级别与这个级别不同时算“借用”，照常运行，`claudex doctor` 以 info 标出，`claudex models` 也标出。
2. profile 没写这个级别：候选是成员里、在 `[models]` 中把 `tier` 写成这个级别的模型。成员按配置判定：引用在 `models` 里，或者来源在 `sources` 里并且通过这个来源的 `models` 与 `exclude` 的选择。候选恰好一个时取它；一个也没有时报错，写明“成员里没有标为这个级别的模型，写明用哪个”；有几个时报错，列出候选并写明“写明用哪一个”。claudex 不替使用者挑。
3. 主模型取 `main` 那个级别的默认。

默认确定之后，取得清单，核对这一次用到的模型在清单里（1.4），刚改写过网关配置时的轮询照旧以这些模型为等待对象。

### 1.3 启动选项

- 新增 `--profile <名>`：这一次用这个 profile；不写时用默认的 profile。名字不存在是用法错误，退出码 2，列出已有的 profile 名。
- `--model <级别名或引用>`、`--fable` 等四个、`--all` 照旧。被启动选项替换的级别不按 1.2 确定默认；带 `--all` 时四个级别与主模型都由 `--all` 决定，不确定任何默认。所以一个 profile 缺了某个级别时，用 `--<级别>` 临时替换就能启动。
- `--profile` 可以与 `--all` 同用：profile 决定 `/model` 里先列哪些成员，`--all` 决定四个级别与主模型；只写 `--all` 时，`/model` 按默认的 profile 分组。key 的检查只看这一次实际用到的模型（1.4），所以只写 `--all` 时不检查默认 profile 其余成员的来源。
- 启动选项给出的模型不要求有级别，也不要求是 profile 的成员。

### 1.4 严格的范围

- 中止启动：所选 profile 有一个级别按 1.2 定不出默认（被启动选项替换的级别不算）；这一次的四个级别、主模型或启动选项给出的模型不在清单里（照旧列出相近的模型与临时替换的写法）；这一次的四个级别、主模型与启动选项给出的模型所在的通用来源缺少 key，或者 key 的权限、格式不对。
- 不中止，由 `claudex doctor` 报告：其他 profile 的问题；profile 里不当默认的成员所在来源的 key 问题；清单里没有级别的模型；借用。
- 网关配置的生成与所选的 profile 无关：key 的权限或格式不对的来源一律略去并记进略去的清单，“用到就中止”只由启动按上一条核对。

### 1.5 `/model`、命令与诊断

- `/model` 只列清单里的模型；成员不在清单里时不列出，只有它是这一次用到的模型时才按 1.4 中止。次序：主模型；四个级别的默认；所选 profile 的其余成员，按 fable、opus、sonnet、haiku、无级别分组；其余模型按来源。每一行写明来源、来源类型、模型的级别，以及它是哪个级别的默认、是不是主模型。
- `claudex models`：每个模型多一列级别；标出默认 profile 四个级别的默认与借用；默认 profile 有一个级别定不出时，那个级别标为“定不出”并写明原因；带 `--profile <名>` 时改为标出那个 profile 的。
- `claudex doctor`：“四档”一节改为“profile”，逐个 profile 按 1.2 核对四个级别的默认并核对这些默认在不在清单里，定不出或不在清单里记 fail，借用记 info，这些都不影响启动；另列清单里没有级别的模型（info）。
- `claudex help` 的启动选项一节与补全脚本补上 `--profile`，补全在 `--profile` 之后给出配置里的 profile 名。
- 面向使用者的文字（报错、提示、`help`、`models`、`doctor`、`/model` 的说明、README、起步配置的注释）照 1.0 把“档”“四档”改为“级别”“四个级别”。

### 1.6 版本与兼容

不兼容：0.2.0 的 `[tiers]` 报错，升 0.3.0。附注 tag 的“兼容”一节写明两步：把 `[tiers]` 改写成一个 profile（四个级别的键与 `main` 原样搬进去）；然后给这四个模型在 `[models."<引用>"]` 里各写 `tier`（模型的级别与所在的键不同时算借用，照常运行）；之后要改由成员自动取得默认，先用 `sources` 或 `models` 列出成员，再删去写明的键。`claudex models --json` 每个模型的 `tiers` 改名为 `defaults`，新增 `tier`、`borrowed`，顶层新增 `profile` 与 `unresolved`。启动设置、会话记录、网关配置与状态栏的输入格式不变。

## 2. 执行计划

- 目标：按第 1 节在 claudex 里实现 profile，发布 0.3.0。
- 方法概述：配置层加 `tier`、`[profiles]` 与 `default_profile`，去掉 `[tiers]`；启动在取清单之前按 1.2 从配置定出各级别的默认（只对没有被替换的级别），之后的核对、轮询与 key 检查沿用现行的做法，范围按 1.4；网关配置的生成去掉“用到的来源”一支；命令、诊断、补全与文档随之改，面向使用者的文字按 1.0 换名词。
- Spec：本文件第 1 节；未改动的部分以 `docs/specs/2026-12-01-rewrite-design.md` 为准。
- 范围外：见头部。
- 分支：`feat-profiles`（claudex 的 worktree）。
- 批次：1。
- 两栏：照默认的划分。

### Global Constraints

- 级别名只有 `fable`、`opus`、`sonnet`、`haiku`；没有级别的模型不能成为 profile 的默认；claudex 不推断级别（1.1 规则 1，1.2）。
- 各级别的默认只依据配置确定，在取清单之前完成；定不出时报错，不替使用者挑（1.2）。
- 结构错误在任何网络请求之前报出；所选 profile 之外的问题不拦启动（1.1 规则 5，1.4）。
- 中止的范围只到这一次的四个级别、主模型与启动选项给出的模型（1.4）。
- 网关配置的内容与所选的 profile 无关（1.4 第 3 条）。
- “级别”与“档位”分开使用（1.0）。
- 命令行照旧严格：不认识的参数一律报错，交给 `claude` 的参数只在 `--` 之后（原设计 §8.1）。
- 源码与测试里不出现具体的模型名；测试全部离线（`AGENTS.md`“本项目特有的约定”）。
- 本批的改动作为一个提交（T1 至 T4 互相依赖，分开时中间状态不能运行）；“发布 0.3.0”是合并之后在主分支上的另一个提交，不在本批。

### 文件结构

| 文件 | 动作 | 职责与改法 | 消费者 |
| --- | --- | --- | --- |
| `src/claudex/config.py` | 修改 | `ModelOverride` 加 `tier`；`Tiers` 换成 `Profile`（`name`、`sources`、`models`、`main`、各级别写明的默认）；`Config` 去掉 `tiers`，加 `profiles` 与 `default_profile`；`[tiers]` 的报错；`OLD_TOP_KEYS` 去掉 `profiles`、`default_profile`；按 1.2 从配置确定默认的函数（结果或者是各级别的引用，或者是逐个级别的原因） | `launch.py`、`doctor.py`、`cli.py`、`tests/test_config.py` |
| `src/claudex/launch.py` | 修改 | `resolve_selection` 加 profile 名参数，按 1.3 只对没有被替换的级别调用 1.2 的函数；`_picker` 的次序与行的说明；`_used_refs` 照旧含主模型、四个级别与启动选项给出的模型 | `cli.py`、`tests/test_launch.py` |
| `src/claudex/gateway/render.py` | 修改 | `_generated` 去掉 `used`：key 的权限或格式不对的来源一律略去并记进略去的清单；签名不变，`process`、`probe`、`cli`、`doctor` 的调用方不改 | `tests/test_gateway_render.py` |
| `src/claudex/cli.py` | 修改 | `LAUNCH_OPTIONS` 加 `--profile`，解析时校验名字；`_help` 的启动选项文本；`models` 加级别列、“定不出”的标注与 `--profile` | `tests/test_cli.py`、补全脚本 |
| `src/claudex/doctor.py` | 修改 | “四档”一节改为“profile”（1.5）；列出无级别的模型；`_used_sources` 改为全部 profile 的默认与成员所在来源的并集，只用于报告 | `tests/test_doctor.py` |
| 其余带“档”字样的面向使用者的文字 | 修改 | 按 1.0 换名词，推理档位的说法不动 | 对应的测试 |
| `src/claudex/templates/claudex.toml`、`examples/claudex.toml` | 修改 | 换成 profile 的写法与注释，两份逐字相同，能通过 1.1 与 1.2 | `tests/test_templates.py` |
| `src/claudex/templates/completion.bash` | 修改 | 补 `--profile` 与 profile 名 | shellcheck、shfmt |
| `tests/` 下受影响的测试与夹具 | 修改 | 夹具里的 `[tiers]` 改为 profile；`tests/test_config.py` 第 196 至 197 行以 `[profiles.x]` 当作旧写法的用例改为新含义；新增 1.1 至 1.5 各条的用例 | 全量测试 |
| `README.md` | 修改 | 英文简介，第 1、4、5、6、7、9、10、14 节；第 14 节加“从 0.2 升级”，并把“从 0.1 升级”一表里讲 `[tiers]` 与“`--profile` 去掉”的两行改为 0.3 的说法 | 读者 |
| `docs/architecture.md` | 修改 | 第 19、32 行与配置、启动次序里四档的描述，名词按 1.0 | 维护者 |
| `docs/decisions.md` | 修改 | 追加“恢复 profile，级别标在模型上”，写明推翻 0.2 条目里“配置里没有 profile”的选择，写出本文件的入口 | 维护者 |
| `docs/iteration.md` | 修改 | 路线图加“会话中途切换 profile”，判据“不重启就能把四个级别整体换到另一个 profile” | 维护者 |
| `docs/specs/2026-12-02-profiles-design.md` | 新建 | 本文件 | decisions 的入口 |

### 批次依赖图

| 批次 | 内容 | 依赖 | 改动面 | 可并行性 |
| --- | --- | --- | --- | --- |
| P1 | T1 至 T5 | 无 | 上表全部 | 单批 |

一批完成：配置、启动、命令与文档互相依赖，分开提交之间的中间状态不能运行；回退以这一批为单位。

### 任务

- [ ] **T1 配置**：修改 `src/claudex/config.py`、两份起步配置与 `tests/test_config.py`，按 1.1 与 1.2。Interfaces：Produces=`Profile`（`name: str`、`sources: tuple[str, ...]`、`models: tuple[str, ...]`、`main: Tier`、`defaults: Mapping[Tier, str]`），`Config.profiles: Mapping[str, Profile]`、`Config.default_profile: str`、`ModelOverride.tier: Tier | None`，以及按 1.2 确定一个 profile 各级别默认的函数（输入配置、profile 名与不需要确定的级别，输出各级别的引用或者定不出的原因）。验证：用例覆盖 1.1 规则 1 至 5（含 `[tiers]` 的报错写明新写法、`OLD_TOP_KEYS` 的改动）与 1.2 第 1、2 条的每一种结果（写明、借用、写明的默认没有级别、恰好一个、零个、几个、来源的 `exclude` 过滤候选）；起步配置能解析并能按 1.2 定出默认，两份逐字相同。
- [ ] **T2 启动与网关配置**：修改 `src/claudex/launch.py`、`src/claudex/gateway/render.py` 与对应测试，按 1.3、1.4、1.5 第 1 条。Interfaces：Consumes=T1。验证：先写失败的用例：所选 profile 定不出默认时中止、其余 profile 定不出时不中止；被 `--<级别>` 替换的级别不要求默认；`--all` 时不确定任何默认，`--all` 与 `--profile` 同用可以启动；启动选项给出的没有级别的模型可以用；`--model <级别名>` 取所选 profile 那个级别的默认；key 的中止范围按 1.4（成员所在来源的 key 问题不中止，启动选项给出的模型所在来源的 key 问题中止）；网关配置的内容与所选 profile 无关、key 有问题的来源记进略去的清单；刚改写配置时的轮询以这一次用到的模型为等待对象；`/model` 的次序与不在清单里的成员不列出。改完全部通过。
- [ ] **T3 命令与诊断**：修改 `src/claudex/cli.py`、`src/claudex/doctor.py`、`src/claudex/templates/completion.bash` 与对应测试，按 1.3、1.5。Interfaces：Consumes=T1、T2。验证：`--profile` 不存在时退出码 2 并列出 profile 名；`models` 的级别列、借用与“定不出”的标注、`--profile`；`doctor` 的 profile 一节（定不出与不在清单里为 fail，借用为 info）与无级别模型；`help` 的启动选项含 `--profile`；补全在 `--profile` 之后给出 profile 名（在临时的配置目录里运行补全函数核对一次，或者写成用例）；shellcheck 与 shfmt 为零。
- [ ] **T4 文档与名词**：按文件结构一表修改 README、`docs/architecture.md`、`docs/decisions.md`、`docs/iteration.md`，源码里面向使用者的文字按 1.0 换名词，把本文件存为 `docs/specs/2026-12-02-profiles-design.md`。验证：README 里的命令与 `claudex help` 一致；在仓库里检索 `[tiers]`、`四档`、`档`（逐处判断是不是推理档位）、`four tiers`、“`--profile` 去掉”的说法，把每一处命中逐条列进执行笔记并写明处置，留下的只能是 0.2 的设计文档、decisions 的旧条目、升级一节里讲旧写法的句子与推理档位；标点扫描为零。
- [ ] **T5 全量验证**：在 worktree 根目录运行全量测试（`-rs` 无输出）、`ruff check .`、`ruff format --check .`、`basedpyright --pythonpath .venv/bin/python`、补全脚本的 shellcheck 与 shfmt，全部为零。
