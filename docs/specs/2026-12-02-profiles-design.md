# claudex 的 profile：设计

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
