# 模型来源：接口、型号与计价

本档案记载 claudex 支持的几类模型来源在外部是什么样子：各来源经什么接口接入，有哪些型号、怎样命名、上下文有多长，接受哪些推理档位、各档有没有可区分的效果，Codex 的 Fast 怎样请求、何时生效，以及各来源怎样计价、缓存保留多久、OpenRouter 怎样路由。本档案里的事实对任何使用者都成立，读数注明日期与对照的版本。各节回答下面的问题：

- §1“要点”：几类来源的现状，最重要的几处判断是什么。
- §2“来源的两类与接口的形态”：订阅来源与通用来源各经什么接口接入，几个直连的厂商接口有什么特点。
- §3“型号面、命名与上下文”：Codex、Antigravity、OpenRouter、DeepSeek 与并行智算云各有哪些型号，id 怎样命名，上下文的长度从哪里来、各处的读数是否一致。
- §4“推理档位”：“接受”一个档位是什么意思，各来源接受哪些档位，经网关时各档的输出有没有可区分的差异。
- §5“Codex 的 Fast 与其他来源的服务档”：Fast 的请求字段是什么，哪些型号支持、提速多少、何时看不出效果，Ultrafast 与 Antigravity 有没有对应的档位。
- §6“计价口径”：OpenRouter 目录的单价怎样读取、claudex 的参考费用为什么只是估算，Codex 订阅的扣量、credits 与 Fast 的倍率，DeepSeek 与并行智算云怎样计价。
- §7“OpenRouter 的路由与价格视图”：默认路由与 `:floor` 怎样选端点，实际落到哪里，两个价格视图有什么不同，哪些字段可以机器读取。
- §8“缓存保留口径”：各来源的提示缓存保留多久。
- §9“易变的读数”：各来源的单价、费率与目录的计数。

本档案不包含下面几项：

- 网关一侧的机制，即模型定义与凭据清单的应答形状、档位在网关里怎样夹紧、`requests.payload` 规则怎样匹配，以及订阅额度与余额的上游接口（Codex 的用量接口、Antigravity 的额度汇总、OpenRouter 的 credits），见调研档案“CLIProxyAPI v8：claudex 用到的配置与接口”；其中 OpenRouter 公开目录条目的字段写在它的 §9“OpenRouter 的公开模型目录”，本档案只写目录里的读数与价格。
- Claude Code 怎样对待网关的模型 id、怎样为回答预留长度，见调研档案“Claude Code 在专用启动设置与视图目录下的行为”。

先读 §1“要点”。

## 1. 要点

核对：2026-08-22

claudex 的来源分为两类：订阅来源（Codex、Antigravity）经网关的 OAuth 通道接入，型号、上下文与档位取自网关的模型定义；通用来源（OpenRouter 与任意的 OpenAI 兼容、Anthropic 兼容端点）经 key 接入，元数据取自 OpenRouter 目录或配置里的例外（§2“来源的两类与接口的形态”）。

最重要的几处判断：

1. OpenAI 模型页的规格、网关模型定义中的窗口与 Codex CLI 的默认窗口各有不同的含义。订阅通道的三次实测中，最长一次输入约 87.6 万 token。仅凭这些读数，无法确认三个受测型号经订阅通道是否达到 90 万 token 的输入门槛，也不能将部分模型页标明的 922000 token 当作订阅通道的实测上限（§3.1“Codex”）。
2. Antigravity 的模型 id 是 Google 给出的固定清单，id 里的 `-high`、`-low` 是名字的一部分，不固定思考档位；上游注册表会删去旧 id，删去之后网关里就没有这个模型（§3.2“Antigravity”）。
3. “接受”一个档位只表示上游不拒绝这个参数。经网关时，GPT-5.6 Sol 在一道排程题上 `high` 的 thinking token 只比 `low` 多约三成、区间重叠，其余后端的档位差异更明显（§4.6“经网关时各档位的实测差异”）。
4. Codex 的 Fast 是 Responses 请求顶层的 `service_tier: "priority"`，只对落到 Codex 后端的请求有效，响应里没有可见的确认信号。GPT-6.2 Sol 不在官方 2026-11-08 的 Fast 名单上，2026-12-05 的交替测速里却明显提速；Antigravity 的执行器没有服务档字段，没有对应 Fast 的档位（§5“Codex 的 Fast 与其他来源的服务档”）。
5. claudex 的参考费用按 OpenRouter 目录条目的单价折算，目录缓存只保存输入、输出、缓存读、缓存写四项单价，不采集长上下文与时段的覆盖价；订阅来源按各家的额度口径扣量，`:floor` 一类路由落到的端点单价也可能不同，所以费用只是估算（§6.1“OpenRouter 的单价与 claudex 的参考费用”）。
6. OpenRouter 的 `:floor` 在 2026-09-24 的实测里没有落到端点视图里最便宜的端点，成因未核实；顶层视图的代表价随 top provider 漂移（§7“OpenRouter 的路由与价格视图”）。
7. Codex 的 Fast 倍率取决于型号、计划和支付方式。订阅扣量与 API 标价是两种口径，不能用状态栏的参考费用推算剩余额度（§6.2“Codex：订阅扣量、credits 与 Fast”）。

## 2. 来源的两类与接口的形态

核对：2026-09-01

### 2.1 两类来源

订阅来源指 Codex 与 Antigravity：两者在网关里走 OAuth 通道，凭据由网关的登录流程写入，网关以 Codex 官方客户端或 Antigravity 客户端的身份向上游发请求。这类来源的模型 id 服从网关的目录，即网关的模型定义与 `/v1/models`；上下文与推理档位同样取自模型定义（源码，2026-12-07，claudex 0.5.1；来源 30）。网关的 Codex 与 Antigravity 型号来自 CLIProxyAPI 的模型 updater：它每 3 小时拉取上游 `router-for-me/models` 的 `models.json`，新型号不必升级网关就会出现在 `/v1/models` 与模型定义里，例如 2026-09-22 发布的 GPT-6 Sol 与 Luna 就是这样在 7.3.2 上出现的，当时模型定义里的显示名是“GPT 6.0 Sol”与“GPT 6.0 Luna”，`created` 为 2026-09-22 00:00 UTC（源码与实测，2026-09-24，CLIProxyAPI 7.3.2；来源 5、19）。

通用来源经 key 接入：OpenRouter 是 OpenAI 兼容接口、地址固定；其余厂商写自己的 OpenAI 兼容或 Anthropic 兼容地址。OpenRouter 的模型以目录的 slug 指定，目录给出上下文、档位、单价与转载的评测分数；直连厂商的接口一般不给出这些元数据，要在配置里补写（源码，2026-12-07，claudex 0.5.1；来源 30）。CLIProxyAPI 上游另有一些 provider 不在 claudex 的五种来源类型（`codex`、`antigravity`、`openrouter`、`openai`、`anthropic`）之内，例如 v7.3.4 加入的 Meta、v7.3.10 加入的 kimi.ai OAuth，要 claudex 增加来源类型才能接入（官方文档，2026-09-24；来源 20）。

同一个模型可以经几个来源接入，例如 DeepSeek V4.1 Flash 在 OpenRouter、DeepSeek 直连与并行智算云上都有，GLM 与 Kimi 的同一款在 OpenRouter 与并行智算云上都有。经哪个来源请求，决定了请求落到哪家托管、按谁的价目计费、适用谁的数据政策。

### 2.2 OpenRouter

模型 id 就是目录的 slug，可以带变体后缀：`:free` 是免费的变体，本身就是目录里的一条 slug；`:floor` 与 `:nitro` 是路由的快捷写法，不是目录条目，路由的语义见 §7.1“文档口径”。带冒号的 id 经网关时可以使用：一次以 `:floor` 写的四个级别经网关在线探测零错误、`-p` 冒烟返回成功（实测，2026-09-28；来源 27）。网关响应里的 `model` 字段返回不带后缀的规范名（实测，2026-09-24；来源 27）。

### 2.3 DeepSeek 直连

DeepSeek 提供 Anthropic 兼容端点 `https://api.deepseek.com/anthropic`。这个端点不提供模型列表，对它请求 `/v1/models` 返回 HTTP 404；主 API 的 `GET https://api.deepseek.com/models` 给出各型号的上下文、最大输出、输入模态与推理档位（实测，2026-11-08；来源 12）。

### 2.4 并行智算云与北龙超云

并行智算云的大模型 API 域名是 `llmapi.paratera.com`，即平台前端 bundle 里 `lms` 键指向的地址，`ai.paratera.com/v1` 代理到同一后端（实测，2026-09-01；来源 13）。判定这个接口是 LiteLLM Proxy 的依据是四条同向的指纹，这是指纹推断，不是平台官方的确认（实测，2026-09-01；来源 13）：

- 未鉴权的请求返回 `{"error":{"message":"Authentication Error, No api key passed in.","type":"auth_error",…}}`；
- 方法不符时返回 FastAPI 风格的 `{"detail":"Method Not Allowed"}`；
- 不存在的路径返回 `{"detail":"Not Found"}`，作阴性对照；
- 一整套 LiteLLM 管理端点的路由都存在，只是被禁用。

前三条在 2026-11-08 重测，状态码依次是 401、405、404，响应体与上面相同；第四条没有重测（实测，2026-11-08；来源 13）。

`/v1/chat/completions` 与 `/v1/messages` 并存，共用同一鉴权层，两条协议各发送一次带工具声明的请求，都成功：OpenAI 路径返回正确的 `tool_calls`，流式同样正确；Anthropic 路径直接返回 `thinking`、`text`、`tool_use` 三种内容块（实测，2026-09-01；来源 13）。两条路径控制推理档位的方式不同，OpenAI 路径更可预测，见 §4.5“并行智算云”。

平台的 `/v1/models` 与模型广场可能不同步，新上架的模型可能暂时不在接口清单里。一次探测中，上游因模型访问受限返回 403 `team_model_access_denied`，网关随后进入冷却。冷却期间再次探测得到 503，冷却结束后带工具定义的请求返回 200，`/v1/models` 也列出了该模型（实测，2026 年 9 月；来源 13）。因此，仅凭冷却期间的 503 无法判断上游是否仍拒绝访问。

北龙超云的接口 `llmapi.blsc.cn` 与并行智算云是同一套服务、不同的运营主体：两个域名指向同一组服务器，不带 key 的 `/v1/models` 应答一字不差（401、LiteLLM 的错误格式），TLS 证书分属两个主体（实测，2026-12-05；来源 13）。公开资料写北龙超云由中科北龙、长城伟业与并行科技共同发起，是北京超算的运营主体（转述，2026-12-05；来源 13）。所以北龙超云的接口特点按并行智算云的读数理解，两边的 key 与账户分开。

## 3. 型号面、命名与上下文

核对：2026-08-22

本节的现状读数大多取自 2026-11-08 与 2026-12-03；最早的是 2026-08-22 的 Antigravity 自造档位名实测，各句注明了日期。各型号接受哪些档位见 §4“推理档位”。

### 3.1 Codex

Codex 模型页在 2026-12-03 推荐的是 GPT-6.2 的两款，原文“For demanding work across code, apps, or research, choose GPT-6.2 Astra.”与“Choose GPT-6.2 Sol for everyday coding, writing, and work across several sources.”；页面写两款在 Codex 里的缺省窗口分别是 272,000 与 500,000，可以配到 1M（转述，2026-12-03；来源 1）。2026-11-08 的同一页推荐 `gpt-6-astra`、`gpt-6.1-sol`、`gpt-6.1-terra` 与 `gpt-6-luna`，推荐的理由原文是“Astra suits the most demanding workflows. GPT-6.1 Sol offers near-Astra performance at a lower cost than Astra. GPT-6.1 Terra is a fast, efficient choice for writing, visual understanding, and computer use. Luna suits focused, repeatable tasks.”，并写明“GPT-6.1 Terra requires Codex CLI 0.159.0 or later.”“GPT-6.1 Sol uses a default context window of 500,000 tokens in Codex and ChatGPT Work.”（官方文档，2026-11-08；来源 1）。2026-12-03 的页面对其余几款的定位是：GPT-6 Astra“Combine reasoning and computer use to tackle complex work across code, apps, and research.”，GPT-6.1 Sol“Performance close to GPT-6 Astra for complex work at a lower cost.”，GPT-6.1 Terra“A fast, efficient model for clear writing, visual understanding, and computer use.”，GPT-6 Luna“Our most efficient model for focused, high-volume tasks …”，GPT-6 Sol 只作为 `gpt-5.4` 的替代被提到，页面上没有 GPT-5.6 的型号 id，也没有 `gpt-6-chat-thinking`（转述，2026-12-03；来源 1）。

旧型号的现状：

- GPT-5.6 三款没有退役或弃用的官方条目：API 的弃用页只把 `gpt-5.6-sol` 列作其他旧型号的替代型号，Codex 变更说明里记载退役的只有 GPT-5.5、GPT-5.4、GPT-5.4 mini 与 GPT-5.3-Codex-Spark（官方文档，2026-11-08；来源 3；转述，2026-11-08；来源 2）。三款在 2026-12-03 仍在上游注册表的各个 codex 节里（源码，2026-12-03；来源 4）。
- GPT-5.5 从以 ChatGPT 登录的 Codex 退役，Codex 模型页原文“Effective October 14, 2026, at noon PDT (19:00 UTC), GPT-5.5 retires from Codex for users signed in with ChatGPT. The OpenAI API and Codex sessions authenticated with an API key aren't affected.”，替代型号按计划分为 GPT-6.1 Sol 与 GPT-6 Luna 两种（官方文档，2026-11-08；来源 1）。上游注册表在 2026-10-18 的提交里从各个 codex 节删去了 `gpt-5.5`，2026-11-08 网关的模型定义与 Codex 客户端目录里也都没有这个 id（源码与实测，2026-11-08；来源 4、5、6）。claudex 的 Codex 来源走的正是以 ChatGPT 登录的 OAuth 通道。
- `gpt-5.3-codex-spark` 于 2026-09-14 退役，CLIProxyAPI v7.3.12 已从内置目录删去（官方文档，2026-11-08；来源 1；官方文档，2026-09-24；来源 20）。

新型号的出现：GPT-6.1 Sol 与 GPT-6.1 Terra 在 2026-11-08 已在网关的 `/v1/models` 与 Codex 通道的模型定义里，`gpt-6-chat-thinking` 由上游注册表在 2026-11-05 加入（实测与源码，2026-11-08，CLIProxyAPI 7.3.20；来源 4、5）。Codex 变更说明记载 GPT-6.1 Terra 于 2026-10-26 在变更说明列出的五种付费计划上线，Free 与 Go 不在其中（转述，2026-11-08；来源 2）；2026-10-05 的 Codex 模型页写 GPT-6.1 Sol 首批向同样五种计划开放，上线时有 Standard 与 Fast 两种速度（官方文档，2026-10-05；来源 1）。OpenRouter 目录里 `openai/gpt-6.1-sol` 的条目建于 2026-09-29（官方文档，2026-10-05；来源 10）。GPT-6.2 Astra 与 GPT-6.2 Sol 在 2026-11-29 已在网关的 Codex 通道里（实测，2026-11-29，CLIProxyAPI 8.1.8；来源 5）。

网关模型定义里的显示名不统一，例如“GPT 6.0 Luna”与“GPT-6 Chat Thinking”两种写法并存（实测，2026-12-05，CLIProxyAPI 8.1.8；来源 5）；OpenRouter 目录的条目名是统一的“OpenAI: GPT-6 Luna”这一类写法（官方文档，2026-12-05；来源 10）。

**上下文的三层读数**。Codex 型号的上下文有三处读数，即 OpenAI 模型页、上游注册表（网关的模型定义照搬它）与 Codex CLI 的缺省窗口，三处各不相同：

| 来源 | GPT-6.2 Astra | GPT-6.2 Sol | GPT-6 Astra、GPT-6 Sol、GPT-6.1 Sol、GPT-6 Luna、GPT-6 Chat Thinking | GPT-6.1 Terra | GPT-5.6 三款 |
| --- | --- | --- | --- | --- | --- |
| OpenAI 模型页 | 未逐款取得 | 未逐款取得 | 总窗口 1050000，最大输入 922000，最大输出 128000（不含模型页未列出的 Chat Thinking） | 总窗口 1050000，最大输入 922000，最大输出 128000 | 总窗口 1050000，最大输入 922000，最大输出 128000 |
| 上游注册表 codex-plus 与 codex-team 节 | 272000 | 500000 | 272000 | 500000 | 372000 |
| 上游注册表 codex-pro 节 | 272000 | 500000 | 272000 | 500000 | 921000 |

表里的读数：模型页是 2026-11-08 对 GPT-6、GPT-6.1、GPT-5.6 八款的读数，GPT-5.6 Sol 在 2026-12-07 重读仍是这三个数；GPT-6.2 两款在模型页上的读数没有逐款取得，OpenRouter 目录里十款 Codex 型号在 2026-12-05 都是总窗口 1050000、回答上限 128000（官方文档，2026-11-08、2026-12-05 与 2026-12-07；来源 3、10、24）。注册表是 2026-12-03 的提交 `f8956d44`，最大输出各节都是 128000；2026-11-08 的提交 `8e990d32` 里 GPT-6 各款与 GPT-6.1 Sol 是 272000、GPT-6.1 Terra 是 500000，GPT-5.6 三款在 codex-pro 节是 921000、在另两节是 372000（源码，2026-11-08 与 2026-12-03；来源 4）。模型页的 1,050,000 含输出。

网关的模型定义取注册表的哪一节，与凭据所属的计划是否有关，未核实：一次读数里网关定义给出的 GPT-5.6 三款是 921000（实测与源码，2026-11-08，CLIProxyAPI 7.3.20；来源 4、5），缺少网关一侧选节的源码读数，可以阅读 CLIProxyAPI 的源码查证。Codex CLI 内置目录的 272000、500000 与 872000 是客户端的窗口，不是模型的上限（实测，2026-11-08；来源 6）。

**订阅通道实测的输入长度**。经 Codex 订阅通道（以 ChatGPT 登录的 OAuth）向三个型号各发送一次请求。GPT-6 Luna 的输入约为 87.6 万 token，GPT-6.2 Sol 约为 39.8 万 token，GPT-6.2 Astra 约为 29.9 万 token。三次请求都返回 HTTP 200，模型都按末尾的要求复述了输入开头的标记（实测，2026-12-05，CLIProxyAPI 8.1.8；来源 7）。

这些结果只给出了各型号当次接受的请求长度，不能证明输入中间的内容完整保留。Luna 和 Astra 的样本超过了表中各自的注册表读数，Sol 的样本未达到其注册表读数。三个样本均不足 900000 token。订阅通道能否接受 900000 或 922000 token 的输入尚未核实，需要对应型号和订阅通道的明确规格或相应长度的直接验证。

**Codex 客户端目录**。Codex CLI 从服务端取回的模型目录对各型号的描述如下（实测，2026-11-08，`client_version` 0.167.0；来源 6）；十个型号都带有 `available_access_programs: {"cyber": ["standard"]}`。<!-- punct-ok: 字段值的字面 -->

| 型号 | 描述 | 在选择器里 |
| --- | --- | --- |
| `gpt-6.1-sol` | “Latest workhorse model for coding and everyday work.” | 列出 |
| `gpt-6-astra` | “Frontier intelligence for the most demanding work.” | 列出 |
| `gpt-6.1-terra` | “GPT-6.1 Terra Codex model.” | 列出 |
| `gpt-6-sol` | “Previous generation workhorse model.” | 列出 |
| `gpt-6-luna` | “Fast and affordable model for easier tasks.” | 列出 |
| `gpt-5.6-sol` | “Older generation workhorse model.” | 列出 |
| `gpt-5.6-terra` | “Older balanced model for straightforward work.” | 列出 |
| `gpt-5.6-luna` | “Older fast and efficient model.” | 列出 |
| `gpt-reserve` | “Fast and affordable agentic coding model.” | 隐藏，网关目录里没有 |
| `codex-auto-review` | “Automatic approval review model for Codex.” | 隐藏 |

`codex-auto-review` 是 Codex 自动审批的复审型号，不是供使用者直接选择的模型，但它出现在网关的 Codex 通道里（实测，2026-11-08 与 2026-11-29；来源 5、6）。

### 3.2 Antigravity

Antigravity 的模型 id 是 Google 给出的固定清单。id 里的 `-high`、`-low`、`-xhigh` 是模型名的一部分，不表示档位；显示名以模型定义的 `display_name` 为准，例如 `gemini-3.8-flash-high` 的显示名是“Gemini 3.8 Flash”（实测，2026-11-08，CLIProxyAPI 7.3.20；来源 5）。字面与档位也可能不一致：早先的目录里有过 `gemini-3.5-flash-low`，显示名是 Medium（出处未记下，未核实），2026-11-08 的网关定义里已没有这个 id（实测，2026-11-08；来源 5）。自造的档位名（如 `gemini-3.7-flash-low`）返回 400，档位只能经 `thinkingLevel` 传递（实测，2026-08-22；来源 15）。

`gemini-3.8-flash-high` 里的 `-high` 并不固定思考档位：同一道题带 `(low)` 与 `(high)` 后缀时，输出 token 是 336 对 1184（实测，2026-09-24；来源 15）。上游对这个 id 以 `gemini-3.8-flash` 应答，CLIProxyAPI 7.3.16 起会记录一条告警，原文“antigravity executor: upstream served model "gemini-3.8-flash" for requested model "gemini-3.8-flash-high"”，对这个 id 不表示出错（实测，2026-09-24；来源 5，网关日志）。Gemini 4 各款的 `-high`、`-xhigh` 后缀是否同样不固定档位，未核实，缺少带后缀括号的逐档请求。<!-- punct-ok: 逐字引文里的半角直引号 -->

上游注册表会删去旧的 id，删去之后网关的模型定义与 `/v1/models` 里随之没有这个模型。2026-10-13 的提交“fix(antigravity): remove deprecated gemini 3.6 flash and 3.1 pro entries”删去了 `gemini-pro-agent`（Gemini 3.1 Pro）、`gemini-3.1-pro-low` 与 `gemini-3.6-flash-high`，`gemini-3.7-flash-high` 同样不再出现（源码，2026-11-08；来源 4）。Google 的 Gemini API 模型页当时仍列着 Gemini 3.1 Pro（链接 `gemini-3.1-pro-preview`），删去的只是 Antigravity 通道的条目；CLIProxyAPI v7.3.20 的 `config.example.yaml` 仍以 `gemini-pro-agent` 作 `oauth-model-alias` 的示例（官方文档与源码，2026-11-08；来源 8、9）。

上游注册表 `antigravity` 节在 2026-12-03 有 15 条，主要的文本型号如下（源码，2026-12-03；来源 4）：

| id | 显示名 | 上下文／最大输出 | `thinking.levels` |
| --- | --- | --- | --- |
| `gemini-4-carbon-high` | Gemini 4 Carbon | 1048576／65536 | low、medium、high |
| `gemini-4-neon-xhigh` | Gemini 4 Neon | 1048576／65536 | low、medium、high、xhigh |
| `gemini-4-argon-high` | Gemini 4 Argon | 1048576／65536 | low、medium、high |
| `gemini-4-hydrogen-xhigh` | Gemini 4 Hydrogen | 1048576／65536 | low、medium、high、xhigh |
| `gemini-3.8-flash-high` | Gemini 3.8 Flash | 1048576／65536 | low、medium、high |
| `gemini-3.8-flash-tiered` | Gemini 3.8 Flash (Tiered) | 1048576／65536 | low、medium、high |
| `gemini-3-flash` | Gemini 3 Flash | 1048576／65536 | minimal、low、medium、high |
| `gemini-3.1-flash-lite` | Gemini 3.1 Flash Lite | 1048576／65535 | minimal、low、medium、high |
| `gemini-3.5-flash-lite` | Gemini 3.5 Flash Lite | 1048576／65535 | minimal、low、medium、high |
| `claude-opus-5-5-high`、`claude-sonnet-5-5-high` | Claude Opus／Sonnet 5.5 (High) | 1000000／128000 | low、medium、high |
| `claude-opus-4-6-thinking`、`claude-sonnet-4-6` | Claude 4.6 | 200000／64000 | 只有预算的形态，没有 `levels` |
| `gpt-oss-120b-medium` | GPT-OSS 120B (Medium) | 114000／32768 | 没有 `thinking` |
| `gemini-3.1-flash-image` | 图像型号 | 无 | minimal、high |

Google 的模型页把四款 Gemini 4 的模型代码写作 `gemini-4-carbon`、`gemini-4-neon`、`gemini-4-argon`、`gemini-4-hydrogen`，都是 1M 上下文、“64K / 1M”输出，页面没有写发布阶段；对四款的定位依次是“Our strongest reasoning model, built for complex software engineering, multimodal knowledge work, …”“Frontier-level intelligence with fast end-to-end task completion”“Our efficient Gemini 4 frontier reasoning model, delivering faster responses and lower token spend per turn”“Brings cutting-edge intelligence to everyone, with speed and efficiency for everyday coding and agentic workflows.”（以上为截取；转述，2026-12-03；来源 8）。`gemini-3.8-flash-tiered` 的含义没有出处。早先的读数：2026-11-08 网关的 Antigravity 通道有 11 个 id，与当时注册表的 antigravity 节相同；`gemini-4-argon-high` 由上游于 2026-10-13 加入，Google 模型页把 Gemini 4 Argon 写作“Our flagship reasoning model with a shared 1M context window”；`gemini-3.5-flash-lite` 由 CLIProxyAPI v7.3.3 加入模型定义，Google 模型页同时列着 3.5 Flash-Lite 与 3.1 Flash-Lite，都标“Stable”（实测、源码与官方文档，2026-11-08；来源 4、5、8；官方文档，2026-09-24；来源 20）。

Antigravity 通道对请求内容有识别，会以 429 拒绝特定的提示词；这一机制，以及报错里的模型名与请求的 id 不同（网关按档位改写 id）的读数，见调研档案“CLIProxyAPI v8：claudex 用到的配置与接口”。

### 3.3 OpenRouter

OpenRouter 目录条目的字段写在调研档案“CLIProxyAPI v8：claudex 用到的配置与接口”§9“OpenRouter 的公开模型目录”。顶层视图的 `context_length` 是聚合值，可能与各端点不一致：GLM 5.3 Flash 在 2026-09-24 的顶层值是 1310720，当天端点视图三十行里只有 Cloudflare 报 1310720，其余都是 1048576；2026-10-05 起顶层值已是 1048576，2026-11-08 仍是 1048576（实测与官方文档，2026-09-24 至 2026-11-08；来源 10、27）。所以按顶层值写的上下文可能高于实际落到的端点。

下面几条路由在 2026-11-08 的目录里，`expiration_date` 都是 null，`supported_parameters` 都含 `reasoning`、`reasoning_effort`、`tools` 与 `tool_choice`；输入模态如下（官方文档，2026-11-08；来源 10）：

- GLM 5.3 Flash（`z-ai/glm-5.3-flash`）：text、image、video。
- Gemini 3.8 Flash（`google/gemini-3.8-flash`）：text、image、video、file、audio。
- Muse Spark 1.3 contributor（`meta/muse-spark-1.3-contributor`）：text、image、video、file。
- DeepSeek V4.1 Flash（`deepseek/deepseek-v4.1-flash`）：text、image。
- Nemotron 3 Ultra free（`nvidia/nemotron-3-ultra-550b-a55b:free`）：只有 text。

2026-12-03 的目录里另有几条值得注意的条目（官方文档，2026-12-03；来源 10）：

| slug | 上下文 | 档位（`reasoning.supported_efforts`） | 输入模态 | 说明 |
| --- | --- | --- | --- | --- |
| `meta/muse-spark-1.3` | 1048576 | 与 contributor 相同 | 与 contributor 相同 | contributor 之外的版本 |
| `deepseek/deepseek-v4.1-flash-1017` | 1048576 | max、high、low、none | text、image | 与 `deepseek/deepseek-v4.1-flash` 的关系未核实 |
| `moonshotai/kimi-k3` | 1048576 | max、high、low、none | text、image、video | 无 |
| `z-ai/glm-5.3` | 1048576 | max、high、low | text | 无 |
| `qwen/qwen3.8-flash` | 1000000 | 无 | text、image、video | 无 |
| `deepseek/deepseek-v4-pro` | 1048576 | xhigh、high、none | text | 无 |

同日目录里 Qwen3.8-Max 没有同名条目，只有 `qwen/qwen3.8-max-prime` 与 `qwen/qwen3.8-max-0902` 两条（官方文档，2026-12-03；来源 10）。

### 3.4 DeepSeek 直连

API 型号有两个，`deepseek-flash` 与 `deepseek-v4-pro`。定价页的脚注原文是“Use `deepseek-flash` as the model name. The legacy names `deepseek-v4-flash` and `deepseek-v4-flash-vision-exp` are still accepted, but the corresponding models have been retired, their requests are served by the DeepSeek-V4.1-Flash-1017 model and billed at the Flash price.”；版本行记载 `deepseek-flash` 对应 DeepSeek-V4.1-Flash-1017，`deepseek-v4-pro` 对应 DeepSeek-V4-Pro-0813（官方文档，2026-11-08；来源 11）。2026-12-03 的定价页同样只列这两个型号（转述，2026-12-03；来源 11）。

更新日志 2026-10-17 的一条记载 Flash 升级，原文“DeepSeek V4.1 Flash has been upgraded to DeepSeek-V4.1-Flash-1017 … simply use `deepseek-flash` to access the latest model.”（官方文档，2026-11-08；来源 11）。V4 Pro 继续提供，原文“In response to user demand, we have decided to continue providing API services for DeepSeek V4 Pro after September 14, 2026, with the billing method remaining unchanged. We will provide further notice should there be any changes.”（官方文档，2026-11-08；来源 11）。经网关的一次请求返回 200，响应的模型名是 `deepseek-v4-pro`（实测，2026-09-24；来源 27）。

`GET /models` 给出两款的 `context_window` 都是 1048576、`max_output_tokens` 都是 393216，与定价页的“1M”“MAXIMUM: 384K”一致；Flash 接收文本与图像，Pro 只接收文本；`anthropic_messages.system_prompt_update` 在 Flash 上是 `in-history`、在 Pro 上是 `leading-only`（实测，2026-11-08；来源 12；官方文档，2026-11-08；来源 11）。1048576 是总窗口，claudex 按总窗口减去 Claude Code 为回答预留的长度计输入上限；这两个上游名不在 OpenRouter 目录里，要在配置里写 `context`（源码，2026-12-07，claudex 0.5.1；来源 30）。

### 3.5 并行智算云与北龙超云

并行智算云的模型名是平台自己的写法，例如 `Kimi-K3`、`GLM-5.3`、`GLM-5.3-Flash`、`Qwen3.8-Max`、`Qwen3.8-Flash`、`DeepSeek-V4.1-Flash`；DeepSeek-V4.1-Flash 是平台 2026-09-10 上架的（实测，2026-09-14；来源 13）。2026-11-08 平台的 `/v1/models` 列出 82 个 id，上面六个都在，另有 `GLM-5.3-FlashX`、`DeepSeek-V4-Pro-0813` 等（实测，2026-11-08；来源 13）。北龙超云的清单在 2026-12-05 同样含这六个名字，另有 Kimi K3.1 Pro、Qwen4 Max 与 GLM 5.4 的对应条目（实测，2026-12-05；来源 13）。

平台详情页对这些模型标称 1000K 的上下文（官方文档，详情页的文字由项目负责人提供，2026-09-14；来源 14）；平台的 `/v1/models` 与 LiteLLM 的模型信息路由都不给出上下文，所以上下文只能按标称写入配置。DeepSeek-V4.1-Flash 一条的标称是 1000K 还是 10000K，未核实：另有材料写作 10000K，详情页要登录才能阅读。平台标称的是总窗口还是输入上限，页面没有写明。

## 4. 推理档位

核对：2026-08-22

本节的读数在 2026-11-08 与 2026-12-03 重读了 Codex、Antigravity、OpenRouter 与 DeepSeek 四处；并行智算云的接受表是 2026-09-01 的读数，DeepSeek 直连在网关里的透传以 2026-08-22 的采样为据，逐档的输出差异是 2026-09-24 的采样，都没有在现行版本上重测。

### 4.1 “接受”的含义

“接受”只表示参数不被拒绝，不表示各档产生可区分的输出；各后端逐档的实测差异见 §4.6“经网关时各档位的实测差异”。claudex 对每个模型确定受支持的档位集合：订阅来源以网关的模型定义为准，`openrouter` 类来源以目录的 `reasoning.supported_efforts` 为准，其余来源要在配置里写 `efforts`；不受支持的档位按“不超过所选档位的最高受支持档位”换算（源码，2026-12-07，claudex 0.5.1；来源 30）。`claudex probe <模型引用>` 逐档探测上游是否接受。档位在网关里怎样夹紧，见调研档案“CLIProxyAPI v8：claudex 用到的配置与接口”§5“推理档位：`thinking.levels` 与网关的夹紧”。

### 4.2 Codex 与 Antigravity

上游注册表 2026-12-03 的各个 codex 节里，GPT-6.2、GPT-6、GPT-6.1、GPT-5.6 各款与 `gpt-6-chat-thinking` 都是 low、medium、high、xhigh、max 五档，`codex-auto-review` 是 low 到 xhigh 四档（源码，2026-12-03；来源 4）；2026-11-08 网关的模型定义给出的相同（实测，2026-11-08，CLIProxyAPI 7.3.20；来源 5）。

OpenAI 模型页给出的档位与网关定义不完全相同：`gpt-6-astra` 与 `gpt-6.1-sol` 是 low 到 max 五档，`gpt-6.1-terra`、`gpt-6-sol`、`gpt-6-luna` 与 GPT-5.6 三款另有 none（官方文档，2026-11-08；来源 3）。Codex 模型页对档位的叫法是“Light (called Low in the CLI), Medium, High, and Extra High. Max and Ultra are also available for some models.”，并写 GPT-6 Luna“supports up to Max, but not Ultra”（转述，2026-12-03；来源 1）。

Antigravity 通道的档位见 §3.2“Antigravity”的表；2026-11-08 网关定义的读数与之一致：Gemini 3.8 Flash、Gemini 4 Argon 与两款 Claude 5.5 是 low、medium、high，几款 Flash Lite 与 Gemini 3 Flash 是 minimal 到 high 四档，图像型号是 minimal 与 high，Claude 4.6 两款与 GPT-OSS 不给出档位（实测，2026-11-08，CLIProxyAPI 7.3.20；来源 5）。Antigravity 的档位只经 `thinkingLevel` 传递，模型名后缀括号里的档位同样有效（§3.2“Antigravity”）。

### 4.3 OpenRouter

目录的 `reasoning.supported_efforts` 是每个条目声明的档位，取值有 max、xhigh、high、medium、low、minimal、none；其中 none 与 minimal 不属于 Claude Code 的五个档位，`reasoning` 为 null 的条目读不出档位。几条路由在 2026-11-08 的声明是（官方文档，2026-11-08；来源 10）：

| 路由 | `reasoning.supported_efforts` |
| --- | --- |
| GLM 5.3 Flash | low、high、max |
| Gemini 3.8 Flash | low、medium、high |
| Muse Spark 1.3 contributor | minimal、low、medium、high、xhigh、max |
| DeepSeek V4.1 Flash | none、low、high、max |
| Nemotron 3 Ultra free | none、medium、high |

2026-09-03 对四条 `:floor` 路由逐档共发 19 次请求，全部返回 200（实测，2026-09-03；来源 15）。向 OpenRouter 发出目录不声明的档位（例如 DeepSeek V4.1 Flash 的 medium 与 xhigh）时 OpenRouter 怎样处理，未核实，缺少逐档的请求读数，需要几美分的花费。

### 4.4 DeepSeek 直连

DeepSeek 的 `GET /models` 自报的档位是 low、high、max，默认 high（实测，2026-11-08；来源 12）。经网关的 Claude 一组接入时，模型条目要声明 `thinking.levels`，客户端的档位才透传到上游；不声明时网关去除档位，各档的输出不随档位递增（实测，2026-08-22，CLIProxyAPI 7.3 系列；来源 15）。v8 网关对 Claude 一组的处理，即不写 `thinking` 时删去思考与档位、只写部分档位时以 400 拒绝其余档位，见调研档案“CLIProxyAPI v8：claudex 用到的配置与接口”§5.2“档位到达上游时变成什么”。向 DeepSeek 发出它不声明的 medium 与 xhigh 时怎样处理，未核实，缺少逐档的请求读数。

### 4.5 并行智算云

并行智算云的两条路径控制档位的方式不同，OpenAI 路径更可预测（实测，2026-09-01；来源 13）：

- OpenAI 路径的 `reasoning_effort` 是字符串档位，越界时平台在 400 里直接列出合法值。
- Anthropic 路径的 `thinking.budget_tokens` 由平台映射回内部档位，映射不透明，也不自洽：GLM-5.3-Flash 在 `budget_tokens=1024` 时反而不返回 thinking 块，`8192` 直接返回 400，完全不带这个参数时正常思考。

OpenAI 路径上实测接受的档位如下（实测，2026-09-01；来源 13）：

| 模型 | 接受的档位 | 拒绝时平台的原话 |
| --- | --- | --- |
| DeepSeek-V4-Pro | low、medium、high、xhigh、max | `'reasoning_effort' must be one of: 'low', 'medium', 'high', 'xhigh', 'max'` |
| GLM-5.3-Flash | low、high、max | 该模型始终思考，不支持关闭思考；请使用 low、high 或 max |
| DeepSeek-V4-Flash、DeepSeek-V4-Flash-Vision-Exp、GLM-5.3、Kimi-K3、Qwen3.8-Max、Qwen3.8-Flash | 六档全部接受 | 无 |

表中 DeepSeek-V4-Flash 与 DeepSeek-V4-Flash-Vision-Exp 是 2026-09-01 的上游模型；后来上架的 DeepSeek-V4.1-Flash 没有逐档复测。北龙超云是同一套服务，档位的读数没有另行取得。

### 4.6 经网关时各档位的实测差异

下表记录各后端在接受之后，不同档位的输出是否可区分（实测，日期见表；来源 15）：

| 后端与型号 | 采样的形态 | 结果 | 日期 |
| --- | --- | --- | --- |
| Codex，gpt-5.6-sol | 七任务十约束的排程题，`thinking.type=adaptive` 加 `output_config.effort`，low 与 high 交替各 3 次、max 1 次，`max_tokens` 16000 | thinking token：low 607、742、568（均值 639），high 728、973、791（均值 830.7），max 936；均值比 1.30，区间重叠；正确率 low 2/3、high 3/3、max 1/1 | 2026-09-24 |
| Codex，gpt-5.6-luna | 两道轻题，low 对 high | thinking token 41 对 49、69 对 72，看不出差异 | 2026-09-24 |
| OpenRouter，GLM 5.3 Flash | 同题 low 与 max 各 2 次，经网关的后缀形态 | reasoning token low 14、33，max 80、85 | 2026-09-24 |
| 并行智算云，GLM-5.3-Flash | 同题 low 与 max 各 2 次 | 输出 token low 34、28，max 102、121；thinking 字符 low 60、43，max 224、274；max 约为 low 的 3.5 倍 | 2026-09-24 |
| Antigravity，`gemini-3.8-flash-high` | 同一道多步计数题，`(low)` 与 `(high)` 后缀 | 输出 token 336 对 1184，约 3.5 倍 | 2026-09-24 |
| DeepSeek 直连 | 网关的两个 Claude 一组条目声明 `thinking.levels` 前后，逐档 3 次采样 | 声明前五种设置都有 thinking，且不随档位递增；声明后 `disabled` 没有 thinking 块，low 与 max 的 thinking 字符均值约 460 对 1320 | 2026-08-22 |

表里的读数都没有在现行版本上重测。GPT-6.2、GPT-6.1 各款、GPT-6 Astra 与 Gemini 4 各款经网关时各档的输出是否可区分，未核实：没有逐档采样，需要真实请求与额度。并行智算云除 GLM-5.3-Flash 之外的五款也没有采样，只知道它们接受各自的档位（§4.5“并行智算云”）。2026-12-06 以 `claudex probe` 探测的十款 Codex 模型，low 到 max 五档都被接受（实测，2026-12-06，CLIProxyAPI 8.1.8；来源 15），这只说明接受，不说明可区分。

Codex 通道 gpt-5.6-sol 这一行的读数带有下面几条限定：

- 机制已在源码上核实，源码与当时运行的二进制是同一提交：`thinking.type` 为 adaptive 或 auto 时，网关将 `output_config.effort` 原样写入上游请求的 `reasoning.effort`，模型名后缀优先于请求体（源码，2026-09-24，CLIProxyAPI 7.3.16，`c404af96`；来源 16）。
- 幅度小：Mann–Whitney 精确检验单侧 `U=8`（满分 9），`p=0.10`，在 0.05 水平上不显著；答错的一次落在 low（给出 `DFGCBAE` 并声称有三个解，其中两个违反约束），max 的 936 也低于 high 的最高一次 973。
- 候选的解释有两个：
  - 档位确实到了上游，只是这道小题上 Sol 的推理长度对档位不敏感。支持这一解释的是完整的源码链路、均值随档位单调上升、三次 high 都不低于 728。
  - 上游忽略了档位，差异只是抽样的噪声。推翻不了这一解释的原因是区间重叠、max 没有高过 high，以及网关 info 级的日志里取不到实际发给上游的 `reasoning.effort`（记录档位的是 `internal/thinking/apply.go` 里的 Debug 日志，当时网关没有打开调试日志）。
- 现有证据支持“幅度小、方向一致”这一结论（项目负责人确认，2026-09-29；来源 31）；要得到可靠的幅度数字，需要更难的题目，每组至少采样 5 次。
- 第一条的机制在 7.3.20 上的核对范围：2026-10-02 只阅读了 `v7.3.16...v7.3.20` 的 compare 补丁，没有在 7.3.20 上重做逐档实测。这段区间里 `internal/thinking/apply.go` 改了三处：
  - 来源为 Responses 格式、目标为 codex 或 xai 且模型支持配置更新时原样透传，只记日志；
  - 目标为 codex 或 xai 而模型不支持 thinking 时，改为只剥掉 `reasoning.effort`；
  - 新增从 Responses 的 configuration update 取档位。

  三处都不在“Claude Messages 来源、有档位的模型”这条路径上，补丁里没有看到这条路径的映射被改（源码，2026-10-02；来源 16）。v8 网关上 Codex 一组的档位去向，以调研档案“CLIProxyAPI v8：claudex 用到的配置与接口”§5“推理档位：`thinking.levels` 与网关的夹紧”的读数为准；订阅的 Codex 来源是否同样处理，那里记为未核实。

由 gpt-5.6-sol 与 gpt-5.6-luna 两行得出：经网关的 GPT 一侧，档位的差异在较简单的题目上几乎看不出来（实测，2026-09-24；来源 15）。

## 5. Codex 的 Fast 与其他来源的服务档

核对：2026-09-15

本节的官方口径、Codex CLI 源码与客户端目录在 2026-11-08 重读，GPT-6.2 Sol 与 GPT-6.1 Sol 的生效读数取自 2026-12-05；“只有 codex-tui 的请求头才进快速池”的转述与网关缺省请求头的源码读数没有在现行版本上重读。网关怎样按请求头加上 `service_tier`，见调研档案“CLIProxyAPI v8：claudex 用到的配置与接口”§6“`requests.payload` 的规则”。

### 5.1 请求字段与可观测性

Codex 请求的 Fast 字段是 Responses 顶层的 `service_tier: "priority"`。Codex CLI 0.166.0 与 0.167.0 在 `codex-rs/core/src/config/mod.rs` 加载配置时，将 `fast` 经 `ServiceTier::Fast.request_value()` 归一化为 `priority`；`ServiceTier` 枚举只有 `Fast` 与 `Flex` 两项，`ultrafast` 不经归一化，在 `UltrafastMode` 特性打开时原样作为请求值发出，这个特性的 stage 是 Stable、缺省打开（源码，2026-11-08，`rust-v0.166.0` 与 `rust-v0.167.0`；来源 17）。

ChatGPT 后端对 `service_tier: priority` 一律不报错，但是据第三方的消融实验 Tarquinen/codex-fast-tier-repro，只有 `originator: codex-tui` 且 `User-Agent` 以 `codex-tui/` 开头的请求才会被送入快速池（转述，2026-09-15；来源 18）；CLIProxyAPI 7.3.2 的 `codex_executor_request.go` 缺省发送的正是这两个请求头（源码，2026-09-24，CLIProxyAPI 7.3.2；来源 19），v8 上没有重读。OpenAI 的员工在 openai/codex #14204 里说明，响应里的 `service_tier=default` 不代表 Fast 没有生效，所以回显不能作证（转述，2026-09-15；来源 18）；这个 issue 在 2026-11-08 已关闭，说明的原文没有重读（源码，2026-11-08；来源 17）。网关也不将 tier 回传给客户端，链路上没有可见的确认信号；服务端对 priority 只做分池，没有可观测的拒绝或降档（源码与转述，2026-09-15 至 2026-09-24；来源 18、19）。所以判断 Fast 是否生效，只能比较解码阶段的速率。

### 5.2 支持的型号与官方的提速口径

官方速度页将 Fast 概括为 1.5 倍速度、消耗更多用量，在 Codex 中点名 GPT-6.3 Astra 与 GPT-6.2 Sol，并指向定价表查看完整列表。该数字不代表经过网关的实测吞吐率，也不表示包括工具等待在内的会话耗时会按相同比例缩短（官方文档，2026-12-19；来源 33）。

2026-11-08 的 speed 文档原文是“Fast mode speeds up supported models, including GPT-6.1 Sol, GPT-6.1 Terra, GPT-6 Astra, GPT-6 Sol, and GPT-6 Luna, where available. For GPT-5.6, the speed increase is 1.5x.”；在 Codex 里以 `/fast` 切换，配置写法是“`service_tier = "fast"` plus `[features].fast_mode = true` in `config.toml`”（官方文档，2026-11-08；来源 20）。早先的口径各有一句：2026-09-24 的原文是“For GPT-5.6, GPT-5.5, and GPT-5.4, Fast mode increases model speed by 1.5x.”；2026-10-05 列出的支持型号是 GPT-6.1 Sol、GPT-6 Astra、GPT-6 Sol 与 GPT-6 Luna，没有 GPT-6.1 Terra，并写明 GPT-6.1 Sol 的 Ultrafast“is coming later”（官方文档，2026-09-24 与 2026-10-05；来源 20）。<!-- punct-ok: 逐字引文里的半角直引号 -->

Codex 客户端目录里十个型号的 `additional_speed_tiers` 都只有 `["fast"]`，`service_tiers` 只有一项，id 是 `priority`、名字是 Fast，没有 `ultrafast` 这一档（实测，2026-11-08，`client_version` 0.167.0；来源 6）。各型号 Fast 一项的描述是：

- `gpt-6.1-sol`、`gpt-6-astra`：“2x speed, increased usage”。
- `gpt-6.1-terra`、`gpt-6-sol`、`gpt-6-luna`：“1.5x speed”。
- GPT-5.6 三款、`gpt-reserve`、`codex-auto-review`：“1.5x speed, increased usage”。

0.155.0 的目录（2026-09-23）有九个型号，0.160.0 的目录（2026-10-05）有十个，同名型号的描述与上面相同（实测，2026-09-24 与 2026-10-05 读取，前一份是 2026-09-23 抓取的目录；来源 6）。客户端目录对 GPT-6 Sol、Luna 与 GPT-6.1 Terra 的描述没有“increased usage”，与官方文档的扣量口径（§6.2“Codex：订阅扣量、credits 与 Fast”）不一致。

GPT-6.2 Sol 不在 2026-11-08 的名单里，但 Fast 在它上面生效：2026-12-05 经网关对 GPT-6.2 Sol 与 GPT-6.1 Sol 各做标准组与 Fast 组交替的测速，两个型号 Fast 组的解码字符率都明显高于标准组，两组的区间不重叠（实测，2026-12-05，CLIProxyAPI 8.1.8；来源 21）。由此，官方名单只是举例的清单，名单之外的新型号要实测才知道；GPT-6.1 Terra、GPT-6.2 Astra 经网关时 Fast 是否生效，未核实，缺少带 Fast 的交替测速。各次测速的比值在 GPT-5.6 Sol、GPT-6 Astra 上与官方的 1.5 倍、2 倍方向一致（实测，2026-09-15 至 2026-09-23；来源 21）。

### 5.3 什么时候看不出效果

总耗时被推理阶段与预填充主导，不能反映提速；解码阶段的字符率才反映提速（实测，2026-09-15；来源 21）。Fast 只加速生成阶段，交互的延迟主要在推理与工具往返（推断，依据是各次测速里总耗时与解码速率的比值差异）。Fast 只对落到 Codex 后端的请求有效：一次会话里落到其他来源的级别与 subagent 不受影响。claudex 以 `--fast` 对本次会话里落到 Codex 来源的请求加上这个字段，用法见 claudex 的 README 第 6 节。

### 5.4 Ultrafast

Ultrafast 支持 GPT-6 Astra 与 GPT-6.1 Sol，原文“GPT-6 Astra Ultrafast generates tokens up to 8x faster than GPT-6 Astra in Standard mode in Codex.”；只向官方 speed 文档所列的部分计划开放，原文另写“Other self-serve plans don't have access to Ultrafast at launch, even with purchased credits.”（官方文档，2026-11-08；来源 20）。Codex 变更说明 2026-10-08 的一条记载 GPT-6.1 Sol 的 Ultrafast 上线（转述，2026-11-08；来源 2）。Codex 客户端目录里没有 `ultrafast` 这一档（§5.2“支持的型号与官方的提速口径”）。OpenAI API 一侧 2026-12-07 的定价页对 GPT-6.2 Astra 与 Sol 也列了 Ultrafast（§9.6“OpenAI API 的价格”）。

### 5.5 Antigravity 没有对应的服务档

CLIProxyAPI v8.1.8 的 Antigravity 执行器（四份源文件）里没有服务档的字段，应答的翻译把 `service_tier` 写死为 `standard`，所以经网关的 Antigravity 请求没有类似 Fast 的提速档（源码，2026-12-05，CLIProxyAPI 8.1.8；来源 22）。Gemini API 的 Priority 是付费 API 项目的可靠性档，不经 Antigravity（转述，2026-12-05；来源 22，原文与网址没有记下，未核实）。Antigravity 界面里 Flash 型号的“Fast”标签与 `gemini-3.8-flash-tiered` 的含义没有出处。

## 6. 计价口径

核对：2026-09-14

本节的官方文档与 claudex 的源码在 2026-11-09 至 2026-12-07 读取；并行智算云的“缓存输出”取自 2026-09-14 的详情页。各项单价的读数在 §9“易变的读数”。

### 6.1 OpenRouter 的单价与 claudex 的参考费用

OpenRouter 的 `GET /api/v1/models` 的 `pricing.*` 是每 token 美元数的字符串（官方文档，2026-11-09；来源 10）；目录的 `pricing.overrides` 可以包含长上下文价（`min_prompt_tokens`）与时段价（`utc_start`、`utc_end`、`utc_days`），例如 OpenAI 各款在输入超过 272000 token 时输入、缓存读、缓存写为两倍、输出为 1.5 倍（官方文档，2026-11-09；来源 10）。

`pricing` 中的 `prompt`、`completion`、`input_cache_read` 和 `input_cache_write` 分别对应普通输入、输出、缓存读和缓存写。claudex 分别读取有限且非负的报价，保留明确的零价。某项用量没有对应报价时，只估算其余可计的部分。目录里的长上下文与时段覆盖价不参与估算（源码，2026-12-19；来源 34）。

所以 claudex 的参考费用是估算，与实际花费的差别来自下面几层：

- 顶层视图的单价是 top provider 的代表价，会漂移（§7.3“两个价格视图”）。
- OpenRouter 的请求实际落到某个端点时，那个端点的单价可能高于或低于代表价，也可能带时段价（§7.2“`:floor` 实际落到的端点”）。
- 订阅来源的实际扣量按各家的额度口径，不按标价（§6.2“Codex：订阅扣量、credits 与 Fast”）。
- 长上下文与时段的覆盖价不计入：输入超过 272000 token 的 OpenAI 型号请求，按基础价算会偏低；但以 ChatGPT 登录的 Codex 本来不适用长上下文乘数（§6.2“Codex：订阅扣量、credits 与 Fast”）。
- 直连的来源按各自的价目计费，例如 DeepSeek 的峰谷价、并行智算云的人民币价，与 OpenRouter 上同族条目的单价不同（§6.3“DeepSeek 与并行智算云”）。
- 目录缓存在一段时间之内不更新，标价变了以后才跟上。

### 6.2 Codex：订阅扣量、credits 与 Fast

Codex 订阅先使用计划内含的额度，按窗口的百分比扣量；内含额度用完之后从 credits 的余额里扣除，原文“Your plan's included usage is used first. After you hit plan limits, usage draws from your credit balance.”（官方文档，2026-11-09；来源 23）。credits 不单独计算缓存写入的费用，原文“Codex credit billing has no separate cache-write charge.”（官方文档，2026-11-09；来源 20）；有效期为购买之后 12 个月，原文“Credits are valid for 12 months from purchase.”（官方文档，2026-11-09；来源 23）。

credits 对美元的价格，个人计划的页面没有给出：Codex 定价页写“Credit purchase prices and applicable discounts depend on your plan or agreement.”，个人计划的 credits 说明写“Available purchase amounts, prices, payment methods, spending limits, and feature availability can vary by account, region, and plan.”（官方文档，2026-11-09；来源 20、23）。个人计划的 credits 说明讲到用量费率时写“For usage rates, see the ChatGPT rate card”，链接指向 Business 与 Enterprise／Edu 的 credits 费率卡；那张费率卡与企业的美元费率卡逐行对照，credits 与美元之比都是 25 对 1，例如 GPT-6 Astra 的 250 credits 对 10 美元、GPT-5.6 Sol 的 100 credits 对 4 美元（官方文档，2026-11-09；来源 23）。这个比例是否适用于个人计划，未核实。按这个比例推算 1 credit 约合 0.04 美元（推断）。

长上下文的乘数：OpenAI API 对超过 272000 输入 token 的请求，整个请求按 2 倍的输入价与缓存价、1.5 倍的输出价计费（§9.6“OpenAI API 的价格”）。以 ChatGPT 登录的 Codex 不适用这个乘数：企业美元费率卡写“When you use Codex signed in with ChatGPT, no long-context multiplier applies to any Codex model, including requests above 272K input tokens.”；个人计划的 Codex 定价页只点名 GPT-6.1 Sol，原文“GPT-6.1 Sol usage drawn from your subscription has no long-context surcharge in Codex or ChatGPT Work.”（官方文档，2026-11-09；来源 20、23）。2026-09-05 读到的企业费率卡只单列“GPT-6 Astra — Codex long-context exception”（官方文档，2026-09-05；来源 23）。由此，经订阅通道的长输入按基础价折算的等价花费不是下限（推断，依据是上面的原文）。

以 ChatGPT 登录时，定价页按同一型号的 Standard 档列出 Fast 倍率。ChatGPT Business 有限时例外：截至 2026-12-31，Fast 按 Standard 费率计。使用 API key 时适用 API 定价，不套用此表（官方文档，2026-12-19；来源 33）。

| Fast 型号 | 订阅内含额度 | 购买的 credits 或 Enterprise 按量付费 |
| --- | --- | --- |
| GPT-6.3 Astra、GPT-6.2 Astra、GPT-6.2 Sol | 2 倍 | 2 倍 |
| GPT-6.1 Sol、GPT-6.1 Terra、GPT-6 Astra、GPT-6 Sol、GPT-6 Luna | 2.5 倍 | 2 倍 |

Ultrafast 使用另一张表。GPT-6.2 Astra 与 Sol 的内含额度按 6 倍计，符合条件的购买额度和企业按量付费截至 2027-02-28 按 3 倍计，自太平洋时间 2027-03-01 起按 6 倍计。GPT-6 Astra 与 GPT-6.1 Sol 的两列分别为 8 倍与 6 倍。表中列有费率不代表某个账户可以使用该档（官方文档，2026-12-19；来源 33）。

经网关使用 Fast 时，订阅窗口百分比的实际扣量倍率未核实。测速只比较生成速率，不能代替同一型号、同等负载下的额度对照。用量接口的形状见调研档案“CLIProxyAPI v8：claudex 用到的配置与接口”§8.1“Codex 的用量接口”。

### 6.3 DeepSeek 与并行智算云

DeepSeek 按峰谷分时计价，谷时价是峰时价的一半。英文定价页原文“Off-peak rates are half of the peak rates. Peak hours are 01:00 - 04:00 and 06:00 - 10:00 UTC, Monday through Friday, excluding Chinese public holidays. All other hours are off-peak, including weekends and Chinese public holidays in full.”；中文定价页写北京时间周一至周五 9:00 至 12:00、14:00 至 18:00 为高峰时段，换算成 UTC 之后与英文页一致（官方文档，2026-11-09；来源 11）。中文页只写“中国法定节假日”，没有说明调休形成的放假日是否算空闲时段。英文页以美元标价，中文页以人民币标价。定价页另写两款的并发上限 Flash 为 2500、Pro 为 500；扣费时先使用赠送余额，再使用充值余额（官方文档，2026-11-09；来源 11）。

并行智算云按人民币计价（元每百万 token），详情页的“缓存输出”一项与普通输出价相同（官方文档，详情页的文字由项目负责人提供，2026-09-14；来源 14），所以它不是缓存写入价（推断，依据是详情页的文字）。

## 7. OpenRouter 的路由与价格视图

核对：2026-09-05

本节的文档、端点视图与零数据留存清单在 2026-11-09 重读；`:floor` 落到哪家端点的实测是 2026-09-24 的读数，此后没有重测；顶层价漂移的历史读数最早是 2026-09-05。

### 7.1 文档口径

OpenRouter 的默认路由不只看标价：默认路由综合有效价格、吞吐、首字延迟、限流、可靠性与工具调用的质量，按各家的份额加权随机选择一家（官方文档，2026-11-09；来源 26）。2026-09-24 读到的默认路由是另一种写法：先排除最近 30 秒内有明显故障的 provider，再按价格平方的倒数加权随机选择（官方文档，2026-09-24；来源 26）。

默认路由在下面几种情形下被绕开，原文“It is bypassed when you set `sort` (or a default provider sort in your account settings), use the `:floor` or `:nitro` shortcuts, set `order`, or use your own provider key.”（官方文档，2026-11-09；来源 26）。`:floor` 有两项作用：按价格排序，原文“Sorts all eligible endpoints by price”，与 `provider.sort` 设为 `"price"` 效果相同；将 flex 服务档的端点纳入候选，计费按实际服务的档位（官方文档，2026-11-09；来源 26）。不带后缀的 slug 走默认路由。请求体里的 `provider` 对象另可以写 `require_parameters`（只选支持请求里全部参数的端点）与 `data_collection`（取 `deny` 时排除会收集数据的端点）这类过滤条件，网关的 `requests.payload` 规则可以将它们写入发往 OpenRouter 的请求体；这两个字段的含义来源未经验证，没有记下 OpenRouter 文档的原文，可以阅读 provider-selection 一页核对。

prompt caching 文档写，带缓存的请求之后，后续请求被固定在同一个 provider 上，原文“Sticky sessions expire after **60 minutes** of inactivity. Each successful request resets the timer.”；这个机制只在 provider 的缓存读价低于普通输入价时启用，显式的 `provider.order` 会关闭这个机制（官方文档，2026-11-09；来源 26）。2026-09-24 至 2026-10-05 读到的固定时长是 10 分钟（官方文档，2026-09-24；来源 26）。文档没有写明 `:floor` 是否关闭这个机制，所以带缓存的真实多轮对话更不会每次都落到最低价的端点（推断）。

### 7.2 `:floor` 实际落到的端点

2026-09-24 的实测读取 generation 接口的 `provider_name` 与 `total_cost`（实测，2026-09-24；来源 27）：

- GLM 5.3 Flash 五次请求（四次经网关，一次直连 OpenRouter，带 `z-ai/glm-5.3-flash:floor`、请求体不带 `provider` 字段）落在 Relace 三次、Together 两次，端点视图里当时最便宜的 DeepInfra（0.075／0.25，不留存、在零数据留存列表里）一次也没有被选中；Together 被选中的两次里，Relace 没有被尝试。
- DeepSeek V4.1 Flash 落在 Alibaba，当时 Alibaba 按输入价排第七，DekaLLM、OpenInference、Relace、Morph、Sail、DeepInfra 都更便宜。
- Gemini 3.8 Flash 落在 Google AI Studio 的 flex 档，与文档一致。
- Muse Spark 1.3 contributor 只有 Meta 一个端点，`service_tier` 为 auto。

所有记录的 `provider_responses` 都只有一次尝试，`preset_id` 都为 null，计费与所落端点的标价相符；直连的对照同样落在 Relace，所以偏离最低价不是网关去除了 `:floor` 造成的。各端点的单价见 §9.2“`:floor` 落到的端点的单价”。

已经排除的解释有四种：

- 账户级的零数据留存过滤：Alibaba 不在零数据留存列表里，仍被选中。
- 数据留存过滤：留存提示的 Alibaba 被选中，不留存的 DeepInfra 没有被选中。
- 按 `discount` 字段之前的价格排序：那样 Wafer 与 InferenceNet 会排在 Relace 前面。
- 固定的忽略名单加严格排序：Relace 在 GLM 上被选中、在 DeepSeek 上被跳过，同形的请求在 Relace 与 Together 之间交替。

凡是写“严格的最低价路由”或者“`:floor` 落到的是 DeepSeek 自营端点”的说法，都与实测不符。`:floor` 为什么不落到端点视图里最便宜的端点，未核实，缺少选路的理由；账户级的 provider 偏好在接口里看不到。补证有三种办法：请求携带 `X-OpenRouter-Metadata: enabled` 头发送一条最小请求，OpenRouter 的 Router Metadata 文档说这个头会使响应返回候选端点与选中的理由，花费几美分；查看 OpenRouter 设置页里账户级的路由偏好；按 generation 接口抽样十条自然流量，统计落到的端点。2026-11-09 默认路由的文档已经改写，而 `:floor` 绕开默认路由，所以这次改写不改变上面的结论（推断）。

### 7.3 两个价格视图

顶层视图 `/api/v1/models` 每个模型只报告一组价格与一个聚合的上下文；官方模型文档写“`pricing` | Pricing from the top provider for this model”“`top_provider` | Configuration details for the primary provider”，没有说明 top provider 的选法（官方文档，2026-11-09；来源 26）。端点视图 `/api/v1/models/<slug>/endpoints` 按 provider 分列价格与上下文。两个视图是两套读数，顶层视图的代表价（下称顶层价）随 top provider 漂移（官方文档，2026-09-05 至 2026-11-09；来源 10）：

- GLM 5.3 Flash 的顶层价，2026-09-05、2026-09-20、2026-09-24 分别是 0.075／0.25、0.09／0.30（缓存读 0.018）、0.15／0.50（最后一次等于 CoreWeave，而端点列表的首行是 DeepInfra 的 0.075）；2026-10-05 是 0.15／0.50（缓存读 0.03），与 Together、Fireworks、Z.AI 等十几家端点同价，当天端点视图三十三行里按输入价最低的是 Relace 的 0.035／0.50，DeepInfra 仍是 0.075／0.25；2026-11-09 是 0.0335／0.083，等于按输入价最便宜的 Relace。
- DeepSeek V4.1 Flash 的顶层价，2026-09-20 是 0.15／0.60（缓存读 0.003），2026-09-24 是 0.10／0.50（等于 OpenInference 与 Relace），2026-10-05 是 0.30／1.20（缓存读 0.006，与 Baidu、Together、SiliconFlow、Parasail、Fireworks 同价），当天端点视图三十行里按输入价最低的是 Relace 的 0.003／2.40，Alibaba 在 15:50 UTC 是 0.15／0.60；2026-11-09 是 0.051／0.567，等于 Wafer 的 `wafer/us`，按输入价排第五。
- Gemini 3.8 Flash 的顶层价，2026-09-24 至 2026-10-05 是 0.75／3.75，2026-11-09 是 0.825／4.125，等于 Google Vertex 的 `google-vertex/us` 区域端点，高于同一模型的普通端点 0.75／3.75。
- 2026-09-24 两次读取端点视图时，Alibaba 的 DeepSeek Flash 端点价从 0.15／0.60 涨到 0.30／1.20。

顶层视图的代表价取自哪家端点，未核实：官方没有写 top provider 的选法，几次对照里代表价有时等于最便宜的端点，有时等于某家中间价位或区域的端点，从价格上分不出规则；同一时刻对照两个视图，才能知道代表价落在哪家。所以目录里的单价与请求所落端点的单价可能相差一倍以上。按输入价与按输出价排出的最低价端点可以不是同一家（2026-11-09 的实例见 §9.2“`:floor` 落到的端点的单价”）。

### 7.4 机器可读的字段

两个 JSON 视图都不带留存与训练的政策。模型页内嵌的数据逐端点携带 `dataPolicy`，键有 `training`、`trainingOpenRouter`、`retainsPrompts`、`retentionDays`、`canPublish`、`requiresUserIDs` 与条款的地址；`dataPolicy` 只在模型页内嵌的数据里，取证要阅读模型页，而不是各 provider 的条款页（转述，2026-11-08；来源 28）。`/api/v1/endpoints/zdr` 列出零数据留存的端点（官方文档，2026-11-09；来源 10）。

顶层视图另有 `reasoning.supported_efforts`、`supported_parameters`、`expiration_date`、`links`、`knowledge_cutoff`、`default_parameters` 与 `?sort=` 参数（官方文档，2026-11-09；来源 10）。generation 接口给出 `provider_name`、`service_tier`、`native_tokens_reasoning`、`total_cost` 与 `provider_responses`，可以用来核对一次请求实际落到哪里、花了多少（实测，2026-09-24；来源 27）。

## 8. 缓存保留口径

核对：2026-11-08

本节只写各来源的官方口径；经网关时实测的保留边界不在本档案里。

### 8.1 Codex

OpenAI 的 prompt caching 文档对 GPT-5.6 及之后的型号写，在 Responses API 里以 `prompt_cache_options.ttl` 选择最短的保留期：`"30m"`（缺省）保证至少 30 分钟，`"12h"` 保证至少 12 小时；原文“OpenAI may retain entries longer than the requested minimum”，“A 30-minute read refreshes coverage to at least 30 minutes after that read.”（官方文档，2026-11-09；来源 25）。GPT-5.5 只支持 `"24h"`，原文“Typically around 30 minutes, up to 24 hours”；更早的型号可选 `in_memory` 与 `"24h"`，`in_memory` 的原文是“Entries typically remain active for around 5 to 10 minutes of inactivity, up to one hour.”（官方文档，2026-11-09；来源 25）。同一文档还写“On GPT-5.6 and later, OpenAI handles cache routing automatically; the key is not needed to optimize caching.”（官方文档，2026-11-09；来源 25）。缓存写入的计价见 §9.6“OpenAI API 的价格”。

网关的 Claude 到 Codex 的转换会去除这些字段，ChatGPT 订阅通道没有单独的口径；这一句的取证没有记下日期与版本，在 v8 上也没有核对，未核实，缺少现行版本转换代码的读数，可以阅读 CLIProxyAPI 的源码查证。

### 8.2 Antigravity

Gemini 2.5 及更新的型号缺省开启隐式缓存，原文“Implicit caching is enabled by default for all Gemini 2.5 and newer models.”，官方缓存页没有写明隐式缓存的保留时长；显式缓存的保留时长可以配置，缺省 1 小时，原文“If not set, the TTL defaults to 1 hour.”（官方文档，2026-11-08；来源 29）。同一页另写“The **Interactions API** only supports implicit caching. Explicit caching (manually creating and managing cache objects) is not supported in the Interactions API, or for Gemini 4 Argon and onward.”（官方文档，2026-11-08；来源 29）。OpenRouter 的文档写 Gemini 的缓存“the TTL is on average 3-5 minutes, but will vary.”（官方文档，2026-11-09；来源 26）。Antigravity 通道没有公开的口径。

### 8.3 OpenRouter、DeepSeek 与并行智算云

OpenRouter 自身不缓存，透传各 provider 的策略，没有统一的口径；它的 sticky routing 在 60 分钟不活动之后过期（§7.1“文档口径”）。经 OpenRouter 使用 OpenAI 的显式缓存时，30 分钟保留期的写入按输入价的 1.25 倍计、12 小时的按 2.5 倍计（官方文档，2026-11-09；来源 26）。

DeepSeek 的硬盘上下文缓存缺省开启、自动命中，没有硬性的保留期，原文“Once the cache is no longer in use, it will be automatically cleared, usually within a few hours to a few days.”（官方文档，2026-11-09；来源 11）。

并行智算云没有公开的口径。

## 9. 易变的读数

核对：2026-09-05

本节的读数各注日期，最早的是 2026-09-05 的 OpenRouter 顶层价。单价一律是每百万 token 的美元数，并行智算云与 DeepSeek 中文页是人民币元；OpenRouter 的读数由每 token 单价乘以 1e6 折算，四项依次是输入、输出、缓存读、缓存写，没有的项写“无”。

### 9.1 OpenRouter 顶层代表价

2026-11-09 的公开目录（官方文档，2026-11-09，08:15 UTC 前后；来源 10）：

| slug | 2026-11-09 |
| --- | --- |
| `openai/gpt-5.6-sol` | 4／20／0.4／5 |
| `openai/gpt-5.6-terra` | 2／12／0.2／2.5 |
| `openai/gpt-5.6-luna` | 0.2／1.2／0.02／0.25 |
| `openai/gpt-6-astra` | 10／50／1／12.5 |
| `openai/gpt-6-sol` | 2／10／0.2／2.5 |
| `openai/gpt-6-luna` | 0.1／0.5／0.01／0.125 |
| `openai/gpt-6.1-sol` | 2／10／0.1／2.5 |
| `openai/gpt-6.1-terra` | 1／5／0.05／1.25 |
| `google/gemini-3.1-pro-preview` | 2／12／0.2／0.375 |
| `google/gemini-3.8-flash` | 0.825／4.125／0.0825／0.0417 |
| `google/gemini-3.1-flash-lite` | 0.25／1.5／0.025／0.0833 |
| `google/gemini-3.5-flash-lite` | 0.30／2.50（其余两项没有记下） |
| `z-ai/glm-5.3-flash` | 0.0335／0.083／0.03／无 |
| `nvidia/nemotron-3-ultra-550b-a55b:free` | 0／0 |
| `meta/muse-spark-1.3-contributor` | 0.1／0.2／0.002／无 |
| `deepseek/deepseek-v4.1-flash` | 0.051／0.567／0.018／无 |
| `deepseek/deepseek-v4-pro` | 0.955／1.911／0.0796／无 |
| `moonshotai/kimi-k3` | 0.192／16／0.182／无 |
| `z-ai/glm-5.3` | 0.0699／1.4／0.0689／无 |
| `qwen/qwen3.8-flash` | 0.15／0.47／0.016／无 |

同日的细则：OpenAI 的八款都带 `pricing.overrides`，输入超过 272000 token 时输入、缓存读、缓存写为两倍、输出为 1.5 倍，例如 GPT-6 Astra 是 20／75／2／25；`google/gemini-3.1-pro-preview` 的 override 从 200000 token 起，输入与输出为 4／18。各 slug 的上下文：OpenAI 八款都是 1050000；GLM 5.3 Flash、Muse Spark、DeepSeek V4.1 Flash 与 Gemini 三款是 1048576；Nemotron free 是 1000000；`expiration_date` 都是 null（官方文档，2026-11-09；来源 10）。

2026-12-03 的读数，输入／输出（官方文档，2026-12-03；来源 10）：`openai/gpt-6.2-astra` 8／40，`openai/gpt-6.2-sol` 2／10，`openai/gpt-6-astra` 10／50，`openai/gpt-6.1-sol` 2／10，`openai/gpt-6.1-terra` 1／5，`openai/gpt-6-sol` 2／10，`openai/gpt-6-luna` 0.1／0.5；GPT-5.6 Sol 5／30，Terra 2／12，Luna 0.2／1.2；`gpt-6-chat-thinking` 在目录里没有条目；`google/gemini-4-carbon` 4／20，`google/gemini-4-neon` 3／15，`google/gemini-4-argon` 4／20，`google/gemini-4-hydrogen` 1.5／7.5，`google/gemini-3.8-flash` 0.825／4.125，`google/gemini-3.1-flash-lite` 0.25／1.5，`google/gemini-3.5-flash-lite` 0.3／2.5；`meta/muse-spark-1.3-contributor` 0.1／0.2，`meta/muse-spark-1.3` 1.25／4.25；`z-ai/glm-5.3-flash` 0.15／0.5，`deepseek/deepseek-v4.1-flash` 0.051／0.48，`deepseek/deepseek-v4.1-flash-1017` 0.02／0.2，`moonshotai/kimi-k3` 0.192／16，`z-ai/glm-5.3` 0.07／1.4，`qwen/qwen3.8-flash` 0.15／0.47，`deepseek/deepseek-v4-pro` 0.784／1.573。

更早的读数（官方文档，2026-09-24 与 2026-10-05；来源 10）：

- GPT-5.6 Sol：两次都是 2／10／0.2／2.5，当时 OpenAI API 的标价是 4／20。
- GLM 5.3 Flash：0.15／0.5／0.05 与 0.15／0.5／0.03；顶层的上下文 2026-09-24 是 1310720、2026-10-05 是 1048576，`top_provider.max_completion_tokens` 两次分别是 943718 与 943717。
- DeepSeek V4.1 Flash：0.1／0.5／0.01 与 0.3／1.2／0.006。
- Gemini 3.8 Flash：两次都是 0.75／3.75。
- 其余 OpenAI 与 Google 各款：与 2026-11-09 相同。

另有一组 2026-10-13T09:11:47Z 抓取的目录单价，四项依次是输入、输出、缓存读、缓存写（实测，2026-11-09 读取；来源 32）：`openai/gpt-5.6-sol` 2／10／0.2／2.5，`openai/gpt-5.6-terra` 2／12／0.2／2.5，`openai/gpt-5.6-luna` 0.2／1.2／0.02／0.25，`openai/gpt-6-astra` 10／50／1／12.5，`google/gemini-3.1-pro-preview` 2／12／0.2／0.375，`google/gemini-3.8-flash` 0.75／3.75／0.075／0.0417，`google/gemini-3.1-flash-lite` 0.25／1.5／0.025／0.0833，`z-ai/glm-5.3-flash` 0.0261／0.90／0.0108／无，`nvidia/nemotron-3-ultra-550b-a55b:free` 0／0，`meta/muse-spark-1.3-contributor` 0.1／0.2／0.002／无，`deepseek/deepseek-v4.1-flash` 0.0441／0.63／0.0054／无，`deepseek/deepseek-v4-pro` 0.955／1.911／0.0796／无，`moonshotai/kimi-k3` 0.73／13.5／0.55／无，`z-ai/glm-5.3` 0.079／4.8／0.059／无，`qwen/qwen3.8-flash` 0.15／0.47／0.016／无。

`openai/gpt-5.6-sol` 在 2026-11-09 是 4／20，2026-12-03 已是 5／30，与 2026-12-07 OpenAI API 的标价相同（§9.6“OpenAI API 的价格”）。

### 9.2 `:floor` 落到的端点的单价

2026-09-24 实测落到的端点与当天的单价，输入／输出／缓存读（实测，2026-09-24；来源 27）：

| 路由 | 落到的端点 | 当天的单价 |
| --- | --- | --- |
| GLM 5.3 Flash | Relace 或 Together | 0.10／0.36／0.02 或 0.15／0.50／0.03 |
| DeepSeek V4.1 Flash | Alibaba | UTC 14 至 24 点 0.15／0.60／0.015，UTC 0 至 14 点 0.30／1.20／0.03 |
| Gemini 3.8 Flash | Google AI Studio 的 flex 档 | 0.375／1.875／0.0375 |
| Muse Spark 1.3 contributor | Meta | 与顶层价相同 |

2026-10-05 没有重测落到哪个端点；当天端点视图里 Relace 的 GLM 价是 0.035／0.50／0.0232，Together（GLM）0.15／0.50／0.03，Alibaba（DeepSeek，15:50 UTC）0.15／0.60／0.015，Google AI Studio 的 flex 档 0.375／1.875／0.0375，Meta 0.1／0.2／0.002（官方文档，2026-10-05；来源 10）。

同一批端点在 2026-11-09 端点视图里的单价（官方文档，2026-11-09；来源 10）：

| 路由 | 端点 | 2026-11-09 的单价 |
| --- | --- | --- |
| GLM 5.3 Flash | Relace（`relace/fp4`） | 0.0335／0.083／0.03 |
| GLM 5.3 Flash | Together | 0.15／0.50／0.03 |
| DeepSeek V4.1 Flash | Alibaba | UTC 0 至 14 点 0.15／0.60／0.015，UTC 14 至 24 点 0.075／0.30／0.0075 |
| Gemini 3.8 Flash | Google AI Studio 的 flex 档 | 0.375／1.875／0.0375 |
| Muse Spark 1.3 contributor | Meta | 0.1／0.2／0.002 |

2026-11-09 各端点视图的行数与最便宜的端点（官方文档，2026-11-09；来源 10）：

- GLM 5.3 Flash 41 行，按输入价与按输出价最便宜的都是 Relace（`relace/fp4`），2026-09-24 最便宜的 DeepInfra 这时的价格是 0.15／0.50。
- DeepSeek V4.1 Flash 39 行，按输入价最便宜的是 Relace（`relace/fp4`，0.006／0.50），按输出价最便宜的是 DeepInfra 的 flex 档（0.112／0.336）。
- Gemini 3.8 Flash 7 行，最便宜的是 Google Vertex 与 Google AI Studio 的 flex 档（0.375／1.875）。
- Muse Spark 1.3 contributor 与 Nemotron free 各 1 行。

按 2026-09-24 实测落到的端点比较：Gemini 3.8 Flash 的顶层价 0.75／3.75 约为 flex 档价格的两倍；DeepSeek V4.1 Flash 落在 Alibaba 时，Alibaba 在 2026-11-09 的输入价（0.075 至 0.15）高于同日的顶层价 0.051，按顶层价折算的输入费用偏低（推断，依据是上面三张表与 §9.1“OpenRouter 顶层代表价”）。

### 9.3 Codex credits 费率

Standard 速度下每百万 token 的 credits（官方文档，2026-11-09；来源 20）：

| 型号 | 输入 | 缓存输入 | 输出 |
| --- | --- | --- | --- |
| GPT-6 Astra | 250 | 25 | 1,250 |
| GPT-6.1 Sol | 50 | 2.5 | 250 |
| GPT-6.1 Terra | 25 | 1.25 | 125 |
| GPT-6 Sol | 50 | 5 | 250 |
| GPT-6 Luna | 2.5 | 0.25 | 12.5 |
| GPT-5.6 Sol | 100 | 10 | 500 |
| GPT-5.6 Terra | 50 | 5 | 300 |
| GPT-5.6 Luna | 5 | 0.5 | 30 |
| Daybreak Blue | 100 | 10 | 500 |
| Daybreak Red | 312.5 | 31.25 | 1,875 |
| GPT-Rosalind-Research | 125 | 12.5 | 625 |

Codex 定价页载明“GPT-5.6 Sol, Terra, and Luna rates remain unchanged.”，表下载明“A typical GPT-5.6 Sol task may use 2-15 credits.”（官方文档，2026-11-09；来源 20）。企业 credits 费率卡与上表各行相同，另列 GPT-6 Astra Law、GPT-6 Rosalind Research 等受限的型号，并载明“A typical Codex task using GPT-6.1 Sol may consume between 2 and 15 credits per task.”（官方文档，2026-11-09；来源 23）。2026-09-24 与 2026-10-05 读到的同名六行与上表相同，GPT-6.1 Sol 于 2026-10-05 首次出现，GPT-6.1 Terra 在 2026-11-09 首次读到（官方文档，2026-09-24 与 2026-10-05；来源 20）。GPT-6.2 两款的 credits 费率，未取得。

### 9.4 DeepSeek 官方价

英文定价页，每百万 token 美元（官方文档，2026-11-09；来源 11）：

| 上游名 | 模型版本 | 峰时 缓存命中／未命中／输出 | 谷时 缓存命中／未命中／输出 |
| --- | --- | --- | --- |
| `deepseek-flash` | DeepSeek-V4.1-Flash-1017 | 0.006／0.3／1.2 | 0.003／0.15／0.6 |
| `deepseek-v4-pro` | DeepSeek-V4-Pro-0813 | 0.044／1.32／3.96 | 0.022／0.66／1.98 |

中文定价页以人民币标价，每百万 token，峰时与谷时在中文页称“高峰时段”与“空闲时段”：Flash 峰时 0.04／2／8 元、谷时 0.02／1／4 元；V4 Pro 峰时 0.30／9.0／27.0 元、谷时 0.15／4.5／13.5 元（官方文档，2026-11-09；来源 11）。另有 Search 与 Fetch 两个接口按成功请求计费，每千次 0.75 美元（中文页 5 元）。2026-09-24、2026-10-05 与 2026-12-03 的美元价与上表相同，2026-10-05 之前 Flash 的模型版本写作 DeepSeek-V4.1-Flash（官方文档，2026-09-24 至 2026-12-03；来源 11）。

### 9.5 并行智算云标价

2026-09-14 详情页的读数，人民币元每百万 token（官方文档，详情页的文字由项目负责人提供，2026-09-14；来源 14）：

| 上游模型 | 输入、输出、缓存输入 | 平台标称的上下文 |
| --- | --- | --- |
| Kimi-K3 | 20、100、2 | 1000K |
| GLM-5.3 | 8、28、2 | 1000K |
| GLM-5.3-Flash | 0.80、2.80、0.23 | 1000K |
| Qwen3.8-Max | 12、36、1.5 | 1000K |
| Qwen3.8-Flash | 1、3、0.1 | 1000K |
| DeepSeek-V4.1-Flash | 2、8、0.04 | 1000K（另有 10000K 的写法，未核实，见 §3.5“并行智算云与北龙超云”） |

详情页的“缓存输出”等于普通输出价；平台另列图片与视频的输入、输出价，与文本同价或者为零。GLM-5.3-Flash 的三项价格是 2026-09-01 读数（0.4、1.4、0.115）的两倍；GLM-5.3 的条目在 2026-09-14 重新发布。详情页要登录，2026-09-14 之后没有重读。北龙超云的标价没有读数。

同一模型跨来源的输入与输出价，各按原币种：DeepSeek V4.1 Flash 在 DeepSeek 直连峰时 0.30 与 1.20 美元、谷时减半，在并行智算云 2 与 8 元、不分时段；GLM 5.3 Flash 在并行智算云 0.80 与 2.80 元；两款在 OpenRouter 上的价格见 §9.1“OpenRouter 顶层代表价”与 §9.2“`:floor` 落到的端点的单价”。

### 9.6 OpenAI API 的价格

2026-12-07 的 API 定价页，Standard 档、短上下文（输入不超过 272K token），每百万 token 美元（官方文档，2026-12-07；来源 24）：

| 型号 | 输入 | 缓存输入 | 输出 |
| --- | --- | --- | --- |
| GPT-6.2 Astra | 8.00 | 0.40 | 40.00 |
| GPT-6.2 Sol | 2.00 | 0.10 | 10.00 |
| GPT-6 Astra | 10.00 | 1.00 | 50.00 |
| GPT-6.1 Sol | 2.00 | 0.10 | 10.00 |
| GPT-6.1 Terra | 1.00 | 0.05 | 5.00 |
| GPT-6 Sol | 2.00 | 0.20 | 10.00 |
| GPT-6 Luna | 0.10 | 0.01 | 0.50 |
| GPT-5.6 Sol | 5.00 | 0.50 | 30.00 |
| GPT-5.6 Terra | 2.00 | 0.20 | 12.00 |
| GPT-5.6 Luna | 0.20 | 0.02 | 1.20 |

GPT-5.6 Sol 的模型页在 2026-12-07 同样给出 5／0.5／30，并写“Prompts with >272K input tokens are priced at 2x input and 1.5x output for the full request.”与“Cache writes cost 1.25× the uncached input rate for a 30-minute lifetime and 2.5× for a 12-hour lifetime.”；页面上没有促销价的句子（官方文档，2026-12-07；来源 24）。2026-11-09 的定价页里 GPT-5.6 Sol 是 4／0.40／20，当时页面写明这是促销价；其余几款与上表相同（官方文档，2026-11-09；来源 24）。

2026-11-09 读到的计价细则，2026-12-07 只按摘要重读、没有逐句核对（官方文档，2026-11-09；转述，2026-12-07；来源 24、25）：

- 2026-11-09 表里的八款（GPT-6、GPT-6.1、GPT-5.6 各款）上下文窗口都是 1,050,000 token，最大输出 128,000 token。
- 输入超过 272K token 的请求，整个请求按两倍的输入价与缓存价、1.5 倍的输出价计费；2026-11-09 的长上下文一档依次是：GPT-6 Astra 20／2／75，GPT-6.1 Sol 4／0.20／15，GPT-6.1 Terra 2／0.10／7.5，GPT-6 Sol 4／0.40／15，GPT-6 Luna 0.20／0.02／0.75，GPT-5.6 Terra 4／0.40／18，GPT-5.6 Luna 0.40／0.04／1.8（输入／缓存输入／输出）。
- 缓存写入：GPT-5.6 及之后的型号，30 分钟保留期的写入按未缓存输入价的 1.25 倍，12 小时的按 2.5 倍；2026-11-09 表里 30 分钟与 12 小时的写入价依次是 GPT-6 Astra 12.5、25，GPT-6.1 Sol 2.5、5，GPT-6.1 Terra 1.25、2.5，GPT-6 Sol 2.5、5，GPT-6 Luna 0.125、0.25，GPT-5.6 Terra 2.5、5，GPT-5.6 Luna 0.25、0.50。
- 缓存读：按输入价的 0.1 倍，GPT-6.1 Sol 与 GPT-6.1 Terra 按 0.05 倍，与保留期无关；2026-12-07 的表里 GPT-6.2 两款的缓存输入同样是输入价的 0.05 倍。
- Batch 按 Standard 价的一半计费；Flex 原来也是一半，2026-12-07 的页面写“Flex remains available on the models listed here as we wind down the beta.”，由此推断新型号不再提供 Flex（推断）。
- Fast 按两倍计费，GPT-5.6 Sol 当时的 Fast 是 8／40；定价页载明“Priority processing was renamed Fast mode on July 30, 2026.”。
- Ultrafast：2026-11-09 只列 GPT-6 Astra 与 GPT-6.1 Sol，按六倍计费，分别是 60／300 与 12／60；2026-12-07 的页面对 GPT-6.2 Astra 与 Sol 写“Ultrafast costs 3 times the Standard rate through February 28, 2027, and 6 times the Standard rate starting March 1, 2027”（官方文档，2026-12-07，网页抓取工具的截取，原句更长；来源 24）。
- 数据驻留的区域端点与 FedRAMP 端点，对 2026-03-05 及之后发布的型号加收 10%；2026-12-07 的页面另写 Private Inference 加收 40%。
- 知识截止日期：GPT-6 Astra 与 GPT-6.1 Sol 为 Apr 30, 2026；GPT-6 Sol 为 Apr 20, 2026；GPT-6 Luna 为 May 18, 2026；GPT-6.1 Terra 为 Jun 01, 2026；GPT-5.6 三款为 Feb 16, 2026（官方文档，2026-11-09；来源 24）。
- 同一页 2026-12-07 另有一句与本档案的型号无关的促销：“GPT-6.1 Sol Healthcare promotional pricing is available at least through December 31, 2026.”。

2026-09-24 与 2026-10-06 读到的是七款（没有 GPT-6.1 Terra）：输入、缓存输入与输出价与 2026-11-09 相同；当时的细则只写 GPT-6 三款的长上下文输入价与缓存价按两倍计费，缓存写入只有一档（输入价的 1.25 倍），Ultrafast 只列 GPT-6 Astra（官方文档，2026-09-24 与 2026-10-06；来源 24）。

### 9.7 目录的计数

| 对象 | 读数 | 早先的读数 |
| --- | --- | --- |
| OpenRouter 公开目录 | 2026-12-03：465 条；2026-11-08：461 条 | 2026-10-05：466 条；2026-09-24：456 条 |
| 上游注册表 antigravity 节 | 2026-12-03：15 条 | 2026-11-08：11 个；2026-10-05：14 个 |
| 上游注册表 codex-plus、codex-pro、codex-team 节 | 2026-11-08：各 10 个 | 2026-10-05：各 9 个 |
| 上游注册表 codex-free 节 | 2026-11-08：6 个 | 2026-10-05：5 个 |
| 网关模型定义，Codex 通道 | 2026-11-29：12 个文本型号，另有 8 个 `gpt-image-*`（CLIProxyAPI 8.1.8） | 2026-11-08：15 个，其中 5 个是 `gpt-image-*`（7.3.20）；2026-09-24：13 个（7.3.2） |
| 网关模型定义，Antigravity 通道 | 2026-11-29：15 个（8.1.8） | 2026-11-08：11 个；2026-09-24：12 个 |
| Codex 客户端目录 | 2026-11-08：10 个型号（0.167.0） | 2026-10-05：10 个（0.160.0）；2026-09-23：9 个（0.155.0） |
| 并行智算云 `/v1/models` | 2026-11-08：82 个 id | 2026-09-24：97 个 |

读数的出处：OpenRouter 目录（官方文档；来源 10）；上游注册表（源码，提交 `8e990d32` 与 `f8956d44`；来源 4）；网关的模型定义（实测；来源 5）；Codex 客户端目录（实测；来源 6）；并行智算云（实测；来源 13）。

## 来源

1. 官方文档：Codex 模型页 `curl -sSL https://learn.chatgpt.com/docs/models.md`，按型号 id 检索，2026-11-08；同一页以网页抓取工具重读（转述），2026-12-03；早先的读数 `https://developers.openai.com/codex/models.md`，2026-10-05。
2. 转述：Codex 变更说明 `https://learn.chatgpt.com/docs/changelog`（`.md` 地址返回 404，取渲染后的 HTML 去掉标签之后检索），2026-11-08。
3. 官方文档：`curl -sSL https://developers.openai.com/api/docs/models/<id>.md`，id 为 `gpt-6.1-sol`、`gpt-6.1-terra`、`gpt-6-astra`、`gpt-6-sol`、`gpt-6-luna`、`gpt-5.6-sol`、`gpt-5.6-terra`、`gpt-5.6-luna`；`https://developers.openai.com/api/docs/deprecations.md` 按 `gpt-5\.5|gpt-5\.6` 检索；2026-11-08。
4. 源码：上游模型注册表 `gh api repos/router-for-me/models/contents/models.json --jq .content | base64 -d`，`jq` 取各节的 `id`、`display_name`、`context_length`、最大输出与 `thinking.levels`，2026-11-08（最近的提交 `8e990d32`）与 2026-12-03（最近的提交 `f8956d44`，2026-12-02T12:55:25Z）；提交历史 `gh api 'repos/router-for-me/models/commits?path=models.json&since=2026-10-05T00:00:00Z'` 与 `gh api repos/router-for-me/models/commits/9c4717a4`，2026-11-08。
5. 实测：网关管理接口的模型定义（两个订阅通道）与 `/v1/models`，只输出 id、显示名、上下文与档位，不输出账户字段；CLIProxyAPI 7.3.2（2026-09-24）、7.3.20（2026-11-08）、8.1.8（2026-11-29 与 2026-12-05）；另读网关日志里 2026-08-25 至 2026-09-24 的告警与错误摘要（2026-09-24，CLIProxyAPI 7.3.16）；原始记录不随仓库保存，读数以本档案为准。
6. 实测：Codex CLI 写在其配置目录里的模型目录缓存 `models_cache.json`，`jq` 读 `fetched_at`、`client_version` 与各型号的 `slug`、`description`、`visibility`、`additional_speed_tiers`、`service_tiers`、`context_window`、`max_context_window`、`available_access_programs`；`client_version` 0.155.0（2026-09-23）、0.160.0（2026-10-05）、0.167.0（2026-11-08）。
7. 实测：经网关对 Codex 订阅通道的三次大请求（GPT-6 Luna、GPT-6.2 Sol、GPT-6.2 Astra），输入开头放暗号、末尾请模型复述，2026-12-05，CLIProxyAPI 8.1.8；原始记录不随仓库保存。
8. 官方文档：`https://ai.google.dev/gemini-api/docs/models.md`，2026-11-08；同一页（301 跳转到 `https://aistudio.google.com/docs/models`）以网页抓取工具重读（转述），2026-12-03。
9. 源码：CLIProxyAPI v7.3.20 的 `config.example.yaml` 第 863 至 864 行；`gh api 'search/code?q=gemini-pro-agent+repo:router-for-me/CLIProxyAPI'`；2026-11-08。
10. 官方文档：OpenRouter 公开目录 `curl -sS https://openrouter.ai/api/v1/models`（`jq` 取条数与各 slug 的 `pricing`、`pricing.overrides`、`context_length`、`top_provider`、`reasoning.supported_efforts`、`supported_parameters`、`expiration_date`、`architecture.input_modalities`），端点视图 `https://openrouter.ai/api/v1/models/<slug>/endpoints` 与 `https://openrouter.ai/api/v1/endpoints/zdr`；顶层价 2026-09-05、2026-09-20；2026-09-24 读取，2026-10-05 重读；2026-11-08、2026-11-09（08:15 UTC 前后）、2026-12-03 与 2026-12-05。
11. 官方文档：`https://api-docs.deepseek.com/quick_start/pricing.md`、`https://api-docs.deepseek.com/zh-cn/quick_start/pricing.md`、`https://api-docs.deepseek.com/updates.md`、`https://api-docs.deepseek.com/guides/kv_cache.md`，2026-11-08 至 2026-11-09；早先的读数 2026-09-24 与 2026-10-05；定价页以网页抓取工具重读（转述），2026-12-03。
12. 实测：直连 DeepSeek 的 `GET https://api.deepseek.com/models`，只输出型号的字段；对 Anthropic 兼容端点的 `GET https://api.deepseek.com/anthropic/v1/models`（HTTP 404）；2026-11-08。
13. 实测：并行智算云 `llmapi.paratera.com` 的端点指纹、双协议往返、七个模型的 `reasoning_effort` 穷举与 Anthropic 路径的 `budget_tokens` 读数，2026-09-01；上游返回 403 后网关冷却期间与冷却结束后的探测，2026 年 9 月；不带 key 的 `curl -sS -m 20` 三条（`GET https://llmapi.paratera.com/v1/models`、`POST` 同一路径与一个不存在的路径）与 `/v1/models` 的 id 清单，2026-11-08；`llmapi.blsc.cn` 与 `llmapi.paratera.com` 的公共 DNS 解析、不带 key 的 `/v1/models` 应答与证书，北龙超云 `/v1/models` 的 id 清单，以及北龙超云发起方的公开资料（转述），2026-12-05。
14. 官方文档：并行智算云模型广场详情页的文字（需登录，页面文字由项目负责人提供），2026-09-14。
15. 实测：经网关的逐档采样（Codex gpt-5.6-sol 与 gpt-5.6-luna、OpenRouter 与并行智算云的 GLM、Antigravity `gemini-3.8-flash-high`），CLIProxyAPI 7.3.16，2026-09-24；DeepSeek 声明 `thinking.levels` 前后的逐档采样与 Antigravity 自造档位名的 400，2026-08-22；OpenRouter 四条 `:floor` 路由逐档 19 次请求，2026-09-03；`claudex probe` 对十款 Codex 模型的探测，claudex 0.5.0，CLIProxyAPI 8.1.8，2026-12-06。
16. 源码：CLIProxyAPI 7.3.16（`c404af96`）的 thinking 链路，2026-09-24；`v7.3.16...v7.3.20` 的 compare 补丁里 `internal/thinking/apply.go` 的改动，2026-10-02。
17. 源码：`openai/codex` 的 `rust-v0.166.0` 与 `rust-v0.167.0`，`codex-rs/core/src/config/mod.rs`、`codex-rs/protocol/src/config_types.rs`、`codex-rs/features/src/lib.rs`；`gh api 'repos/openai/codex/releases?per_page=5'`；`gh api repos/openai/codex/issues/14204 --jq '.state'`；2026-11-08。
18. 转述：Tarquinen/codex-fast-tier-repro 的 README；openai/codex #14204 与 #30413；CLIProxyAPI #3411；2026-09-15 前后读取。
19. 源码：CLIProxyAPI v7.3.2 的 `codex_executor_request.go`、`helps/payload_helpers.go` 与模型 updater；Codex CLI `rust-v0.154.0` 的 `core/src/config/mod.rs`；2026-09-15 至 2026-09-24。
20. 官方文档：`curl -sSL https://learn.chatgpt.com/docs/agent-configuration/speed.md` 与 `curl -sSL https://learn.chatgpt.com/docs/pricing.md` 全文，2026-11-08 至 2026-11-09；早先的读数 `https://developers.openai.com/codex/speed.md` 与同一定价页，2026-09-24 读取、2026-10-05 重读；CLIProxyAPI releases API 的 v7.3.3 到 v7.3.15 发布说明，2026-09-24。
21. 实测：经网关的 Fast 测速，标准组与 Fast 组交替、读解码阶段的字符率：gpt-5.6-sol 与 gpt-6-astra 三轮 A/B 与 Codex CLI 0.154.0 的 `codex exec` 对照，CLIProxyAPI 7.3.2，2026-09-15；以 Claude Code 2.1.280 经网关对 gpt-5.6-sol 的复测，2026-09-23；GPT-6.2 Sol 与 GPT-6.1 Sol 各 5 轮交替，effort low，约 560 输出 token，CLIProxyAPI 8.1.8，2026-12-05；原始记录不随仓库保存。
22. 源码：CLIProxyAPI tag `v8.1.8` 的 Antigravity 执行器（四份源文件，文件名未摘录）与应答翻译里 `service_tier` 的写法，2026-12-05；Gemini API Priority 的说明为同日的转述，网址未记下。
23. 官方文档：OpenAI 帮助中心的三页，以有界面的浏览器取得正文：`https://help.openai.com/en/articles/12642688`（个人计划的 credits 说明）、`https://help.openai.com/en/articles/11481834-chatgpt-rate-card-business-enterpriseedu-credit-based-pricing`、`https://help.openai.com/en/articles/20001415-chatgpt-rate-card-enterprise-token-based-pricing`，2026-11-09；企业费率卡的早先读数，2026-09-05；企业 token 计价费率卡，2026-09-15。
24. 官方文档：OpenAI API 定价页 `curl -sSL https://developers.openai.com/api/docs/pricing.md`，2026-11-09；以网页抓取工具读 Standard 表的 GPT-6.2 两行，2026-11-23；以网页抓取工具读 `https://platform.openai.com/docs/pricing`（301 跳转到 `https://developers.openai.com/api/docs/pricing`）的 Standard 表与促销、Ultrafast 的句子，以及 `https://developers.openai.com/api/docs/pricing.md` 的摘要，2026-12-07；以网页抓取工具读 `https://developers.openai.com/api/docs/models/gpt-5.6-sol` 的计价句子、单价与上限，2026-12-07；早先的读数 2026-09-24 与 2026-10-06。
25. 官方文档：`curl -sSL https://developers.openai.com/api/docs/guides/prompt-caching.md`，2026-11-08 读取，2026-11-09 重读。
26. 官方文档：`https://openrouter.ai/docs/guides/routing/model-variants/floor.md`、`https://openrouter.ai/docs/guides/routing/provider-selection.md`、`https://openrouter.ai/docs/guides/overview/models.md`、`https://openrouter.ai/docs/guides/best-practices/prompt-caching.md`，2026-11-09（prompt-caching 一页 2026-11-08 另读）；早先的读数 2026-09-24，2026-10-05 重读（只按句子检索）。
27. 实测：经网关与直连 OpenRouter 两条路径共发送 20 条最小请求，另有 8 条 `GET /api/v1/generation?id=` 查询。独立复查时核对了其中 7 条 generation 记录，并重新读取端点视图，2026-09-24；按带冒号的 id 写的四个级别经网关的在线探测与 `-p` 冒烟，2026-09-28。
28. 转述：OpenRouter 模型页 `https://openrouter.ai/<slug>` 内嵌数据里逐端点的 `dataPolicy`，并与端点视图的 `provider_name` 对照，2026-11-08。
29. 官方文档：`https://ai.google.dev/gemini-api/docs/caching.md` 与 `https://ai.google.dev/gemini-api/docs/caching.md?generate-content=true`，2026-11-08。
30. 源码：claudex 0.5.1 的 `src/claudex/lineup.py`（`_parse_price`、`_catalog_from_cache`、`RESERVE_DEFAULT`）与 `src/claudex/statusline.py`（`_response_cost`），以及 README 第 5.3、7 节，2026-12-07。
31. 项目负责人确认：Codex 通道档位幅度的结论是“幅度小、方向一致”，2026-09-29。
32. 实测：一份在 2026-10-13T09:11:47Z 抓取的 OpenRouter 公开目录的缓存，`jq` 读各 slug 的 `pricing`，2026-11-09；缓存不随仓库保存，读数以本档案为准。
33. 官方文档：`https://learn.chatgpt.com/docs/agent-configuration/speed` 的 Fast 与 Ultrafast 说明，以及 `https://learn.chatgpt.com/docs/pricing` 的 Speed multipliers 和 Token rates 表，2026-12-19。
34. 源码：`src/claudex/lineup.py` 的目录与缓存解析、`src/claudex/launch.py` 的模型价格记录和 `src/claudex/statusline.py` 的主对话计价，2026-12-19。
