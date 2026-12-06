# claudex 迭代状态

本文件记载 claudex 的当前状态、已知问题与路线图。

## 当前状态

- 运行环境：uv 项目，语法按 Python 3.12，开发与测试使用 3.14；开发环境的同步命令是 `uv sync --locked --group dev --python 3.14`；日常运行按 git tag 安装为 uv tool。运行时需要 `PATH` 上的 `claude`、使用者已有的 Claude 配置目录，以及经 `claudex gateway install` 安装的 CLIProxyAPI v8（README 第 2、3 节）。
- 来源：`codex`、`antigravity`、`openrouter`、`openai`、`anthropic` 五种类型，写法见 README 第 5 节。
- 模型：只使用输入上限不少于 900000 token 的模型，取值与预留的长度见 README 第 5.3 节；预留的长度取自 Claude Code 2.1.337 的实测，读数在项目档案“Claude Code 在专用启动设置与视图目录下的行为”§4。
- 命令：README 第 9 节所列命令全部可用。
- 验证：测试全部离线，网关、`claude` 与外部接口都由假程序或假服务代替，没有按环境跳过的用例；lint、格式与类型检查都是零诊断，命令见 `AGENTS.md` 的“怎样运行与验证”一节。

## 已知问题

| 问题 | 影响 | 优先级 |
| --- | --- | --- |
| 订阅来源的模型写 `efforts = []` 时，网关配置里没有这个模型，档位照常发给上游 | 不接受档位的订阅模型可能拒收请求；状态栏对这类模型显示原来的档位并加问号（README 第 7 节） | 低 |
| Codex 逐模型额度信号的重置时刻按响应头 `X-Codex-*-Reset-After-Seconds` 与记下的时刻推算，这个字段名没有实测；取不到时 `claudex quota` 不显示重置时刻 | 只缺这类信号的重置时刻，其余读数不受影响 | 低 |

## 路线图

- 费用的核对：期望的结果是确认状态栏的费用只随主对话的响应增加；完成的判据是在真实会话里读到状态栏输入的 `model.id` 是否带 `[1m]` 一类的后缀，以及一次带 subagent 的会话里 subagent 的响应会不会使费用重复增加、相邻两次响应的用量恰好相同时会不会少记一次，读数写入 `docs/surveys/` 下对应的档案，与设计不符的项各新增一条已知问题。
- 跟进 CLIProxyAPI 对服务端审查的支持：期望的结果是 auto 模式在 claudex 的会话里继续自动审查需要检查的动作。Claude Code 经网关时回落到客户端的分类器请求，并已预告将移除这一回落，移除之后需要检查的动作逐个询问或被拒绝；继续自动审查需要网关实现 Claude Code 文档 auto-mode-classifier-billing 一页所说的接口。完成的判据是 CLIProxyAPI 发布支持这一接口的版本之后，在 claudex 的会话里以 auto 模式做一次需要检查的动作，不再弹出“isn't eligible”的通知、动作经审查执行；待定的是这一支持出现在哪个版本，以及 claudex 生成的配置是否要随之增加键。
- 会话中途切换 profile：期望的结果是在一个会话里不重启就能把四个级别整体换到另一个 profile；完成的判据是切换之后，下一次请求里主会话与按级别请求的 subagent 都落到新 profile 写明的模型上（从网关的请求记录可以核对），同一时刻别的 claudex 会话不受影响，`/model` 的列表随之改变；待定的是切换的入口（会话里的命令还是状态栏的交互）与 Claude Code 能否在会话中途重读四个级别的环境变量。
- 会话里切换 Fast：期望的结果是，会话里可以使用 Claude Code 自己的 `/fast`，打开或关闭 Codex 来源的 Fast 档，不必在启动时决定；完成的判据是会话里打开 `/fast` 之后，落到 Codex 来源的请求带上 Fast 的服务档（从网关的请求记录可以核对），关上之后不带上，状态栏的 Fast 标记随之变化；待定的是 Claude Code 对网关模型显示并放行 `/fast` 的条件（`behavesAs`、跳过检查的环境变量）、请求里表示 Fast 的字段，以及网关规则怎样据此改写，这几项要先以本地的假网关实验查清。这一项完成之前，Fast 由启动选项 `--fast` 对整个会话打开。
