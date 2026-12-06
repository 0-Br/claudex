# CLIProxyAPI v8：claudex 用到的配置与接口

本档案记载 CLIProxyAPI（以下简称网关）v8 的配置布局、推理档位的处理、`requests.payload` 规则与管理接口，以及几个订阅额度与余额的上游接口和 OpenRouter 公开模型目录的应答形状。网关是一个将多种上游包装成 OpenAI、Claude、Codex 兼容接口的代理程序；读数出自网关的源码、官方文档与示例配置，以及在一个临时网关进程与假上游上的实验。各节回答下面的问题：

- §1“要点”：哪些行为已经实测，哪些只有文档，哪些没有核实。
- §2“读数怎样得到”：实验的形态，文档与源码取自哪里。
- §3“配置的布局、写回与热加载”：网关读取哪种布局，什么时候改写配置文件，改动之后多久生效，日志写在哪里。
- §4“生成的配置用到的键”：v8 布局里的服务、鉴权、来源组与模型条目各写在哪个键下。
- §5“推理档位：`thinking.levels` 与网关的夹紧”：模型条目怎样声明档位，不受支持的档位到达上游时变成什么。
- §6“`requests.payload` 的规则”：`override` 与 `filter` 规则按什么匹配、在什么时候作用。
- §7“管理接口与 `/v1/models` 的应答形状”：模型定义、凭据清单、`requests/api-call` 与 `/v1/models` 各返回什么。
- §8“订阅额度与余额的上游接口”：Codex 的用量接口、Antigravity 的额度汇总与 OpenRouter 的 credits 返回什么。
- §9“OpenRouter 的公开模型目录”：目录条目的上下文长度、单价、推理档位与转载的 Artificial Analysis 指数写在哪里。
- §10“易变的读数”：计数与时长一类的读数。

Claude Code 一侧怎样对待网关的模型 id、启动设置与状态栏的输入不在本档案里，见调研档案“Claude Code 在专用启动设置与视图目录下的行为”。先读 §1“要点”。

## 1. 要点

核对：2026-12-02

- 网关同时接受 v8 与旧的配置布局；启动时会改写配置文件：明文的管理密钥换成 bcrypt 哈希，缺少 `server.server-id` 时生成一个并写入（§3“配置的布局、写回与热加载”）。
- 配置文件被就地覆写或者被改名替换之后，网关都在一秒之内热加载（§3“配置的布局、写回与热加载”）。
- 模型条目的 `thinking.levels` 决定档位的命运：写全五档时五档都原样到达上游；只写一部分时，OpenAI 兼容与 Codex 两组将不受支持的档位夹到不超过它的最高一档，Claude 一组以 400 拒绝；不写时 OpenAI 兼容一组只认三档、Codex 一组不发档位、Claude 一组删去思考与档位（§5“推理档位：`thinking.levels` 与网关的夹紧”）。
- `requests.payload` 的 `override` 与 `filter` 规则按带来源前缀的 id 或上游的模型名、协议、请求头与转换之后的请求体匹配，在网关自己的夹紧与校验之后作用；按请求头加 `service_tier` 的规则在 Codex 的 API key 来源上成立（§6“`requests.payload` 的规则”）。
- 管理接口给出每个订阅通道的模型定义与凭据清单，凭据清单里带有网关最近一次从上游响应头记下的额度信号；`requests/api-call` 以已存的凭据代发任意请求，上游的应答体以字符串返回（§7“管理接口与 `/v1/models` 的应答形状”）。
- 订阅来源（经 OAuth 登录的 Codex 与 Antigravity）上档位怎样夹紧、`service_tier` 的规则是否起作用，未核实；启动时写回配置文件是否保持 inode 不变，同样未核实；各条写在 §3.2“写回”、§5.4“订阅来源”与 §6“`requests.payload` 的规则”的末尾。

## 2. 读数怎样得到

核对：2026-11-29

实验的形态是“临时网关进程加假上游”：在一个临时目录（下文写作 `<临时目录>`）里写一份 v8 布局的配置，监听随机的回环端口，凭据目录与缓存库也在临时目录里，并打开 `observability.logs.debug`；以 `cli-proxy-api -config <临时目录>/config.yaml -local-model` 拉起网关，进程的环境只有 `HOME`、`PATH`、`WRITABLE_PATH` 与指向不通端口的代理变量。`api-keys` 下 `openai-compatibility`、`claude`、`codex` 三组各配一个来源，上游都指向同一进程里的假上游；经网关的 `/v1/messages?beta=true` 发出 Claude 格式的流式请求，读取假上游收到的请求体（实测，2026-12-01，CLIProxyAPI 8.1.8；来源 5）。下文将三组分别称为 OpenAI 兼容一组、Claude 一组与 Codex 一组；Codex 一组是 Codex 的 API key 来源，不是经 OAuth 登录的订阅来源。

管理接口的形状另有一次只读的读数：对一个运行中的 8.1.8 网关的管理接口发 `GET`，只输出键名与类型（实测，2026-12-01，CLIProxyAPI 8.1.8；来源 6）。

文档指仓库 `router-for-me/CLIProxyAPIDocs` 里 `docs/en/` 下的英文源文件，这个仓库的默认分支最近一次推送是 2026-10-29，可能落后于线上的文档站；示例配置指 `router-for-me/CLIProxyAPI` 默认分支上的 `config.example.yaml`，首行是 `config-version: 8`（官方文档，2026-11-29，对照 8.1.8；来源 1、2）。源码取自 tag `v8.1.8`（源码，2026-11-29 与 2026-12-02；来源 4）。

## 3. 配置的布局、写回与热加载

核对：2026-11-29

### 3.1 两种布局

v8 的布局以 `config-version: 8` 开头，顶层有 `models`、`server`、`management`、`access`、`routing`、`requests`、`client`、`upstream`、`api-keys`、`oauth`、`multimedia`、`observability`、`plugins` 等键（官方文档，示例配置，2026-11-29，对照 8.1.8；来源 2）。网关仍然读取旧的写法；示例配置写明“When both spellings of a field are present, the v8 value wins …, and the corresponding legacy field is removed on load/save.”（官方文档，2026-11-29，对照 8.1.8；来源 2）。文档给出的旧名与新名对照有 `oauth-model-alias` 对 `oauth.model-alias`、`oauth-excluded-models` 对 `oauth.excluded-models`（官方文档，options 页，2026-11-29；来源 1）；文档站的若干页仍然写着旧名 `remote-management.*`，与示例配置里的 `management.*` 并存（官方文档，2026-11-29；来源 1、2）。旧布局完整的键名对照，未核实：材料里没有摘录，可以从示例配置与 options 页的对照表读出。

### 3.2 写回

网关会改写自己的配置文件，有下面几种情形。

- 明文的管理密钥：“if plaintext is detected at startup, it is automatically bcrypt‑hashed and written back to the config”（官方文档，management/api 页，2026-11-29；来源 1）。实测中启动之后 `management.secret-key` 换成以 `$2a$` 开头的 60 个字符（实测，2026-12-01，8.1.8；来源 5）。
- `server.server-id`：示例配置写“Leave empty to generate and save one on the first valid startup.”（官方文档，2026-11-29，对照 8.1.8；来源 2）。实测中启动之后 `server` 下追加了 `server-id`（实测，2026-12-01，8.1.8；来源 5）。
- 经管理接口写配置：“A successful configuration write persists the file and hot-reloads the service.”，并且“The write updates the existing config file in place, so a Docker file mount keeps the same inode.”；第一次成功的写入将旧布局迁移到 `config-version: 8`，“`GET` returns a v8 view but does not rewrite the file.”（官方文档，management/apiv8 页，2026-11-29；来源 1）。

启动时的写回是否也是就地覆写、保持 inode 不变，未核实：文档只对经管理接口的写入写了 inode，实验只记下写回的内容，没有记下写回前后的 inode。热加载之后是否同样写回，也未核实。两件都可以在临时网关上记下写回前后的 inode 与文件内容来核对。

### 3.3 热加载

文档的原文写道：“The server watches the config file and the `auth-dir` for changes and reloads clients and settings automatically.”（官方文档，hot-reloading 页，2026-11-29；来源 1）。实测：临时网关运行中，将配置文件以“同目录写临时文件再改名替换”换成多一个模型的版本，约 0.3 秒之后 `/v1/models` 里出现新的模型，文件的 inode 变了；再以就地覆写加一个模型，同样约 0.3 秒之后出现（实测，2026-12-01，8.1.8；来源 5）。两种写法都触发热加载。

### 3.4 进程、日志与更新

- 实验以 `-config <文件>` 与 `-local-model` 两个选项启动网关；带 `-local-model` 时，启动仍然向外获取 Antigravity 与 xAI 客户端的版本号，各留下一条取不到的告警，不影响就绪（实测，2026-12-01，8.1.8；来源 5）。`-local-model` 的说明原文未摘录。
- 启动之后 `WRITABLE_PATH` 之下建了 `logs/`（实测，2026-12-01，8.1.8；来源 5）。配置里有没有指定日志目录的键，未核实：材料里没有对示例配置检索日志目录的记录，可以在示例配置里检索 `log` 一类的键来核对。
- 订阅的登录是主程序的选项，例如 `-codex-login`（“Login to Codex using OAuth”）、`-codex-device-login`（“Login to Codex using device code flow”）、`-antigravity-login`（“Login to Antigravity using OAuth”），另有 `-no-browser`、`-oauth-callback-port` 与 `-login-proxy`（源码，`cmd/server/main.go`，2026-11-29，默认分支，对照 8.1.8；来源 4）。
- 没有找到网关二进制的自动更新：对 `cmd/server/main.go` 检索 `update`，只命中管理面板的 `managementasset.StartAutoUpdater`；对仓库以 `gh search code` 检索 `selfupdate` 与 `self-update`，都没有结果（源码，2026-11-29；来源 4）。这只说明这两处没有。管理面板默认会从 GitHub 发布页下载并定期更新，`management.disable-control-panel: true` 关闭面板的下载与路由（官方文档，示例配置，2026-11-29，原文未摘录；来源 2）。`GET /server/latest-version` 只查询：“latest GitHub release tag. It does not download assets.”（官方文档，management/apiv8 页，2026-11-29；来源 1）。
- 发布页的每个版本带 darwin、freebsd、linux、windows 的压缩包与一份 `checksums.txt`，linux 另有 `_no-plugin` 变体（官方文档，发布页，2026-11-29，对照 8.1.8；来源 3）。

## 4. 生成的配置用到的键

核对：2026-11-29

下表是一份 v8 配置里与服务、鉴权、来源组与规则有关的键。“实验接受”指这个键写在 §2“读数怎样得到”的临时配置里、网关正常启动并照此工作（实测，2026-12-01，8.1.8；来源 5）。

| 键 | 含义与读数 | 出处 |
| --- | --- | --- |
| `config-version` | 取 8 | 示例配置（来源 2）；实验接受 |
| `server.host`、`server.port` | 监听的地址与端口 | 实验接受 |
| `server.kv-store.path` | 网关的缓存库文件 | 实验接受；含义的原文未摘录 |
| `server.server-id` | 网关的标识，缺少时启动时生成并写回（§3.2“写回”） | 示例配置（来源 2）；实测 |
| `management.secret-key` | 管理密钥，明文在启动时换成 bcrypt 哈希；为空时管理接口的路由返回 404 | 文档（来源 1）；实测 |
| `management.disable-control-panel` | 为真时不下载管理面板，也不提供面板的路由 | 示例配置，原文未摘录（来源 2）；实验接受 |
| `access.api-keys` | 下游客户端的 key 列表；客户端以 `Authorization: Bearer <key>` 或 `x-api-key` 带上 | 实验接受（两种请求头都读到成功） |
| `oauth.auth-dir` | OAuth 凭据的目录，热加载同样监视这个目录 | 文档（来源 1）；实验接受 |
| `observability.logs.debug` | 为真时调试日志写出每次请求的档位处理（§5.3“调试日志”） | 实验接受 |
| `routing.force-model-prefix` | 为真时不带前缀的请求只使用没有前缀的凭据；缺省 `false` | 示例配置（来源 2） |
| `api-keys.openai-compatibility[]`、`api-keys.claude[]`、`api-keys.codex[]` | 三组来源；每项都有 `name`、`prefix`、`base-url`、`keys[].api-key` 与 `models[]` | 实验接受 |
| 来源项的 `prefix` | 客户端以 `<prefix>/<模型>` 指定这个来源：“Optional model prefix. Clients call `prefix/model`.” | 文档，options 页（来源 1）；实测 |
| 来源项的 `disable-cooling`、`request-retry` | 实验里写成 `true` 与 0 | 实验接受；含义的原文未摘录 |
| `models[].name`、`models[].alias` | 上游的模型名与客户端看到的别名 | 示例配置（来源 2）；实测 |
| `models[].display-name`、`models[].max-context-length` | 显示名与上下文长度 | 示例配置与 options 页，原文未摘录（来源 1、2） |
| `models[].thinking.levels` | 这个模型受支持的推理档位，见 §5“推理档位：`thinking.levels` 与网关的夹紧” | 文档（来源 1、2）；实测 |
| `models[].input-modalities` | 模型条目接受的输入模态，见表下 | 源码与示例配置（来源 2、4） |
| `requests.payload.override`、`requests.payload.filter` | 改写与删去发往上游的请求体字段，见 §6“`requests.payload` 的规则” | 示例配置（来源 2）；实测 |

`models[].input-modalities` 是 v8.1.8 配置结构里模型条目的一个字段，写作 `InputModalities []string`，YAML 键名 `input-modalities`（源码，`internal/config/config_types.go`，tag `v8.1.8`，2026-12-02；来源 4）。示例配置在 `openai-compatibility` 的模型条目下写着“optional: declare /v1/chat/completions and /v1/responses multimodal input for Codex clients. Use [text] for upstreams that reject multimodal tool result content.”（官方文档，示例配置，2026-12-02；来源 2）。这个键在实验的配置里没有写过，网关据它对请求做了什么，没有实测的读数。

关于来源组里模型的名字：

- 没有设 `force-model-prefix` 时，每个模型在 `/v1/models` 里带前缀与不带前缀的 id 各出现一次，例如 `oa/oa-two` 与 `oa-two`（实测，2026-12-01，8.1.8；来源 5）。
- 在 `openai-compatibility` 里重复同一个 `alias` 会组成一个模型池：“The client still sees only one alias in the model list. Requests to that alias will round-robin across the upstream names below”（官方文档，示例配置，2026-11-29，对照 8.1.8；来源 2）。所以两个上游模型换算出同一个别名时，它们会合成一个池，而不是报错。
- `oauth.model-alias` 只作用于 OAuth 的通道：“NOTE: These aliases do not apply to any of the upstream groups under api-keys.”（官方文档，示例配置，2026-11-29；来源 2）。
- 示例配置另有 `models.catalog`、`models.codex-catalog` 等可选的模型目录来源，“refreshed every 3 hours”（官方文档，2026-11-29；来源 2）。

## 5. 推理档位：`thinking.levels` 与网关的夹紧

核对：2026-11-29

### 5.1 三组来源在上游请求里写档位的位置

经网关的 `/v1/messages` 发 Claude 格式的请求之后，三组来源发往上游的路径与档位所在的字段如下（实测，2026-12-01，8.1.8；来源 5）：

| 组 | 上游的路径 | 档位的字段 | 输出上限的字段 |
| --- | --- | --- | --- |
| OpenAI 兼容 | `/chat/completions` | `reasoning_effort` | `max_tokens` |
| Codex | `/responses` | `reasoning.effort` | `max_output_tokens` |
| Claude | `/messages` | `output_config.effort` | `max_tokens` |

### 5.2 档位到达上游时变成什么

请求带 `thinking: {"type": "adaptive"}` 与 `output_config.effort`、没有任何 `requests.payload` 规则时，上游收到的档位如下（实测，2026-12-01，8.1.8；来源 5）：

| 模型条目的 `thinking` | OpenAI 兼容 | Codex | Claude |
| --- | --- | --- | --- |
| `levels` 是受支持的若干档 | 不在其中的档位换成不超过它的最高一档，低于最低档时换成最低档 | 与左边相同 | 不在其中的档位由网关以 400 拒绝，请求不到上游 |
| `levels` 写全五档 | 五档都原样到达 | 五档都原样到达 | 五档都原样到达 |
| 不写 `thinking` | 按 `low`、`medium`、`high` 三档处理，`xhigh` 与 `max` 变成 `high` | 不发 `reasoning` | `thinking` 与 `output_config` 都被删去 |
| `levels` 是空列表 | 五档都原样到达 | 五档都原样到达 | `thinking` 换成 `{"type": "enabled", "budget_tokens": 63}`（`max_tokens` 减一），`output_config` 被删去 |

夹紧的逐项读数：`levels` 是 `[low, high]` 时，`medium` 变 `low`，`xhigh` 与 `max` 变 `high`；`[low, high, xhigh]` 时，`medium` 变 `low`，`max` 变 `xhigh`；`[medium, high]` 时，`low` 变 `medium`；`[high]` 时，`low` 与 `medium` 变 `high`（实测，2026-12-01，8.1.8；来源 5）。Claude 一组拒绝时的应答体是 `{"type":"error","error":{"type":"invalid_request_error","message":"level \"medium\" not supported, valid levels: low, high"}}` 这样的形式（实测，2026-12-01，8.1.8；来源 5）。

请求里 `thinking` 与档位的组合不同时（`levels` 是 `[low, high]` 的模型与不写 `thinking` 的模型，实测，2026-12-01，8.1.8；来源 5）：

- 不带 `thinking` 字段、只带 `output_config.effort`：OpenAI 兼容与 Codex 两组照样换算并夹紧；Claude 一组不校验也不删，档位原样到达上游，即使不在 `levels` 里。
- 带 `thinking: adaptive`、不带档位：OpenAI 兼容与 Codex 两组发出 `high`；Claude 一组只转发 `thinking`。
- 两样都不带：OpenAI 兼容一组不发档位，Codex 一组发出 `low`。

文档的对应写法：OpenAI 兼容一组的缺省“`levels: ["low","medium","high"]`”，并且“Exceeding levels (e.g. "max", "xhigh") are clamped to "high"”（官方文档，示例配置，2026-11-29，对照 8.1.8；来源 2），与实测相符。模型名后缀括号一节写“Level-based models enforce their supported effort levels; unsupported values return HTTP 400.”（官方文档，thinking 页，2026-11-29；来源 1）；实测里只有 Claude 一组返回 400，OpenAI 兼容与 Codex 两组夹紧而不报错。两者是否矛盾，取决于文档这句只说后缀括号的写法、还是也说请求体里的档位，文档没有写明，未核实。

模型条目上另可写 `thinking.min`、`thinking.max`、`thinking.zero-allowed`、`thinking.dynamic-allowed`（官方文档，options 页，2026-11-29，原文未摘录；来源 1）。模型名之后加括号也能指定档位或预算，例如 `<模型>(high)`：“The proxy strips the parentheses before routing and applies the derived settings to the request.”（官方文档，thinking 页，2026-11-29；来源 1）。

### 5.3 调试日志

打开 `observability.logs.debug` 之后，调试日志对每次请求写出三种行：`thinking: original config from request … level=…`、`thinking: level clamped … original_value=… clamped_to=…` 与 `thinking: processed config to apply … level=…`（实测，2026-12-01，8.1.8；来源 5）。据此可以从日志核对一次请求的档位被怎样处理。

### 5.4 订阅来源

经 OAuth 登录的订阅来源没有假上游可用，下面两件未核实，要在真实的订阅来源上以调试日志核对：

- 订阅的 Codex 来源是否与 Codex 的 API key 来源同样夹紧。两者在 `requests.payload` 规则里的协议名是否相同，同样没有读数。
- Antigravity 来源怎样夹紧，规则里档位的路径是什么。订阅来源的模型定义里 `thinking` 的键见 §7.2“模型定义”。

## 6. `requests.payload` 的规则

核对：2026-11-29

`requests.payload` 下有 `default`、`default-raw`、`override`、`override-raw`、`replace`、`filter` 几类规则；每条规则都有 `models[]` 与 `params`，`models[]` 的每一项都可以写 `name`（支持通配）、`protocol`、`from-protocol`、`headers`、`match`、`not-match`、`exist`、`not-exist`，`params` 是请求体里的路径（gjson 与 sjson 的写法）到取值的映射（官方文档，示例配置，2026-11-29，对照 8.1.8，原文未摘录；来源 2）。实验里 `filter` 规则的 `params` 写成要删去的路径列表（实测，2026-12-01，8.1.8；来源 5）。示例配置里有一条 `override` 规则，形如下面这样，原文的 `name` 是一个按模型家族的通配，这里换成占位：

```yaml
override:
  - models:
      - name: "<模型名或通配>"
        protocol: "codex"
    params:
      "reasoning.effort": "high"
```

下面的读数都取自临时网关（实测，2026-12-01，8.1.8；来源 5）。

- `name` 接受两种写法：带来源前缀的客户端 id（例如 `oa/oa-all`）与上游的模型名（例如 `oa-up-all`）；不带前缀的别名（`oa-all`）不接受；通配（`oa*`、`*`）照常。
- `protocol` 的取值与来源组的对应：`openai-compatibility` 是 `openai`，`api-keys.claude` 是 `claude`，`api-keys.codex` 是 `codex`；不写 `protocol` 的规则对三组都生效。
- `match` 看的是转换之后发往上游的请求体：`openai` 认 `reasoning_effort`，`codex` 认 `reasoning.effort`，`claude` 认 `output_config.effort`；在前两组里按客户端原文的 `output_config.effort` 写的条件不命中。
- 规则在网关自己的夹紧与校验之后才作用：`levels` 是 `[low, high]` 的模型请求 `medium` 时，`openai` 与 `codex` 两组的规则看到的已经是 `low`；Claude 一组的 400 发生在规则之前，规则无法挽回。
- 改写成立：模型条目写全五档，另写“匹配某一档就改成另一档”的规则时，三组里 `medium` 都变成 `low`，`xhigh` 与 `max` 都变成 `high`，`low` 与 `high` 不变；请求不带 `thinking` 字段时同样改写。
- `headers` 的条件成立：规则“`name: "*"`、`protocol: codex`、`headers: {X-Claudex-Tier: fast}`，参数 `service_tier: priority`”使 Codex 一组带这个请求头的请求在上游的请求体里多出 `service_tier: "priority"`，不带这个头的请求没有；OpenAI 兼容与 Claude 两组不受这条规则影响。
- `filter` 删去档位成立：对不写 `thinking` 的模型，OpenAI 兼容一组按带前缀的 id 写一条删去 `reasoning_effort` 的规则之后，上游的请求体里不再有档位，请求带不带 `thinking` 字段都是如此；同一份配置里没有被点名的模型不受影响。Claude 一组删去 `output_config` 的规则同样成立。
- 模型条目写全五档、另以 `filter` 只删去档位：OpenAI 兼容一组删 `reasoning_effort` 之后上游收不到档位。Claude 一组删 `output_config.effort` 时，带 `thinking` 字段的请求，上游收到的 `thinking` 仍是 `{"type": "adaptive"}`，`output_config` 成为空对象；不带 `thinking` 字段、只带档位的请求，上游同样收到空的 `output_config`；不带档位的请求没有 `output_config`。

`headers` 规则在订阅的 Codex 来源上是否同样使上游收到 `service_tier`，未核实：订阅来源没有假上游可用，要在真实的订阅来源上以调试日志或上游的应答核对。

## 7. 管理接口与 `/v1/models` 的应答形状

核对：2026-11-29

### 7.1 鉴权与路径

v8 的管理接口在 `/v8/management` 之下，每次请求都带 `Authorization: Bearer <key>` 或 `X-Management-Key`；`management.secret-key` 为空时这些路由返回 404；“`/v0/management` remains available for existing clients, but it is near deprecation.”（官方文档，management/apiv8 页，2026-11-29，对照 8.1.8；来源 1）。v8 的端点包括配置的读写（`/config`、`/config/<path>`、`/config.yaml`）、`GET /server/latest-version`、`POST /requests/api-call`、`GET /routing/model-definitions/:channel`、凭据（`GET /credentials`、`GET /credentials/models` 等）与可观测（日志与用量队列）几类（官方文档，2026-11-29；来源 1）。文档的端点清单里没有通用的额度读取端点（官方文档，2026-11-29；来源 1）。

### 7.2 模型定义

`GET /v8/management/routing/model-definitions/<通道>` 返回 `{"channel": …, "models": […]}`，条目的键有 `id`、`display_name`、`context_length`、`thinking`、`supportedInputModalities`、`supportedOutputModalities`、`type` 等（实测，2026-12-01，8.1.8；来源 6）。文档把这个端点称为静态的目录（官方文档，2026-11-29，原文未摘录；来源 1）。

- 文本与图像条目的区别：`codex` 通道的文本条目，`supportedOutputModalities` 是 `["text"]`；图像一类的条目，`context_length`、输入输出模态与 `thinking` 都是空的。`antigravity` 通道里一个能出图的条目，输出模态是 `["text", "image"]`，`context_length` 为空；其余条目是 `["text"]`（实测，2026-12-01，8.1.8；来源 6）。
- `thinking` 的键：`codex` 通道的条目里只有 `levels`；`antigravity` 通道的条目里有 `levels`、`min`、`max`、`dynamic_allowed`、`zero_allowed` 中的若干个，其中有一个文本条目没有 `thinking`（实测，2026-12-01，8.1.8；来源 6）。

`GET /credentials/models?name=<文件名或标识>` 列出一份凭据可用的模型（官方文档，2026-11-29，原文未摘录；来源 1）。

### 7.3 凭据清单与额度信号

`GET /v8/management/credentials` 返回 `{"files": […], "observed_at": …}`，条目的键有 `provider`、`auth_index`、`account`、`status`、`quota`、`cooldowns` 等，Codex 的条目另有 `model_quotas`（实测，2026-12-01，8.1.8；来源 6）。

- `quota` 是 `{"observed_at": …, "signals": {…}}`，`signals` 的键是上游的响应头，例如 `X-Codex-Primary-Used-Percent`、`X-Codex-Primary-Window-Minutes`、`X-Codex-Secondary-Window-Minutes`、`X-Codex-Plan-Type`、`X-Codex-Active-Limit`（实测，2026-12-01，8.1.8；来源 6、7）。
- `model_quotas` 按模型 id 各有一份同样形状的记录，图像一类的模型在其中（实测，2026-12-01，8.1.8；来源 6）。
- 这些信号是网关最近一次从上游响应头记下的值。一次读数里，账户级信号的窗口时长与 Codex 用量接口同时报出的窗口时长不同，这组信号推断来自一次图像请求的响应头（推断，单一来源，2026-11-08，CLIProxyAPI 7.3.20；来源 7）。所以信号反映的是最近一次请求所属的额度，不一定是文本请求的额度窗口。
- v0 的管理接口里同样的清单在 `auth-files` 之下（实测，2026-11-08，CLIProxyAPI 7.3.20；来源 7）。
- `model_quotas` 里也有文本模型的记录：一次读数里出现了三款 Codex 的文本模型；清单里还有一款图像模型，它的重置时刻已经过去一周，仍然留在清单里（实测，2026-12-05，8.1.8；来源 11）。

凭据清单的每一项都由 `internal/api/handlers/management/auth_files.go` 里的 `buildAuthFileEntryLocked`（661-887 行）生成，路由是 `internal/api/server_management_v8.go` 第 47 行的 `GET /credentials`。与状态有关的键如下（源码，tag `v8.1.8`，2026-12-06；来源 12）。

| 键 | 何时出现 | 取值与含义 |
| --- | --- | --- |
| `status` | 每个条目都有 | 取值集合是 `unknown`、`active`、`pending`、`refreshing`、`error`、`disabled`（`sdk/cliproxy/auth/status.go` 8-18 行）；清单里写的是调和之后的值 |
| `status_message` | 每个条目都有，可以为空 | 调和之后的说明，v8 上经 `SanitizeRenewalMessage` 处理；源码里写入的取值有 `tos_violation`、`disabled`、`disabled (invalid grant)`、`unauthorized (refresh token invalid)`，调和时另认 `token expired` |
| `disabled` | 每个条目都有 | 存储的停用标志，原意是操作者有意停用；上游以违反服务条款为由拒绝时同样设为真 |
| `unavailable` | 每个条目都有 | 调和之后的值；持续的认证失败、凭据一级的冷却没有到期、记录的模型全部被阻塞时为真 |
| `requires_sign_in` | 只在 v8 | 自动续期遇到终局的授权拒绝时为真，这时另有 `next_action`、`recovery_hint` 与 `renewal_event` |
| `recovery_stage` | 只在 v8 | `sign_in_required`、`quota_blocked`、`renewal_verified`、`inference_verified`、`loaded` 之一 |
| `quota_blocked` | 只在 v8 | 额度超限并且恢复时刻没有到，或者不可用、重试时刻没有到，并且上一次错误是 429；需要重新登录时为假 |
| `renewal_state` | 只在 v8 | `sign_in_required`、`expired_sign_in_required`、`retry_scheduled`、`renewal_verified`、`awaiting_first_renewal` 之一 |
| `cooldowns` | 每个条目都有 | 网关以 home 模式运行时为 null，否则是没有到期的冷却列表，每项有 `scope`（`credential` 或 `model`）、`reason`、`retry_at`、`remaining_seconds` 等；源码注明空列表不说明凭据可用 |
| `tos_appeal_url`、`tos_appeal_url_text` | 只在 v8，并且有值时 | Antigravity 的上游以 `TOS_VIOLATION`（403 `PERMISSION_DENIED`）拒绝时，网关将凭据设为 `status=disabled`、`disabled=true`、`unavailable=true`、`status_message=tos_violation`，并将错误里的申诉信息写入凭据的元数据（`sdk/cliproxy/auth/conductor_cooldown.go` 的 `persistTOSAppealMetadata`）；清单原样转出 |

调和（`reconcileAuthFileCooldownState`，`auth_files.go` 543-659 行）的要点：停用时一律报 `status=disabled`，`unavailable` 保持存储的值；持续的认证失败报 `unavailable=true`、`status=error`，需要重新登录并且说明为空时补成 `unauthorized (refresh token invalid)`；有尚未到期的凭据一级冷却时同样报 `unavailable=true`、`status=error`；只有部分模型在冷却时整份凭据报可用。对停用的凭据，调和只把 `status` 定为 `disabled`，`unavailable` 与 `status_message` 原样取凭据对象上的值（547-556 行），不保证前者为真、后者带有说明；所以判断停用要看 `disabled` 与 `status`，不看这两个键（源码，tag `v8.1.8`，2026-12-06；来源 12）。

一次读数里，条目的键另有 `type`、`account_type`、`adopted`、`created_at`、`failed`、`success`、`inference_verified`、`last_refresh`、`renewal_verified`、`runtime_only` 等（实测，2026-12-05，8.1.8；来源 11），claudex 只读取上表的状态类字段。判读时有三点要注意：`status` 为 `pending`（等外部动作，例如多因素认证）、`refreshing` 或 `unknown` 时，清单不另给不可用的标志；网关以 home 模式运行时 `cooldowns` 为 null，凭据一级的冷却这时只表现为 `status=error`、`unavailable=true`，与持续的认证失败无从区分；一个通道有没有模型，要拿模型定义与 `/v1/models` 对照才知道，凭据清单本身不给出（源码，tag `v8.1.8`，2026-12-06；来源 12）。

### 7.4 `requests/api-call`

`POST /v8/management/requests/api-call` 以网关已存的凭据代发一个请求，与 v0 的 `/v0/management/api-call` 是同一个处理函数（源码，`internal/api/server_management_v8.go` 与 `internal/api/handlers/management/api_tools.go`，tag `v8.1.8`，2026-12-02；来源 4）。

- 请求体是 JSON：`auth_index`（可选，也接受 `authIndex`、`AuthIndex`，取自凭据清单的 `auth_index`）；`method`（必填）；`url`（必填，绝对地址）；`proxy_url`（可选）；`header`（可选，字符串到字符串的映射，其中的 `$TOKEN$` 由网关换成所选凭据的访问令牌或 API key）；`data`（可选，原样的请求体，字符串）（源码，tag `v8.1.8`，2026-12-02；来源 4）。
- 应答：处理本身成功时 HTTP 200，应答体是 `{"status_code": <上游的状态码，整数>, "header": {<名字>: [<取值>, …]}, "body": "<上游的应答体，字符串>"}`；`header` 的取值是字符串的列表（源码，tag `v8.1.8`，2026-12-02；来源 4）。
- 请求体不能解析时 HTTP 400 `{"error": "invalid body"}`；带了 `$TOKEN$` 而凭据或令牌取不到时同样 HTTP 400（源码，tag `v8.1.8`，2026-12-02；来源 4）。
- 代理的取舍依次是请求的 `proxy_url`、凭据的 `proxy_url`、配置的 `proxy-url`，都没有时直连，不使用环境里的代理（源码，tag `v8.1.8`，2026-12-02；来源 4）。

### 7.5 其余几个应答

- `GET /v8/management/server/latest-version` 返回 `{"latest-version": …}`（实测，2026-12-01，8.1.8；来源 6）。
- `GET /v8/management/config/server` 返回 `host`、`port`、`server-id`、`tls` 几个键（实测，2026-12-01，8.1.8；来源 6）。
- `GET /v1/models` 以客户端的 key 作 `Authorization: Bearer` 请求，返回 `{"data": [{"id": …, …}, …]}`，列出当前可以路由的全部模型（实测，2026-12-01，8.1.8；来源 5）。条目里 `id` 之外还有哪些键，材料里没有摘录。

## 8. 订阅额度与余额的上游接口

核对：2026-11-08

本节的接口都在网关之外，返回结构不随网关的版本变化；Codex 与 Antigravity 两个经网关的 `requests/api-call` 以已存的凭据代发。读数只取键名与不属于账户的标量。

### 8.1 Codex 的用量接口

经 `api-call` 转发 `GET https://chatgpt.com/backend-api/wham/usage`，这是非官方的接口（实测，2026-11-08，CLIProxyAPI 7.3.20；来源 7）。返回的键：

- `plan_type`；
- `rate_limit.primary_window` 与 `rate_limit.secondary_window`，各有 `limit_window_seconds`、`used_percent`（整数的百分比）、`reset_after_seconds`、`reset_at`；
- `credits`，是对象，键为 `has_credits`、`unlimited`、`overage_limit_reached`、`balance`、`approx_local_messages`、`approx_cloud_messages`，后两个是两个数的数组；
- `model_usage`，条目的键为 `available`、`available_at`、`credits_would_enable`；
- `rate_limit_reset_credits`，带 `available_count` 与 `applicable_available_count`；
- 另有 `additional_rate_limits`、`code_review_rate_limit`、`spend_control`、`rate_limit_reached_type`、`promo`。

窗口的个数与时长不固定：一次读数是 5 小时的主窗口加 7 天的次窗口（`limit_window_seconds` 为 18000 与 604800）；更早的一次读数只有一个 7 天的主窗口，`secondary_window` 为 `null`；两次读数的 `plan_type` 也不同（实测，2026-11-08 与 2026-09-24，CLIProxyAPI 7.3.20 与 7.3.2；来源 7）。窗口随计划而变是由此得出的推断，没有更多的读数。

### 8.2 Antigravity 的额度汇总

经 `api-call` 转发 `POST …/v1internal:retrieveUserQuotaSummary`，请求体是 `{"project": <project_id>}`；2026-11-08 的请求在 `daily-cloudcode-pa.googleapis.com` 上返回 200（实测，2026-11-08，CLIProxyAPI 7.3.20；来源 7）。还有哪些可用的域名，材料里没有摘录。

- 返回的结构是 `groups[].buckets[]`。桶的键为 `bucketId`、`displayName`、`remainingFraction`（0 到 1 的剩余比例）、`resetTime`（ISO 时刻）与 `window`（`5h` 或 `weekly`），有的桶另带 `description`；组带 `displayName` 与 `description`，顶层另有一段 `description`（实测，2026-11-08 与 2026-09-24；来源 7）。
- 额度按模型家族分组，每组都有一个 5 小时桶与一个每周桶，桶里不列出模型（实测，2026-09-24，CLIProxyAPI 7.3.2；来源 7）。接口自带的说明原文是“Within each group, models share a weekly limit and a 5-hour limit. Quota is consumed proportionally to the cost of the tokens. Thus, limits will last longer with shorter tasks or using more cost-effective models. The 5-hour limit smooths out aggregate demand to fairly distribute global capacity across all users, while your weekly limit is tied directly to your individual tier.”（实测，2026-09-24；来源 7）。
- 组的个数随账户而变：2026-09-24 的返回有两组四个桶，2026-11-08 的返回只有一组两个桶（实测；来源 7）。

### 8.3 OpenRouter 的 credits

直连 `GET https://openrouter.ai/api/v1/credits`，使用推理用的 key 即可，返回 `total_credits`（累计购买）与 `total_usage`（累计使用）（实测与官方文档，2026-11-08；来源 7、8）。这两个键是否包在 `data` 对象之下，未核实：材料只记了键名，没有记外层的结构，可以阅读 OpenRouter 的 API 参考核对。同一个 key 的详情另在 `GET https://openrouter.ai/api/v1/key`（官方文档，2026-11-08；来源 8）。

## 9. OpenRouter 的公开模型目录

核对：2026-12-01

`GET https://openrouter.ai/api/v1/models` 是公开接口，不带凭据即返回 200（实测，2026-12-01；来源 9）。

- 顶层是 `{"data": [条目, …]}`。条目的键是 `alias_target`、`architecture`、`benchmarks`（只有部分条目有）、`canonical_slug`、`context_length`、`created`、`default_parameters`、`description`、`endpoints`、`expiration_date`、`hugging_face_id`、`id`、`knowledge_cutoff`、`links`、`name`、`per_request_limits`、`pricing`、`reasoning`、`supported_parameters`、`supported_voices`、`top_provider`（实测，2026-12-01；来源 9）。
- 上下文长度在顶层的 `context_length`（整数）；`top_provider` 里另有 `context_length` 与 `max_completion_tokens`。
- 单价在 `pricing`，是取值为字符串的对象，单位是每个 token 的美元数，键有 `prompt`、`completion`、`input_cache_read`、`input_cache_write`、`image`、`audio`、`web_search`、`internal_reasoning` 等；缓存的两项不一定存在。
- 推理档位在 `reasoning`，部分条目是对象、部分是 `null`。对象的键组合有六种：`{default_effort, default_enabled, mandatory, supported_efforts}`，再加 `supports_max_tokens`，`{default_effort, mandatory, supported_efforts}`，`{default_enabled, mandatory}`，`{default_enabled, mandatory, supports_max_tokens}`，`{mandatory}`。`supported_efforts` 是字符串的列表，出现过的取值是 `max`、`xhigh`、`high`、`medium`、`low`、`minimal`、`none`，按从高到低排列。例子：`{"mandatory": false, "default_enabled": false, "supported_efforts": ["high", "medium", "low", "none"], "default_effort": "medium"}`；`{"mandatory": false, "default_enabled": false}`。
- `supported_parameters` 是字符串的列表，其中与推理有关的有 `reasoning`、`reasoning_effort`、`include_reasoning`，不列出档位。
- `architecture` 里有 `input_modalities` 与 `output_modalities`，都是字符串的列表。
- `benchmarks` 是对象，只有部分条目带它。其中 `artificial_analysis` 一组是 OpenRouter 转载的 Artificial Analysis（一家独立的模型评测机构）的指数，键有 `intelligence_index`、`coding_index`、`agentic_index` 与若干分领域的指数，取值是整数或 `null`；`benchmarks` 另有 `design_arena` 一组，取值是列表（实测，2026-12-05；来源 10）。`intelligence_index` 只在一部分带 `benchmarks` 的条目里有值；`coding_index` 与 `agentic_index` 在全部条目里都是 `null`（实测，2026-12-05；来源 10）。带 `benchmarks` 的条目不都有 `artificial_analysis` 一组：267 个里有 216 个有；`design_arena` 一组在这 267 个条目里都有，可以是空列表，元素是带 `arena`、`category`、`elo`、`rank`、`win_rate` 五个键的对象（实测，2026-12-05；来源 10）。

由此，一个条目受支持的推理档位只能从 `reasoning.supported_efforts` 读出；其中 `none`、`minimal` 两个取值不属于 Claude Code 的五个档位，`reasoning` 为 `null` 或没有 `supported_efforts` 的条目读不出档位。智能指数从 `benchmarks.artificial_analysis.intelligence_index` 读出，一个条目只有一个值，不分推理档位；没有 `benchmarks`、没有这一组或者取值为 `null` 的条目读不出指数。

## 10. 易变的读数

核对：2026-12-01

下面的读数是某一天的计数与时长，口径写在各条里。

| 读数 | 取值 | 日期与版本 |
| --- | --- | --- |
| 网关最新的正式发布 | v8.1.8，2026-11-27 发布 | 2026-11-29（来源 3） |
| Codex 凭据 `quota.signals` 的键数 | 12 | 2026-12-01，8.1.8（来源 6）；2026-11-08，7.3.20 同为 12（来源 7） |
| 改动配置文件到 `/v1/models` 出现新模型的时间 | 约 0.3 秒，改名替换与就地覆写相同 | 2026-12-01，8.1.8（来源 5） |
| OpenRouter 目录的条目数 | 472，其中 `reasoning` 是对象的 353 个、是 `null` 的 119 个 | 2026-12-01（来源 9） |
| OpenRouter 目录里带指数的条目 | 470 个条目里带 `benchmarks` 的 267 个，其中有 `artificial_analysis` 一组的 216 个，`intelligence_index` 有值的 114 个 | 2026-12-05（来源 10） |

## 来源

1. 官方文档：仓库 `router-for-me/CLIProxyAPIDocs` 的 `docs/en/` 下 `configuration/options.md`、`configuration/thinking.md`、`configuration/hot-reloading.md`、`management/apiv8.md`、`management/api.md` 的原文，经 `gh api` 的 `repos/router-for-me/CLIProxyAPIDocs/contents/<路径>` 接口取得，2026-11-29；线上的文档站是 `https://help.router-for.me/`。
2. 官方文档：示例配置 `config.example.yaml`，经 `gh api` 的 `repos/router-for-me/CLIProxyAPI/contents/config.example.yaml` 接口取得，默认分支，2026-11-29。
3. 官方文档：发布页，`gh api repos/router-for-me/CLIProxyAPI/releases/latest`，2026-11-29。
4. 源码：`router-for-me/CLIProxyAPI` 的 `cmd/server/main.go`（默认分支，2026-11-29），tag `v8.1.8` 的 `internal/config/config_types.go` 第 1201 行模型条目的 `InputModalities` 字段（2026-12-02），以及 tag `v8.1.8` 的 `internal/api/handlers/management/api_tools.go` 中 `apiCallRequest`、`apiCallResponse` 两个结构与 `APICall` 的头注、`internal/api/server_management_v8.go` 中 `v8.POST("/requests/api-call", s.mgmt.APICall)` 一行（2026-12-02）；自动更新的检索是以 `gh search code` 在这个仓库里检索 `selfupdate` 与 `self-update`，命令的全文未摘录（2026-11-29）。
5. 实测：临时网关进程加假上游，形态见 §2“读数怎样得到”，2026-12-01，CLIProxyAPI 8.1.8；实验脚本与原始记录不随仓库保存，读数以本档案为准。
6. 实测：对一个运行中的网关的管理接口只读地发 `GET`（`/v8/management/routing/model-definitions/<通道>`、`/v8/management/credentials`、`/v8/management/server/latest-version`、`/v8/management/config/server`），只输出键名与类型，2026-12-01，CLIProxyAPI 8.1.8；原始记录不随仓库保存。
7. 实测：经网关的管理接口 `api-call` 代发额度请求，并读取 v0 管理接口的凭据清单，只取键名与不属于账户的标量，2026-09-24（CLIProxyAPI 7.3.2）与 2026-11-08（CLIProxyAPI 7.3.20）；原始记录不随仓库保存。
8. 官方文档：OpenRouter 的 API 参考（`/api/v1/credits` 与 `/api/v1/key`），2026-11-08；网址未摘录。
9. 实测：`GET https://openrouter.ai/api/v1/models`，不带凭据，2026-12-01。
10. 实测：OpenRouter 的官方接口 `GET https://openrouter.ai/api/v1/models`，不带凭据，只统计 `benchmarks` 的键与取值的类型，2026-12-05；原始记录不随仓库保存。
11. 实测：对运行中网关的管理接口只读地发出 `GET /v8/management/credentials`，只输出状态类字段与键名，不输出账户的标识，另读取 `claudex quota` 的输出，2026-12-05，CLIProxyAPI 8.1.8；原始记录不随仓库保存。
12. 源码：`router-for-me/CLIProxyAPI` tag `v8.1.8` 的 `internal/api/server_management_v8.go`、`internal/api/handlers/management/auth_files.go`、`sdk/cliproxy/auth/status.go`、`types.go`、`cooldown_view.go`、`conductor_cooldown.go`、`conductor_refresh.go`、`conductor_lifecycle.go` 与 `internal/runtime/executor/antigravity_executor_auth.go`，经 `gh api repos/router-for-me/CLIProxyAPI/contents/<文件>?ref=v8.1.8` 读取，2026-12-05 与 2026-12-06。
