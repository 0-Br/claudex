# claudex 迭代状态

claudex 当前状态的快照与展望。

## 当前状态

- 运行环境：uv 项目，语法按 Python 3.12，开发与测试用 3.14；开发环境 `uv sync --locked --group dev --python 3.14`；日常运行按 git tag 安装为 uv tool。运行时需要 `PATH` 上的 `claude`、使用者已有的 Claude 配置目录，以及经 `claudex gateway install` 安装的 CLIProxyAPI v8（README 第 2、3 节）。
- 来源：`codex`、`antigravity`、`openrouter`、`openai`、`anthropic` 五种类型，写法见 README 第 5 节。
- 命令：README 第 9 节所列命令全部可用。
- 验证：测试全部离线，网关、`claude` 与外部接口都由假程序或假服务代替，没有按环境跳过的用例；lint、格式与类型检查都是零诊断，命令见 `AGENTS.md` 的“怎样运行与验证”一节。

## 已知问题

| 问题 | 影响 | 优先级 |
| --- | --- | --- |
| 订阅来源的模型写 `efforts = []` 时，网关配置里没有这个模型，档位照常发给上游 | 不接受档位的订阅模型可能拒收请求；状态栏对这类模型显示原来的档位并加问号（README 第 7 节） | 低 |
| Codex 图像额度信号的重置时刻没有实测的字段名，取不到时 `claudex quota` 不显示它 | 只缺图像额度的重置时刻，其余读数不受影响 | 低 |

## 路线图

- 真实环境的核对：要的结果是设计 §18 第 2 至 7 条在真实的网关与会话里逐条有了读数（`/model` 的回车写到哪里、状态栏输入里 `model.id` 的后缀、带 subagent 的会话里费用是否只随主对话增加、订阅来源上档位的夹法与 Fast 的效果、Antigravity 的额度能否按组显示）；完成的判据是每一条的读数写进 `docs/surveys/` 下对应的档案，与设计不符的项各开一条已知问题。
- `claudex usage`：要的结果是按会话与来源汇总费用；完成的判据是一条命令列出最近若干会话各来源的费用合计；待定的是汇总的数据从哪里取（状态栏的结算状态只覆盖主对话）。
