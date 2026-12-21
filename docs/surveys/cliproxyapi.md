# CLIProxyAPI v8：claudex 用到的配置与接口

本档案记载 CLIProxyAPI（以下简称网关）v8 的配置布局、推理档位的处理、`requests.payload` 规则与管理接口，几个订阅额度与余额的上游接口和 OpenRouter 公开模型目录的应答形状，以及网关在请求路上做了什么、报错怎样判读。网关是一个将多种上游包装成 OpenAI、Claude、Codex 兼容接口的代理程序；读数出自网关的源码、官方文档与示例配置，在一个临时网关进程与假上游上的实验，以及在运行中的网关上的读数。§10“其余配置键：缺省、作用与旧名”至 §15“故障的判读”的机制有一部分是按 v7.3.20 或更早的源码读出的，在 v8.1.8 上没有重读的句子都标“未核实（按 7.3.20 读）”或写明所依据的版本。各节回答下面的问题：

- §1“要点”：哪些行为已经实测，哪些只有文档，哪些没有核实，网关最容易被误解的几处行为是什么。
- §2“读数怎样得到”：实验的形态，文档与源码取自哪里，按旧版本源码读出的句子怎样标注。
- §3“配置的布局、写回与热加载”：网关读取哪种布局，什么时候改写配置文件，改动之后多久生效，语法错误时怎样，日志、缓存库与凭据文件写在哪里，启动之后向外连接哪些地址。
- §4“生成的配置用到的键”：v8 布局里的服务、鉴权、来源组与模型条目各写在哪个键下。
- §5“推理档位：`thinking.levels` 与网关的夹紧”：模型条目怎样声明档位，不受支持的档位到达上游时变成什么，订阅来源上的档位怎样处理。
- §6“`requests.payload` 的规则”：`override` 与 `filter` 规则按什么匹配、在什么时候作用，Fast 的字段怎样映射。
- §7“管理接口与 `/v1/models` 的应答形状”：模型定义、凭据清单、`requests/api-call`、`/v1/models` 与其余几个端点各返回什么，哪些字段与端点带凭据或能动用凭据。
- §8“订阅额度与余额的上游接口”：Codex 的用量接口、Antigravity 的额度汇总、OpenRouter 的 credits 与 key 信息、DeepSeek 的余额接口返回什么，并行智算云有没有可查的接口。
- §9“OpenRouter 的公开模型目录”：目录条目的上下文长度、单价、推理档位与转载的 Artificial Analysis 指数写在哪里。
- §10“其余配置键：缺省、作用与旧名”：生成的配置之外常用的键取什么缺省，文档与源码不一致的有哪几个，旧布局的键名怎样对应到 v8。
- §11“请求与响应的转换”：Claude 请求怎样转成 Codex 的形状，session 身份怎样派生，usage 怎样回传。
- §12“tool_result 里的图片”：OpenAI 兼容来源怎样转发工具结果里的图片，不收图的上游会怎样。
- §13“日志、失败快照与冷却”：日志与失败快照怎样轮转、含什么，冷却由哪些键控制。
- §14“Antigravity 通道”：这个通道有哪些拒绝的形态，模型 id、冷却与工具 schema 有哪些限制。
- §15“故障的判读”：握手失败、冷却故障簇与流内断流各怎样辨认，为什么网关一侧修不了。
- §16“上游的版本与变化”：v7 到 v8 的行为差异，以及升级时怎样分别核对五种来源。
- §17“易变的读数”：计数、时长、发布时间与 issue、PR 的状态。

Claude Code 一侧怎样对待网关的模型 id、启动设置与状态栏的输入，以及 Claude Code 怎样重试，不在本档案里，见调研档案“Claude Code 在专用启动设置与视图目录下的行为”；各来源的型号、档位的实测与计价，见调研档案“模型来源：接口、型号与计价”。先读 §1“要点”；排查报错时直接读 §15“故障的判读”。

## 1. 要点

核对：2026-09-01

- 网关同时接受 v8 与旧的配置布局；启动时会改写配置文件：明文的管理密钥换成 bcrypt 哈希，缺少 `server.server-id` 时生成一个并写入；源码读法是这一写回在排他锁之下就地覆写，因此 inode 保持不变（§3“配置的布局、写回与热加载”）。
- 配置文件被就地覆写或者被改名替换之后，网关都在一秒之内热加载；v8 同时监视配置文件所在的目录，改名替换之后重新挂上监视，v7.3.20 只监视文件的 inode，改名替换之后热加载静默失效（§3.3“热加载”）。
- 模型条目的 `thinking.levels` 决定档位的命运：写全五档时五档都原样到达上游；只写一部分时，OpenAI 兼容与 Codex 两组将不受支持的档位夹到不超过它的最高一档，Claude 一组以 400 拒绝；不写时 OpenAI 兼容一组只认三档、Codex 一组不发档位、Claude 一组删去思考与档位（§5“推理档位：`thinking.levels` 与网关的夹紧”）。
- `requests.payload` 的 `override` 与 `filter` 规则按带来源前缀的 id 或上游的模型名、协议、请求头与转换之后的请求体匹配，在网关自己的夹紧与校验之后作用；按请求头加 `service_tier` 的规则在 Codex 的 API key 来源上成立（§6“`requests.payload` 的规则”）。
- 管理接口给出每个订阅通道的模型定义与凭据清单，凭据清单里带有网关最近一次从上游响应头记下的额度信号；`requests/api-call` 以已存的凭据代发任意请求，上游的应答体以字符串返回。管理密钥因此等同于全部凭据的使用权；API key 型凭据的 `account` 字段与用量端点的键名就是完整的 API key（§7“管理接口与 `/v1/models` 的应答形状”）。
- Codex 的流在终态之前中断时，网关不断开下游连接，而是发出一个 SSE `error` 事件（线上类型 `invalid_request_error`，状态 408）；同一句报错对应的上游成因有多种，网关的日志与快照不足以区分（§15.3“流内断流”，未核实（按 7.3.20 读））。
- Antigravity 通道有内容识别：额度充足时，含某些系统提示的请求也会被以 429 `RESOURCE_EXHAUSTED` 拒绝；上游以违反服务条款为由拒绝时，网关将凭据停用（§14“Antigravity 通道”）。
- 订阅来源（经 OAuth 登录的 Codex 与 Antigravity）上档位怎样夹紧、`service_tier` 的规则是否起作用，未核实；网关启动时写回配置文件的 inode 只有源码读法，没有实测；各条写在 §3.2“写回”、§5.4“订阅来源”与 §6“`requests.payload` 的规则”的末尾。

## 2. 读数怎样得到

核对：2026-11-29

实验的形态是“临时网关进程加假上游”：在一个临时目录（下文写作 `<临时目录>`）里编写一份 v8 布局的配置，监听随机的回环端口，凭据目录与缓存库也在临时目录里，并打开 `observability.logs.debug`；以 `cli-proxy-api -config <临时目录>/config.yaml -local-model` 启动网关，进程的环境只有 `HOME`、`PATH`、`WRITABLE_PATH` 与指向不通端口的代理变量。`api-keys` 下 `openai-compatibility`、`claude`、`codex` 三组各配一个来源，上游都指向同一进程里的假上游；经网关的 `/v1/messages?beta=true` 发出 Claude 格式的流式请求，读取假上游收到的请求体（实测，2026-12-01，CLIProxyAPI 8.1.8；来源 5）。下文将三组分别称为 OpenAI 兼容一组、Claude 一组与 Codex 一组；Codex 一组是 Codex 的 API key 来源，不是经 OAuth 登录的订阅来源。

管理接口的形状另有一次只读的读数：对一个运行中的 8.1.8 网关的管理接口发 `GET`，只输出键名与类型（实测，2026-12-01，CLIProxyAPI 8.1.8；来源 6）。

文档指仓库 `router-for-me/CLIProxyAPIDocs` 里 `docs/en/` 下的英文源文件，这个仓库的默认分支最近一次推送是 2026-10-29，可能落后于线上的文档站；示例配置指 `router-for-me/CLIProxyAPI` 默认分支上的 `config.example.yaml`，首行是 `config-version: 8`（官方文档，2026-11-29，对照 8.1.8；来源 1、2）。源码取自 tag `v8.1.8`（源码，2026-11-29 至 2026-12-07；来源 4、12、14、15、16）。

§10“其余配置键：缺省、作用与旧名”至 §15“故障的判读”的机制大多先在 v7 上读出（源码，2026-09-11 至 2026-11-08，v7.2.139 至 v7.3.20；来源 13），其后逐条在 v8.1.8 上重读了一部分（来源 14、16）。句末括注写的是那一句实际依据的版本：写 v8.1.8 的已在 v8.1.8 上读过；只写 v7 版本、并且标“未核实（按 7.3.20 读）”的，在 v8 上没有重读，v8 改动过的可能性写在所在的节里。在运行中的网关上取得的读数（管理接口的只读探针、请求级的重放、经网关的真实请求、日志的计数），网关版本写在括注里（实测；来源 19、20）。

## 3. 配置的布局、写回与热加载

核对：2026-11-29

### 3.1 两种布局

v8 的布局以 `config-version: 8` 开头，顶层有 `models`、`server`、`management`、`access`、`routing`、`requests`、`client`、`upstream`、`api-keys`、`oauth`、`multimedia`、`observability`、`plugins` 等键（官方文档，示例配置，2026-11-29，对照 8.1.8；来源 2）。网关仍然读取旧的写法；示例配置写明“When both spellings of a field are present, the v8 value wins …, and the corresponding legacy field is removed on load/save.”（官方文档，2026-11-29，对照 8.1.8；来源 2）。文档给出的旧名与新名对照有 `oauth-model-alias` 对 `oauth.model-alias`、`oauth-excluded-models` 对 `oauth.excluded-models`（官方文档，options 页，2026-11-29；来源 1）；文档站的若干页仍然写着旧名 `remote-management.*`，与示例配置里的 `management.*` 并存（官方文档，2026-11-29；来源 1、2）。旧布局完整的键名对照在示例配置末尾与源码 `internal/config/config_v8.go` 的迁移表里，与 claudex 有关的几项见 §10.3“旧名与新名”。

源码的读法：`Config.UnmarshalYAML` 先将新旧两种布局压平成旧路径再解码，注释写明“accepts both layouts, including partially migrated documents”；只含旧路径的文件原样被读取，没有 `config-version` 也不报错，只有这个键存在而不等于 8 时才报错（源码，2026-11-28，v8.1.8 `config_v8.go`；来源 14）。启动与重新加载都不将旧布局整体改成新布局，整体迁移只发生在经管理接口写配置的时候（源码，2026-11-28，v8.1.8；来源 14）。启动时的解码不是严格模式，未知的键被静默忽略，不报错也不生效；严格模式只用在管理接口写配置的校验里（源码，2026-11-28，v7.3.20 与 v8.1.8；来源 14）。v8.0.x 的发布说明另写随后几版在迁移时丢弃过时的旧键、对不认识的段给出告警（官方文档，2026-11-08；来源 17）；两者的关系是：迁移只在经管理接口写配置时发生（上一句），启动时的读取不报错，告警是否也出现在启动的日志里，未核实。

### 3.2 写回

网关会改写自己的配置文件，有下面几种情形。

- 明文的管理密钥：“if plaintext is detected at startup, it is automatically bcrypt‑hashed and written back to the config”（官方文档，management/api 页，2026-11-29；来源 1）。实测中启动之后 `management.secret-key` 换成以 `$2a$` 开头的 60 个字符（实测，2026-12-01，8.1.8；来源 5）。管理接口以 `bcrypt.CompareHashAndPassword` 核对请求带来的明文，v8 另将核对通过的结果在内存里缓存一小时（源码，2026-11-28，v8.1.8；来源 14）。
- `server.server-id`：示例配置写“Leave empty to generate and save one on the first valid startup.”（官方文档，2026-11-29，对照 8.1.8；来源 2）。实测中启动之后 `server` 下追加了 `server-id`（实测，2026-12-01，8.1.8；来源 5）。
- 新旧两种路径同时出现时，删去旧路径（源码，2026-11-28，v8.1.8 `config_v8.go` 的 `removeConflictingConfigPaths`；来源 14）。
- 经管理接口写配置：“A successful configuration write persists the file and hot-reloads the service.”，并且“The write updates the existing config file in place, so a Docker file mount keeps the same inode.”；第一次成功的写入将旧布局迁移到 `config-version: 8`，“`GET` returns a v8 view but does not rewrite the file.”（官方文档，management/apiv8 页，2026-11-29；来源 1）。

源码的读法补上了写回的细节（源码，2026-11-28，v8.1.8 `internal/config/config_load.go`、`config_file.go`；来源 14）：

- 写回不只在启动时发生：配置文件被监视到变化之后的每一次重新加载都重新判断上面三项，需要时再写回。
- 写回是就地覆写：以读写方式打开同一个文件，加排他的 `flock`，`WriteAt` 之后 `Truncate` 再 `Sync`，写失败时以快照恢复原内容；启动路径上不建临时文件，也不改名，所以文件的 inode 保持不变。实测里没有记下写回前后的 inode，这一条只有源码读法。
- 写回改动的是 YAML 节点树，其余的键与次序保留，整份文档以缩进 2 重新编码；未改动部分的引号与缩进可能随之变化（推断，没有运行验证）。
- 写回之后网关自己的重新加载以内容的哈希挡住：源码注释写“A write-back during load only costs one extra reload.”（源码，2026-11-28，v8.1.8 `internal/watcher/config_reload.go`；来源 14）。
- 配置文件只读时（权限不足或只读的文件系统）不拒绝启动，只记一条 debug 日志，内存里的管理密钥仍是哈希；其他写失败（例如磁盘满）在启动时使网关以 1 退出，在重新加载时保留旧的配置。

v7.3.20 只写回管理密钥的哈希一项，没有 `server-id`，写法是截断同一个 inode、不加锁（源码，2026-11-28，v7.3.20；来源 14）。更早在 v7.3.15 上读到的是“加载时对明文在内存里哈希、不回写”（源码，2026-09-24，v7.3.15；来源 13），与 v7.3.20 的读法不同；两者之间哪一版加上了写回，没有查。

### 3.3 热加载

文档的原文写道：“The server watches the config file and the `auth-dir` for changes and reloads clients and settings automatically.”（官方文档，hot-reloading 页，2026-11-29；来源 1）。实测：临时网关运行中，将配置文件以“同目录写临时文件再改名替换”换成多一个模型的版本，约 0.3 秒之后 `/v1/models` 里出现新的模型，文件的 inode 变了；再以就地覆写加一个模型，同样约 0.3 秒之后出现（实测，2026-12-01，8.1.8；来源 5）。两种写法都触发热加载。

源码的读法（源码，2026-11-28，v7.3.20 与 v8.1.8 `internal/watcher/events.go`、`watcher.go`、`config_reload.go`；来源 14）：

- v8.1.8 监视配置文件本身，另外监视它所在的目录；Write、Create、Rename 与 Remove 事件命中时，先以 `os.SameFile` 比对 inode，换了 inode 就重新挂上监视，再安排重新加载。
- 去抖 150 毫秒，每个事件都重置计时器；重新加载之前先读文件，空文件直接忽略，内容的哈希与上次相同则跳过。所以就地覆写在截断与写完之间恰好读到的空文件不会被加载。
- v7.3.20 只对配置文件的路径挂一次监视，按 inode 生效，没有重新挂上监视的代码：改名替换（编辑器的原子保存、以 `mv` 换上一份新文件）在旧 inode 上得到一次 Rename 事件，触发一次重新加载，此后的改动不再被监视到，网关也不报错（源码，2026-09-27 与 2026-11-28，v7.3.20；来源 13、14）。

重新加载遇到语法有误的配置时，记一条 `failed to reload config`，继续使用旧的配置；但重启时，新的进程会因为解析失败而以 1 退出，不能正常启动（源码，2026-11-28，v8.1.8 `cmd/server/main.go`、`internal/watcher/config_reload.go`；来源 14）。v7 上的一次自动化的重启曾因新旧两次启动都解析失败而停在关闭的状态（实测，2026-09-05，CLIProxyAPI v7，具体版本未记下；来源 19）。

冷启动时，`/v1/models` 返回 200，甚至凭据清单已列出订阅凭据，都不表示模型已经登记完毕。在两个隔离实例中，第一次成功查询都只列出通用来源的两个 ID，同时已能查到一份虚构的 Codex 凭据；稍后才出现该凭据的订阅模型。这里验证的是登记次序，未使用真实账户，不能据此判断登录状态。配置型来源的登记是否在监听前全部完成，未核实，首次成功的查询看不到开始监听之前的状态（实测，2026-12-19，8.1.8、8.1.31；来源 27）。

强制前缀的热加载可以通过注册变化核对。两版网关在开启 `routing.force-model-prefix` 后都移除了测试模型的裸 ID，关闭后又恢复；带前缀的 ID 始终存在。因此，仅观察带前缀的 ID 不能判断切换是否完成。在同一个兼容来源中另加一条与订阅模型同名的别名后，开启与关闭时该裸 ID 都只出现一次，带前缀的 ID 也都存在。关闭时，裸 ID 的 `owned_by` 在两版上都没有变化。因此，不能从这一项推断只有一个来源；同一来源的另一条独有别名则能反映前缀规则的切换（实测，2026-12-19，8.1.8、8.1.31；来源 27）。

只有一条同名裸路由、没有独有别名时，删除来源未必在清单中留下可辨认的变化。在只有模拟订阅的实例和另有一个无前缀兼容来源的实例中，订阅登记完成后的聚合 ID、订阅逐凭据 ID 和凭据提供方列表都相同。在后一实例中移除兼容来源后，以上三项、`owned_by` 和单模型详情在约 1.2 秒的观测期内均未变化。该实验不能证明热加载成功或失败，能证明这些读数不足以区分两种配置（实测，2026-12-19，8.1.8、8.1.31；来源 31）。

### 3.4 进程、日志与更新

- 实验以 `-config <文件>` 与 `-local-model` 两个选项启动网关；带 `-local-model` 时，启动仍然向外获取 Antigravity 与 xAI 客户端的版本号，各留下一条取不到的告警，不影响就绪（实测，2026-12-01，8.1.8；来源 5）。`-local-model` 的说明原文未摘录。
- `-h` 的第一行写版本，形如 `CLIProxyAPI Version: 8.1.8, Commit: …, BuiltAt: …`，版本号不带 `v`；用法说明在其后（源码，2026-11-28，v8.1.8 `cmd/server/main.go` 与发布流程 `release.yaml`；来源 14）。
- 启动之后 `WRITABLE_PATH` 之下建了 `logs/`（实测，2026-12-01，8.1.8；来源 5）。日志目录没有单独的配置键：环境变量 `WRITABLE_PATH`（或小写的 `writable_path`）非空时采用 `<WRITABLE_PATH>/logs`，否则采用进程当前目录下已存在且可写的 `logs/`，再否则取 `<auth-dir>/logs`；失败快照的目录由同一个函数求得，相对路径时拼到配置文件所在的目录下（源码，2026-11-28，v7.3.20 与 v8.1.8 `internal/logging/global_logger.go`、`internal/api/server_options.go`，两版逐字相同；来源 14）。同一个变量还决定管理面板静态资源的目录 `<WRITABLE_PATH>/static`（环境变量 `MANAGEMENT_STATIC_PATH` 优先）与局域网发现的元数据目录，以及 pg、object、git 三种凭据存储启用时的本地路径（源码，2026-11-28，v8.1.8；来源 14）。
- 缓存库：v8 新增一个 bbolt 单文件数据库，路径取 `server.kv-store.path`，没有写时是 `<auth-dir>/kv.db`；`server.kv-store.disabled: true` 时不建立，改用内存缓存；文件缺失时重建空库。读到的写入点存放推理内容的重放缓存、对话签名、Claude 联网搜索结果、会话到凭据的映射与 Antigravity 的模型枚举，都带存活期；读到的写入点里没有 OAuth 令牌或 API key，没有逐个读完全部调用方（源码，2026-11-28，v8.1.8 `internal/kvstore/`、`sdk/cliproxy/kv_store.go`；来源 14）。v7.3.20 没有这个文件。
- 凭据文件的写入：v8.1.8 统一为“同目录写临时文件、同步、改名”，权限显式为 0600，所以凭据文件的 inode 每写一次就变；Codex 凭据另在凭据目录下建一个 `.lock` 文件（源码，2026-11-28，v8.1.8 `sdk/auth/filestore.go`、`internal/misc/credentials.go`、`internal/auth/codex/`；来源 14）。v7.3.20 是原地截断或 `os.Create`，权限依赖进程的 umask。
- 订阅的登录是主程序的选项，例如 `-codex-login`（“Login to Codex using OAuth”）、`-codex-device-login`（“Login to Codex using device code flow”）、`-antigravity-login`（“Login to Antigravity using OAuth”），另有 `-no-browser`、`-oauth-callback-port` 与 `-login-proxy`（源码，`cmd/server/main.go`，2026-11-29，默认分支，对照 8.1.8；来源 4）。登录模式在读取配置之后才执行，所以同样会触发 §3.2“写回”所说的写回（源码，2026-11-28，v8.1.8；来源 14）。
- 没有找到网关二进制的自动更新：对 `cmd/server/main.go` 检索 `update`，只命中管理面板的 `managementasset.StartAutoUpdater`；对仓库以 `gh search code` 检索 `selfupdate` 与 `self-update`，都没有结果（源码，2026-11-29；来源 4）。这只说明这两处没有。管理面板默认会从 GitHub 发布页下载并定期更新，`management.disable-control-panel: true` 关闭面板的下载与路由（官方文档，示例配置，2026-11-29，原文未摘录；来源 2）。`GET /server/latest-version` 只查询：“latest GitHub release tag. It does not download assets.”（官方文档，management/apiv8 页，2026-11-29；来源 1）。
- 发布页的每个版本都带 darwin、freebsd、linux、windows 的压缩包与一份 `checksums.txt`，linux 另有 `_no-plugin` 变体（官方文档，发布页，2026-11-29，对照 8.1.8；来源 3）。

### 3.5 启动之后的对外连接

网关只监听配置里的端口（pprof 与局域网发现缺省关闭），但启动之后缺省就有几处对外的 HTTPS 连接（源码，2026-11-28，v8.1.8；来源 14）：

| 连接 | 何时 | 怎样关闭 |
| --- | --- | --- |
| 模型目录 `models.json`、`codex_client_models.json`、`devin_models.json`，目录源 `https://raw.githubusercontent.com/router-for-me/models/refs/heads/main/`，备用 `https://models.router-for.me/` | 启动时抓取一次，之后每 3 小时一次 | 不显式指定目录来源，启动时使用 `-local-model` 加载内嵌目录。8.1.31 的示例配置将显式来源写为 HTTP 地址或绝对路径，显式来源优先于该选项（官方文档与实测，2026-12-19；来源 33） |
| 管理面板资源（GitHub 发布接口与一个回退页） | 启动时一次，之后定期 | `management.disable-control-panel` 或 `disable-auto-update-panel` 为真 |
| Antigravity 客户端的版本清单 | 启动时一次，之后定期；不看有没有 Antigravity 凭据 | 没有找到关闭的键 |
| xAI Grok CLI 的版本（`registry.npmjs.org`），v8 新增 | 启动时一次，之后每 3 小时 | 没有找到关闭的键 |

这些后台连接取哪个代理：v8.1.8 的模型目录 updater 使用 `http.DefaultClient`，只读进程环境里的代理变量，不看 `requests.proxy-url`（源码，2026-12-03，v8.1.8 `internal/registry/catalog_sources.go`；来源 15）。v7.3.20 上，三个目录 updater 与 Antigravity 版本清单的刷新都使用没有另行配置的 `http.Client`，同样经环境变量取代理；管理面板的 updater 使用 `proxy-url`（源码，2026-09-27，v7.3.20；来源 13）。v8.1.8 上面板、Antigravity 与 xAI 三者各取哪个代理，未核实（按 7.3.20 读）。所以网关的常驻外联是否经过代理，取决于网关进程从父进程继承的环境变量，不只取决于配置。模型请求与管理接口代发的请求取代理的次序见 §10.2“出站的代理”。

## 4. 生成的配置用到的键

核对：2026-11-29

下表是一份 v8 配置里与服务、鉴权、来源组与规则有关的键。“实验接受”指这个键写在 §2“读数怎样得到”的临时配置里、网关正常启动并照此工作（实测，2026-12-01，8.1.8；来源 5）。

| 键 | 含义与读数 | 出处 |
| --- | --- | --- |
| `config-version` | 取 8 | 示例配置（来源 2）；实验接受 |
| `server.host`、`server.port` | 监听的地址与端口 | 实验接受 |
| `server.kv-store.path` | 网关的缓存库文件，见 §3.4“进程、日志与更新” | 实验接受；源码（来源 14） |
| `server.server-id` | 网关的标识，缺少时启动时生成并写回（§3.2“写回”） | 示例配置（来源 2）；实测 |
| `management.secret-key` | 管理密钥，明文在启动时换成 bcrypt 哈希；为空时管理接口的路由返回 404 | 文档（来源 1）；实测 |
| `management.disable-control-panel` | 为真时不下载管理面板，也不提供面板的路由 | 示例配置，原文未摘录（来源 2）；实验接受 |
| `access.api-keys` | 下游客户端的 key 列表；客户端以 `Authorization: Bearer <key>` 或 `x-api-key` 带上 | 实验接受（两种请求头都读到成功） |
| `oauth.auth-dir` | OAuth 凭据的目录，热加载同样监视这个目录 | 文档（来源 1）；实验接受 |
| `observability.logs.debug` | 为真时调试日志写出每次请求的档位处理（§5.3“调试日志”） | 实验接受 |
| `routing.force-model-prefix` | 为真时不带前缀的请求只使用没有前缀的凭据；缺省 `false` | 示例配置（来源 2） |
| `api-keys.openai-compatibility[]`、`api-keys.claude[]`、`api-keys.codex[]` | 三组来源；每项都有 `name`、`prefix`、`base-url`、`keys[].api-key` 与 `models[]` | 实验接受 |
| 来源项的 `prefix` | 客户端以 `<prefix>/<模型>` 指定这个来源：“Optional model prefix. Clients call `prefix/model`.” | 文档，options 页（来源 1）；实测 |
| 来源项的 `disable-cooling`、`request-retry` | 实验里写成 `true` 与 0 | 实验接受；含义见 §10.1“缺省值” |
| `models[].name`、`models[].alias` | 上游的模型名与客户端看到的别名 | 示例配置（来源 2）；实测 |
| `models[].display-name`、`models[].max-context-length` | 显示名与上下文长度 | 示例配置与 options 页，原文未摘录（来源 1、2） |
| `models[].thinking.levels` | 这个模型受支持的推理档位，见 §5“推理档位：`thinking.levels` 与网关的夹紧” | 文档（来源 1、2）；实测 |
| `models[].input-modalities` | 模型条目接受的输入模态，见表下 | 源码与示例配置（来源 2、4） |
| `requests.payload.override`、`requests.payload.filter` | 改写与删去发往上游的请求体字段，见 §6“`requests.payload` 的规则” | 示例配置（来源 2）；实测 |

`models[].input-modalities` 是 v8.1.8 配置结构里模型条目的一个字段，写作 `InputModalities []string`，YAML 键名 `input-modalities`（源码，`internal/config/config_types.go`，tag `v8.1.8`，2026-12-02；来源 4）。示例配置在 `openai-compatibility` 的模型条目下写着“optional: declare /v1/chat/completions and /v1/responses multimodal input for Codex clients. Use [text] for upstreams that reject multimodal tool result content.”（官方文档，示例配置，2026-12-02；来源 2）。这个键在实验的配置里没有写过；网关据它对工具结果里的图片做什么，见 §12“tool_result 里的图片”的源码读法，没有实测的读数。Claude 一组的模型条目（`ClaudeModel`）没有这个字段，写了会被静默忽略（源码，2026-11-28，v7.3.20 与 v8.1.8；来源 14）。

关于来源组里模型的名字：

- 没有设 `force-model-prefix` 时，每个模型在 `/v1/models` 里带前缀与不带前缀的 id 各出现一次，例如 `oa/oa-two` 与 `oa-two`（实测，2026-12-01，8.1.8；来源 5）。v7 的源码读法是：设为真时，带 `prefix` 的凭据只注册 `prefix/模型` 这一个 id（prefix 与模型名相同时除外），没有 prefix 的 OAuth 凭据不受影响；这个键的变化在热加载时触发凭据刷新、自动重新注册模型（源码，2026-09-24，v7.3.15；来源 13）。
- 带前缀的请求发往上游之前先剥掉前缀，再应用别名，例如客户端的 id `<前缀>/vendor/model-c:floor` 发往上游时是 `vendor/model-c:floor`（源码，2026-09-24，v7.3.15；来源 13）。
- 在 `openai-compatibility` 里重复同一个 `alias` 会组成一个模型池：“The client still sees only one alias in the model list. Requests to that alias will round-robin across the upstream names below”（官方文档，示例配置，2026-11-29，对照 8.1.8；来源 2）。所以两个上游模型换算出同一个别名时，它们会合成一个池，而不是报错。
- 模型注册表按模型 id 建一条记录，几个通道共用这条记录；两个订阅通道列出同一个上游 id 时，请求会在两个通道的凭据之间路由，调用方无法指定经由哪一条（源码，2026-09-27，v7.3.20 `internal/registry/model_registry.go`；来源 13）。未核实（按 7.3.20 读）。
- `oauth.model-alias` 只作用于 OAuth 的通道：“NOTE: These aliases do not apply to any of the upstream groups under api-keys.”（官方文档，示例配置，2026-11-29；来源 2）。订阅别名也能写成带斜杠的完整 ID。在强制前缀开启时，通用来源的 `oa/model-a` 先出现在聚合清单里；订阅登记后，同一个 ID 也出现在该订阅凭据的模型清单里。因此，前缀本身不证明来源唯一（实测，2026-12-19，8.1.8、8.1.31；来源 32）。
- 示例配置另有 `models.catalog`、`models.codex-catalog` 等可选的模型目录来源，“refreshed every 3 hours”（官方文档，2026-11-29；来源 2）。

读取文件时，`oauth.model-alias` 与 `oauth.excluded-models` 各自优先于对应的旧键，判断依据是新键是否存在。`api-keys.openai-compatibility` 保留组级模型与前缀，逐项的 `keys` 转为 `api-key-entries`。`claude` 等分组则按每个 key 展开，非空值可以覆盖组级的 `models`、`prefix` 与 `excluded-models`。这里的空值指 `null`，空列表也会覆盖组级列表。配置模型登记时以别名为 ID，省略别名时使用原名；排除条件不区分大小写，通配符只有 `*`（源码，2026-12-20，8.1.31；来源 38）。

OAuth 的排除先于别名，前缀在别名之后生效。`fork: true` 保留原名，`display-name` 与 `force-mapping` 分别影响目录显示和响应中的模型名。凭据自己的 `model_aliases` 对同名别名优先，非空的 `excluded_models` 取代该凭据的全局排除条件。因此只查阅全局配置不能确认逐凭据的实际注册（官方文档与源码，2026-12-20，8.1.31；来源 38）。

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

- 不带 `thinking` 字段、只带 `output_config.effort`：OpenAI 兼容与 Codex 两组照样换算并夹紧；Claude 一组不校验也不删去，档位原样到达上游，即使不在 `levels` 里。
- 带 `thinking: adaptive`、不带档位：OpenAI 兼容与 Codex 两组发出 `high`；Claude 一组只转发 `thinking`。
- 两样都不带：OpenAI 兼容一组不发档位，Codex 一组发出 `low`。

文档的对应写法：OpenAI 兼容一组的缺省“`levels: ["low","medium","high"]`”，并且“Exceeding levels (e.g. "max", "xhigh") are clamped to "high"”（官方文档，示例配置，2026-11-29，对照 8.1.8；来源 2），与实测相符。模型名后缀括号一节写“Level-based models enforce their supported effort levels; unsupported values return HTTP 400.”（官方文档，thinking 页，2026-11-29；来源 1）；实测里只有 Claude 一组返回 400，OpenAI 兼容与 Codex 两组夹紧而不报错。两者是否矛盾，取决于文档这句只说后缀括号的写法、还是也说请求体里的档位，文档没有写明，未核实。

源码的读法与上表一致：OpenAI 兼容的模型条目不写 `thinking`（并且不是图像模型）时，注册时被赋予 `["low", "medium", "high"]`，所以不会被剥掉档位，这一类配置节也就没有任何写法能让网关不转发档位；Claude 一组不写 `thinking` 时按上游名查网关内置的静态目录，查不到（自定义的上游名）即没有思考能力，按 claude 格式剥掉 `thinking` 与 `output_config.effort`；例外是上游名恰好是内置目录里的 Claude 型号名，这时采用内置的档位，仍然会转发档位（源码，2026-11-28，v7.3.20 与 v8.1.8 `sdk/cliproxy/service_models.go`、`internal/thinking/apply.go`、`strip.go`；来源 14）。v8.1.8 另有一条 v7 没有的分支：来源与目标都是 claude 协议、没有模型名后缀、请求体里没有 `thinking` 字段时直接返回，不剥 `output_config.effort`，注释是“Native Claude effort is independent of thinking activation”（源码，2026-11-28，v8.1.8 `internal/thinking/apply.go`；来源 14），与上面“不带 `thinking` 字段、Claude 一组原样到达”的实测一致。

模型条目上另可写 `thinking.min`、`thinking.max`、`thinking.zero-allowed`、`thinking.dynamic-allowed`（官方文档，options 页，2026-11-29，原文未摘录；来源 1）。模型名之后加括号也能指定档位或预算，例如 `<模型>(high)`：“The proxy strips the parentheses before routing and applies the derived settings to the request.”（官方文档，thinking 页，2026-11-29；来源 1）。模型名后缀优先于请求体里的 thinking 参数（源码，2026-09-24，v7.3.16 `internal/thinking/apply.go`；来源 13）。

思考预算的夹紧与档位的夹紧是两段独立的代码。`thinking: budget zero not allowed` 这条告警出自预算的夹紧：v8.1.8 的 `internal/thinking/validate.go` 第 350 至 358 行在预算为 0 而模型不允许 0 时先写这条 warn，之后才对只有档位、没有预算范围的模型直接返回（源码，2026-12-07，v8.1.8；来源 16）。v7 的读法是：客户端不带 thinking 或显式关闭时，目标格式不是 claude 的分支一律以预算 0 调用这个函数，所以每个只有档位的模型的无 thinking 请求都会记一条 warn，实际的请求不受影响（源码，v7.2.146，读取日期未留存，早于 2026-09-24；来源 13）。v8.1.8 上调用这个函数的路径没有重读，未核实（按 7.3.20 读）。

### 5.3 调试日志

打开 `observability.logs.debug` 之后，调试日志对每次请求写出三种行：`thinking: original config from request … level=…`、`thinking: level clamped … original_value=… clamped_to=…` 与 `thinking: processed config to apply … level=…`（实测，2026-12-01，8.1.8；来源 5）。据此可以从日志核对一次请求的档位被怎样处理；info 级的日志看不到实际的档位。

### 5.4 订阅来源

经 OAuth 登录的订阅来源没有假上游可用，下面几件未核实，要在真实的订阅来源上以调试日志核对：

- 订阅的 Codex 来源是否与 Codex 的 API key 来源同样夹紧。两者在 `requests.payload` 规则里的协议名是否相同，同样没有读数。
- Antigravity 来源怎样夹紧，规则里档位的路径是什么。订阅来源的模型定义里 `thinking` 的键见 §7.2“模型定义”。

v7.3.20 的源码读法如下，在 v8.1.8 上没有重读，未核实（按 7.3.20 读）（源码，2026-09-27，v7.3.20；来源 13）：

- Codex 路径：`thinking.type` 为 adaptive 或 auto 时，读取 `output_config.effort`，原样写入 `reasoning.effort`，再按动态的模型定义夹紧；adaptive 而没有 effort 时取 xhigh。只给 `output_config.effort`、不给 adaptive 的请求按缺省的 medium 发送；不带 thinking 的请求固定为 medium。`enabled` 经 `budget_tokens` 换算，`disabled` 换算成预算 0。模型定义没有给出 `dynamic_allowed` 时沿用 false。
- Antigravity 路径：adaptive 加 effort 写入 `thinkingLevel`；已配置的定义都要求 `dynamic_allowed = true`。

这组读法与 §5.2“档位到达上游时变成什么”在 v8.1.8 的 Codex API key 来源上的实测不同（实测里“带 adaptive、不带档位”发出 `high`，“两样都不带”发出 `low`）；两条路径的差别是版本造成的还是 OAuth 与 API key 两种来源本来不同，未核实。

另有几点与后端有关（源码与实测，2026-09-24，CLIProxyAPI 7.3.16；来源 13、19）：Antigravity 模型 id 里的 `-high` 与 `-low` 是上游分配的真实模型名，并不表示推理档位（§14.2“模型 id 与冷却”）；Antigravity 返回的思考内容是空字符串，加密的内容在 signature 里；DeepSeek 的 Anthropic 端点经 Claude 一组直连，不做协议转换，`base-url` 不带 `/v1`，思考的内容以明文返回。

## 6. `requests.payload` 的规则

核对：2026-11-29

`requests.payload` 下有 `default`、`default-raw`、`override`、`override-raw`、`replace`、`filter` 几类规则；每条规则都有 `models[]` 与 `params`，`models[]` 的每一项都可以写 `name`（支持通配）、`protocol`、`from-protocol`、`headers`、`match`、`not-match`、`exist`、`not-exist`，`params` 是请求体里的路径（gjson 与 sjson 的写法）到取值的映射（官方文档，示例配置，2026-11-29，对照 8.1.8，原文未摘录；来源 2）。`protocol` 的取值有 openai、gemini、claude、codex、antigravity、meta；`replace` 是 v8 新增的字符串替换，示例配置写它“runs after overrides, before filter”（源码与官方文档，2026-12-03，v8.1.8；来源 15）。实验里 `filter` 规则的 `params` 写成要删去的路径列表（实测，2026-12-01，8.1.8；来源 5）。示例配置里有一条 `override` 规则，形如下面这样，原文的 `name` 是一个按模型家族的通配，这里换成占位：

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

在 8.1.31 的模拟 Codex 接口上，分别只提供 `X-Claudex-Tier: fast` 与对应的规则、只提供请求体的 `speed: fast`、只提供 `service_tier: priority`，三次都收到了 `service_tier: priority`。三者都省略时没有服务档。携带专用头的模拟 OpenAI、OpenRouter 和 Anthropic 兼容请求都没有因此加上优先档，各模拟上游都没有收到专用头。这只验证了请求转换，不能证明订阅调度、速度或扣量（实测，2026-12-19，8.1.31；来源 34）。

`headers` 规则在订阅的 Codex 来源上是否同样使上游收到 `service_tier`，未核实：订阅来源没有假上游可用，要在真实的订阅来源上以调试日志或上游的应答核对。v7 上按请求头匹配的规则在运行中的网关上有过三项旁证：同形态的 filter 规则删掉 `input` 之后上游返回 400；同一个匹配块注入 `max_output_tokens: 1`，Codex 上游以 400“Unsupported parameter”拒收，不带这个头的一次请求则正常；Claude Code 2.1.280 的 `claude -p` 发出的请求都带 `ANTHROPIC_CUSTOM_HEADERS` 里的头（实测，2026-09-14 至 2026-09-23，网关版本未记下；来源 19）。匹配请求头的函数是 `helps/payload_helpers.go` 的 `payloadHeadersMatch`（源码，2026-11-08，v7.3.20；来源 13）。

Fast 的字段：Claude 格式请求的顶层 `speed: "fast"`，或者 `service_tier` 为 `fast` 或 `priority`，都由 Claude 到 Codex 的转换器映射成 Responses 顶层的 `service_tier: "priority"`，其他的值不转发（源码，2026-12-07，v8.1.8 `internal/translator/codex/claude/codex_claude_request.go` 第 635 至 640 行与第 689 至 700 行；来源 16）。v7.3.20 上 `ultrafast` 保持为 `ultrafast` 转发（源码，2026-11-08，v7.3.20 同一文件；来源 13）；v8.1.8 的归一化函数只认 `fast` 与 `priority`，`ultrafast` 不再转发。执行器发出请求之前删去的字段清单里不含 `service_tier`，所以它随请求出站（源码，2026-09-24，v7.3.16；来源 13）。所以经 payload 规则注入 `service_tier` 与经请求体的 `speed` 是两条可以并存的途径。Codex 一侧应用规则之后会重设 `model`，所以删掉 `model` 的规则不起作用（源码，2026-09-24，v7.3.16 `codex_executor_execute.go`，这个文件此后有改动，未核实（按 7.3.20 读）；来源 13）。

Fast 是否生效，在 v7 的链路上看不到确认：上游不回显 tier，网关不记录出站的 payload，Codex 到 Claude 的响应转换没有 `service_tier` 或 `usage.speed` 的回显（源码，2026-09-24，v7.3.16；来源 13）。v8.0.39 与 v8.0.40 的发布说明写用量报告带上 payload 规则之后实际出站的 service tier、Claude 的 `usage.speed` 传入响应的 service tier（官方文档，2026-11-08；来源 17）；v8.1.8 的 `codex_claude_response.go` 里检索不到 `service_tier` 与 `speed`（源码，2026-12-07，v8.1.8；来源 16），这两条说明落在哪个文件、Claude 格式的响应里能否读到实际的 tier，未核实。

## 7. 管理接口与 `/v1/models` 的应答形状

核对：2026-11-29

### 7.1 鉴权与路径

v8 的管理接口在 `/v8/management` 之下，每次请求都带 `Authorization: Bearer <key>` 或 `X-Management-Key`；`management.secret-key` 为空时这些路由返回 404；“`/v0/management` remains available for existing clients, but it is near deprecation.”（官方文档，management/apiv8 页，2026-11-29，对照 8.1.8；来源 1）。v8 的端点包括配置的读写（`/config`、`/config/<path>`、`/config.yaml`）、`GET /server/latest-version`、`POST /requests/api-call`、`GET /routing/model-definitions/:channel`、凭据（`GET /credentials`、`GET /credentials/models` 等）与可观测（日志与用量队列）几类（官方文档，2026-11-29；来源 1）。文档的端点清单里没有通用的额度读取端点（官方文档，2026-11-29；来源 1）。

管理密钥等同于全部凭据的使用权，因为 `requests/api-call` 可以使用任意一份凭据向任意 URL 发出请求（§7.4“`requests/api-call`”）。鉴权失败 5 次之后，这个来源的 IP 被封 30 分钟；非本机的请求在没有允许远程时被拒绝（源码，2026-11-28，v8.1.8 `internal/api/handlers/management/handler.go`；来源 14）。v0 与 v8 两组路由在 v8.1.8 上的对应见 §7.6“其余端点与带凭据的字段”。

`GET /v8/management/config` 及其子路径由 `ConfigV8` 处理。应答取自磁盘上配置文件的快照，`ETag` 也取自该快照，不是运行进程采用这份配置的证明（源码，2026-12-19，v8.1.31；来源 28）。

### 7.2 模型定义

`GET /v8/management/routing/model-definitions/<通道>` 返回 `{"channel": …, "models": […]}`，条目的键有 `id`、`display_name`、`context_length`、`thinking`、`supportedInputModalities`、`supportedOutputModalities`、`type` 等（实测，2026-12-01，8.1.8；来源 6）。文档将这个端点称为静态的目录（官方文档，2026-11-29，原文未摘录；来源 1）。v0 的同一个处理函数在 `/v0/management/model-definitions/:channel`，未知的通道返回 400；这个端点与 `auth-files/models` 直接写出响应，不经过模型列表的插件拦截器（源码，2026-09-24 与 2026-11-28，v7.3.15 与 v8.1.8；来源 13、14）。

- 文本与图像条目的区别：`codex` 通道的文本条目，`supportedOutputModalities` 是 `["text"]`；图像一类的条目，`context_length`、输入输出模态与 `thinking` 都是空的。`antigravity` 通道里一个能出图的条目，输出模态是 `["text", "image"]`，`context_length` 为空；其余条目是 `["text"]`（实测，2026-12-01，8.1.8；来源 6）。
- `thinking` 的键：`codex` 通道的条目里只有 `levels`；`antigravity` 通道的条目里有 `levels`、`min`、`max`、`dynamic_allowed`、`zero_allowed` 中的若干个，其中有一个文本条目没有 `thinking`（实测，2026-12-01，8.1.8；来源 6）。v8.1.8 的 `ThinkingSupport` 另有 `disable_type`（源码，2026-11-28，v8.1.8；来源 14）。

`GET /v8/management/credentials/models?name=<文件名或标识>` 返回 `models` 数组，条目包含 `id`，还可能有 `display_name`、`type`、`owned_by`。处理函数按文件名或 ID 在凭据管理器中查找，再用得到的 ID 查询运行中的模型注册表；找不到凭据时仍以传入的名字查询注册表。因此，HTTP 200 与空数组不能证明凭据存在或登录有效，静态模型定义也不能证明凭据已登记该模型（源码，2026-12-19，v8.1.31；来源 28）。

隔离实例的凭据清单里，模拟文件的 `name` 与文件名相同。将带空格和加号的名字按查询参数编码后，逐凭据接口列出的 ID 全部出现在聚合清单里，不包含同一实例中另行配置的通用来源模型。该实验只核对文件型凭据，不能用这个接口枚举配置中的 API key 来源（实测，2026-12-19，8.1.8、8.1.31；来源 27）。

### 7.3 凭据清单与额度信号

`GET /v8/management/credentials` 返回 `{"files": […], "observed_at": …}`，条目的键有 `provider`、`auth_index`、`account`、`status`、`quota`、`cooldowns` 等，Codex 的条目另有 `model_quotas`（实测，2026-12-01，8.1.8；来源 6）。

- `quota` 是 `{"observed_at": …, "signals": {…}}`，`signals` 的键是上游的响应头，例如 `X-Codex-Primary-Used-Percent`、`X-Codex-Primary-Window-Minutes`、`X-Codex-Secondary-Window-Minutes`、`X-Codex-Plan-Type`、`X-Codex-Active-Limit`（实测，2026-12-01，8.1.8；来源 6、7）。
- `model_quotas` 按模型 id 各有一份同样形状的记录，图像一类的模型在其中（实测，2026-12-01，8.1.8；来源 6）。
- 逐模型信号中的 `X-Codex-Secondary-Window-Minutes` 可以是字符串 `"0"`，同时账户用量接口可以只返回一个有效的主窗口。这个零值不表示账户额度为零。它是否为上游约定的次窗口缺失标记，尚无官方说明可核实（实测，2026-12-21，CLIProxyAPI 8.1.31；来源 39）。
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
| `cooldowns` | 每个条目都有 | 网关以 home 模式运行时为 null，否则是没有到期的冷却列表，每项都有 `scope`（`credential` 或 `model`）、`reason`、`retry_at`、`remaining_seconds` 等；源码注明空列表不说明凭据可用 |
| `tos_appeal_url`、`tos_appeal_url_text` | 只在 v8，并且有值时 | Antigravity 的上游以 `TOS_VIOLATION`（403 `PERMISSION_DENIED`）拒绝时，网关将凭据设为 `status=disabled`、`disabled=true`、`unavailable=true`、`status_message=tos_violation`，并将错误里的申诉信息写入凭据的元数据（`sdk/cliproxy/auth/conductor_cooldown.go` 的 `persistTOSAppealMetadata`）；清单原样转出 |

调和（`reconcileAuthFileCooldownState`，`auth_files.go` 543-659 行）的要点：停用时一律报 `status=disabled`，`unavailable` 保持存储的值；持续的认证失败报 `unavailable=true`、`status=error`，需要重新登录并且说明为空时补成 `unauthorized (refresh token invalid)`；有尚未到期的凭据一级冷却时同样报 `unavailable=true`、`status=error`；只有部分模型在冷却时整份凭据报可用。对停用的凭据，调和只将 `status` 定为 `disabled`，`unavailable` 与 `status_message` 原样取凭据对象上的值（547-556 行），不保证前者为真、后者带有说明；所以判断停用要看 `disabled` 与 `status`，不看这两个键（源码，tag `v8.1.8`，2026-12-06；来源 12）。

`cooldowns` 每个元素的完整字段是 `scope`、`model_key`（可以缺席）、`reason`、`retry_at`、`remaining_seconds`、`backoff_level`、`http_status`（可以缺席）；`reason` 取源码里的封闭枚举（quota、credential_quota、cloudflare_challenge、transient_error、unauthorized、payment_required、not_found、invalid_grant、model_not_supported、unknown，v8 另有 `transient_rate_limit`），不回显上游原文（源码，2026-09-24 与 2026-11-28，v7.3.15 与 v8.1.8 `sdk/cliproxy/auth/cooldown_view.go`；来源 13、14）。`model_key` 由 `canonicalModelKey` 求得，这个函数只剥掉 `model(value)` 形态的档位后缀（源码，2026-11-08，v7.3.20 `sdk/cliproxy/auth/selector.go`；来源 13）；`model_key` 与网关的模型 id 是否字面一致，未核实，缺少一次真实冷却之下的读数；旁证是 `main.log` 冷却行里选择层使用的模型名与去掉 `[1m]` 的模型 id 字面一致，但那不是凭据清单的这个字段本身（实测，2026-09-24，7.3.16；来源 19）。

一次读数里，条目的键另有 `type`、`account_type`、`adopted`、`created_at`、`failed`、`success`、`inference_verified`、`last_refresh`、`renewal_verified`、`runtime_only` 等（实测，2026-12-05，8.1.8；来源 11），claudex 只读取上表的状态类字段。v7 的条目另有 `email`、`project_id`（Antigravity）、`id_token` 的四个 claim（Codex）、20 个 10 分钟桶的 `recent_requests`、`label`、`source`、`path` 等（实测，2026-09-24，7.3.16；来源 19）。判读时有三点要注意：`status` 为 `pending`（等外部动作，例如多因素认证）、`refreshing` 或 `unknown` 时，清单不另给不可用的标志；网关以 home 模式运行时 `cooldowns` 为 null，凭据一级的冷却这时只表现为 `status=error`、`unavailable=true`，与持续的认证失败无从区分；一个通道有没有模型，要拿模型定义与 `/v1/models` 对照才知道，凭据清单本身不给出（源码，tag `v8.1.8`，2026-12-06；来源 12）。

凭据清单只列出文件型与只在运行时存在的凭据：v8.1.8 的 `isAuthFileListable` 对没有 `path` 的凭据只在它是运行时凭据时才列出，而配置里的 API key 凭据没有 `path`；同一个函数也不列出只在运行时存在而被停用的凭据（源码，2026-12-07，v8.1.8 `auth_files.go` 第 267 至 284 行；来源 16）。所以通用来源（OpenAI 兼容与 Claude 两组）的凭据与它们的冷却，经凭据清单不可观测。

8.1.31 的管理接口单独返回 `requires_sign_in`，值为真时还给出 `next_action: sign_in`。模型注册代码另行检查 `Disabled`。仅凭模型出现在清单里，不能推断其凭据的登录状态（源码，2026-12-20，8.1.31；来源 37）。在假网关保留模型注册的情况下，一份需要重新登录的凭据与另一份健康凭据可以登记不同模型。按来源汇总只能确认来源有可用凭据，不能代替按模型核对。这个对照没有验证真实凭据失效之后注册会保留多久（实测，2026-12-20；来源 36）。

### 7.4 `requests/api-call`

`POST /v8/management/requests/api-call` 以网关已存的凭据代发一个请求，与 v0 的 `/v0/management/api-call` 是同一个处理函数（源码，`internal/api/server_management_v8.go` 与 `internal/api/handlers/management/api_tools.go`，tag `v8.1.8`，2026-12-02；来源 4）。

- 请求体是 JSON：`auth_index`（可选，也接受 `authIndex`、`AuthIndex`，取自凭据清单的 `auth_index`）；`method`（必填）；`url`（必填，绝对地址）；`proxy_url`（可选）；`header`（可选，字符串到字符串的映射，其中的 `$TOKEN$` 由网关换成所选凭据的访问令牌或 API key）；`data`（可选，原样的请求体，字符串）（源码，tag `v8.1.8`，2026-12-02；来源 4）。`$TOKEN$` 在 `header` 与 `data` 里都会被替换，在 JSON 的请求体里按字符串转义；取值也包括凭据元数据里的 `api_key` 与 `session_token`，Antigravity 的令牌过期时自动刷新（源码，2026-09-24，v7.3.15；来源 13）。
- 应答：处理本身成功时 HTTP 200，应答体是 `{"status_code": <上游的状态码，整数>, "header": {<名字>: [<取值>, …]}, "body": "<上游的应答体，字符串>"}`；`header` 的取值是字符串的列表（源码，tag `v8.1.8`，2026-12-02；来源 4）。
- 请求体不能解析时 HTTP 400 `{"error": "invalid body"}`；带了 `$TOKEN$` 而凭据或令牌取不到时同样 HTTP 400（源码，tag `v8.1.8`，2026-12-02；来源 4）。
- 代理的取舍依次是请求的 `proxy_url`、凭据的 `proxy_url`、配置的 `proxy-url`，都没有时直连，不使用环境里的代理（源码，tag `v8.1.8`，2026-12-02；来源 4）。
- 调用方在网关应答之前断开时，网关按请求的上下文取消，并记一条 502（实测，2026-09-24，CLIProxyAPI 7.3.x；来源 19）。

### 7.5 其余几个应答

- `GET /v8/management/server/latest-version` 返回 `{"latest-version": …}`（实测，2026-12-01，8.1.8；来源 6）。
- `GET /v8/management/config/server` 返回 `host`、`port`、`server-id`、`tls` 几个键（实测，2026-12-01，8.1.8；来源 6）。
- `GET /v1/models` 以客户端的 key 作 `Authorization: Bearer` 请求，返回 `{"data": [{"id": …, …}, …]}`，列出当前可以路由的全部模型（实测，2026-12-01，8.1.8；来源 5）。源码读法是条目另有 `object`、可以缺席的 `created` 与 `owned_by`；带 `Anthropic-Version` 头或 User-Agent 以 `claude-cli` 开头的请求走 Claude 形态的分支，其余走 OpenAI 形态（源码，2026-11-28，v8.1.8 `internal/api/server_routes.go`、`sdk/api/handlers/openai/openai_handlers.go`；来源 14）。

### 7.6 其余端点与带凭据的字段

v8.1.8 里 v0 与 v8 两组路由同时存在，与 claudex 有关的几个对应如下（源码，2026-12-07，v8.1.8 `internal/api/server_management.go`、`server_management_v8.go`；来源 16）：

| 作用 | v0 | v8 |
| --- | --- | --- |
| 凭据清单 | `GET /auth-files` | `GET /credentials` |
| 一份凭据可用的模型 | `GET /auth-files/models` | `GET /credentials/models` |
| 删去一份凭据 | `DELETE /auth-files?name=<文件名>` | `DELETE /credentials` |
| 清掉本地的冷却 | `POST /reset-quota`（body 为 `auth_index`） | `POST /routing/cooldown/reset` |
| 按 key 的成功与失败计数 | `GET /api-key-usage` | `GET /observability/usage/api-keys` |
| 用量队列 | `GET /usage-queue` | `GET /observability/usage/queue` |
| 插件声明的配额 | `GET /quota/providers`、`POST /quota/fetch`、`POST /quota/reset`、`/plugins/:id/quota` | 只有 `/plugins/:id/quota` |

`DELETE auth-files` 成功时返回 `{"status":"ok"}`（实测，2026-08-22，网关版本未记下；来源 19）。v8.0.5 的发布说明写“从 v8 的接口里删去已弃用的凭据配额端点”（官方文档，2026-11-08；来源 17），与上表 v8 一组没有 `quota/*` 相符，v0 一组在 v8.1.8 上仍在。

下面几处字段与端点带有凭据或能动用凭据：

- 凭据清单的 `account`：凭据为 OAuth 时是 email，为 API key 时是 API key 本体（源码，2026-11-08，v7.3.20 `sdk/cliproxy/auth/types.go` 的 `AccountInfo`；v8.1.8 同名函数的写法相同，2026-11-28；来源 13、14）。
- v7 的 `status_message` 是上游错误原文的直接投影（源码，2026-11-08，v7.3.20 `conductor_cooldown.go`；来源 13）；v8 经 `SanitizeRenewalMessage` 处理（§7.3“凭据清单与额度信号”），这个处理是否去掉了上游原文里的认证材料，未核实。
- 按 key 的计数（`api-key-usage`）按来源、再按 `base-url|key` 给出成功与失败的计数，不含 token 数；其中的 `key` 是完整的 API key 字面量作 JSON 键名，不截断、不掩码（源码与实测，2026-09-24，v7.3.15 与 7.3.16；来源 13、19）。v8 路径的应答形状未核实（按 7.3.20 读）。
- 用量队列不做聚合：打开 `usage-statistics-enabled` 时，每个请求都有一条记录进入内存队列，读取是破坏性的（取出最旧的一条），缺省只保留 60 秒；记录含 API key、客户端 IP、User-Agent、session id 与推理档位，v7.3.16 起另带 request ID 与 trace ID（源码，2026-09-24，v7.3.16；来源 13）。未核实（按 7.3.20 读）。
- 插件的配额端点不自带任何 provider，能力全靠插件，或者凭据元数据里的声明式探针 `quota_probe`；这些端点将凭据的元数据与属性（含 access token、refresh token 与 api key）整份交给插件，所以安装任何声明配额 provider 的插件，等于将全部凭据的明文交出去；探针在凭据清单里原样回显，写死在探针里的 key 也随之回显，使用 `$TOKEN$` 占位则不会（源码，2026-09-24，v7.3.15；来源 13）。未核实（按 7.3.20 读）。
- `oauth-callback` 的 GET 与 POST 注册在鉴权组之外，不需要管理密钥（源码，2026-12-07，v8.1.8 `server_management.go` 第 25、26 行；来源 16）。v7.3.16 的服务根上另有 `GET /callback` 与 `GET /devin/callback` 两条无鉴权的路由，只在存在待决的 Devin OAuth 会话时将回调写成文件，否则返回 400（实测，2026-09-24，7.3.16；来源 19）。
- 管理密钥在配置里可以写明文或它的 bcrypt 哈希，见 §3.2“写回”。

## 8. 订阅额度与余额的上游接口

核对：2026-09-01

本节的接口都在网关之外，返回结构不随网关的版本变化；Codex 与 Antigravity 两个经网关的 `requests/api-call` 以已存的凭据代发，OpenRouter 与 DeepSeek 直连，并行智算云没有可编程的接口（§8.5“DeepSeek 与并行智算云”）。读数只取键名与不属于账户的标量。

### 8.1 Codex 的用量接口

经 `api-call` 转发 `GET https://chatgpt.com/backend-api/wham/usage`，这是非官方的接口（实测，2026-11-08，CLIProxyAPI 7.3.20；来源 7）。返回的键：

- `plan_type`；
- `rate_limit.primary_window` 与 `rate_limit.secondary_window`，各有 `limit_window_seconds`、`used_percent`（整数的百分比）、`reset_after_seconds`、`reset_at`；
- `credits`，是对象，键为 `has_credits`、`unlimited`、`overage_limit_reached`、`balance`、`approx_local_messages`、`approx_cloud_messages`，后两个是两个数的数组；
- `model_usage`，条目的键为 `available`、`available_at`、`credits_would_enable`；
- `rate_limit_reset_credits`，带 `available_count` 与 `applicable_available_count`；
- 另有 `additional_rate_limits`、`code_review_rate_limit`、`spend_control`、`rate_limit_reached_type`、`promo`。

窗口的个数与时长不固定：一次读数是 5 小时的主窗口加 7 天的次窗口（`limit_window_seconds` 为 18000 与 604800）；更早的一次读数只有一个 7 天的主窗口，`secondary_window` 为 `null`（实测，2026-11-08 与 2026-09-24，CLIProxyAPI 7.3.20 与 7.3.2；来源 7）。窗口是否随账户的计划而变，是推断，没有更多的读数。

### 8.2 Antigravity 的额度汇总

经 `api-call` 转发 `POST …/v1internal:retrieveUserQuotaSummary`，请求体是 `{"project": <project_id>}`；2026-11-08 的请求在 `daily-cloudcode-pa.googleapis.com` 上返回 200（实测，2026-11-08，CLIProxyAPI 7.3.20；来源 7）。claudex 0.5.1 依次向 `daily-cloudcode-pa.googleapis.com`、`daily-cloudcode-pa.sandbox.googleapis.com` 与 `cloudcode-pa.googleapis.com` 三个域名发这个请求（源码，2026-12-07，claudex 0.5.1；来源 26）。

- 返回的结构是 `groups[].buckets[]`。桶的键为 `bucketId`、`displayName`、`remainingFraction`（0 到 1 的剩余比例）、`resetTime`（ISO 时刻）与 `window`（`5h` 或 `weekly`），有的桶另带 `description`；组带 `displayName` 与 `description`，顶层另有一段 `description`（实测，2026-11-08 与 2026-09-24；来源 7）。
- 额度按模型家族分组，每组都有一个 5 小时桶与一个每周桶，桶里不列出模型（实测，2026-09-24，CLIProxyAPI 7.3.2；来源 7）。接口自带的说明原文是“Within each group, models share a weekly limit and a 5-hour limit. Quota is consumed proportionally to the cost of the tokens. Thus, limits will last longer with shorter tasks or using more cost-effective models. The 5-hour limit smooths out aggregate demand to fairly distribute global capacity across all users, while your weekly limit is tied directly to your individual tier.”（实测，2026-09-24；来源 7）。
- 组的个数随账户与时间而变：有的返回有两组四个桶，有的只有一组两个桶；只有一组时，组名可以是“Claude and GPT models”，没有 Gemini 一组（实测，2026-09-24 至 2026-12-05；来源 7、20）。所以当前模型属于哪个家族、返回里有没有这个家族的组，要逐次核对，不能假定第一组就是当前模型的额度。
- 上游超时或应答缓慢时这个接口返回什么形态，未取得：缺少一次自然出现的超时样本。

### 8.3 OpenRouter 的 credits

直连 `GET https://openrouter.ai/api/v1/credits`，使用推理用的 key 即可，返回 `total_credits`（累计购买）与 `total_usage`（累计使用）（实测与官方文档，2026-11-08；来源 7、8）。官方接口规范把这两个必需的数值字段放在 `data` 对象中，另列可选的 `grant_credits` 与 `grant_usage`，对应仍有效的赠送额度及其使用量。赠送额度可能有到期时间、模型或供应商限制，不能由购买余额推断（官方文档，2026-12-19；来源 23）。同一个 key 的详情另在 `GET https://openrouter.ai/api/v1/key`（官方文档，2026-11-08；来源 8），见 §8.4“OpenRouter 的 key 信息”。

### 8.4 OpenRouter 的 key 信息

`GET https://openrouter.ai/api/v1/key` 以推理用的 key 请求，返回的 `data` 有 24 个必需字段与一个可空的 `expires_at`：`label`、`limit`、`limit_reset`、`limit_remaining`、`include_byok_in_limit`、`usage` 与日、周、月用量（美元）、四个 `byok_usage*`、`is_free_tier`、`is_management_key`、`is_provisioning_key`、`budgets`、`effective_budget`、`creator_user_id`、`organization_id`、`workspace_id`、`allowed_data_regions`、`free_model_daily_requests`、`rate_limit`；其中 `rate_limit` 标为弃用，原文“Legacy rate limit information about a key. Will always return -1.”（官方文档，2026-11-08，OpenAPI `info.version` 1.0.0；来源 23）。

`free_model_daily_requests` 有 `limit`、`remaining`、`used` 三项，原文“Free-model (`:free` variant) daily request quota for the account that owns the key. … the counter resets at UTC midnight.”，`limit` 的说明是“Free-model requests the account may make per UTC day; the ceiling depends on total credits purchased and is independent of `is_free_tier`”（官方文档，2026-11-08；来源 23）。上限按累计购买的额度分为两档：累计购买不足 10 美元时每天 50 次，至少 10 美元时每天 1000 次，两档都是每分钟 20 次，按 UTC 零点重置（官方文档，2026-11-08；来源 23）。`limit` 与 `limit_reset` 是这个 key 自身的花费上限与重置周期，与账户的 credits（§8.3“OpenRouter 的 credits”）不是一回事（推断，依据是字段名与 `limit_remaining`、`include_byok_in_limit` 的并列）。

### 8.5 DeepSeek 与并行智算云

DeepSeek 直连 `GET https://api.deepseek.com/user/balance`，返回 `is_available` 与 `balance_infos[]`。`is_available` 是布尔值，原文“Whether the user's balance is sufficient for API calls.”；`balance_infos` 按币种分条，`currency` 可取 CNY 与 USD，`total_balance` 原文“The total available balance, including the granted balance and the topped-up balance.”，另有 `granted_balance` 与 `topped_up_balance`，数值都是字符串（官方文档，2026-11-08；来源 24）。

并行智算云（`llmapi.paratera.com`，后端是 LiteLLM）没有可编程的余额接口，余额与代金券的有效期只能在平台后台查看。它关闭了 LiteLLM 的全部管理路由，以推理用的 key 逐条 GET 的结果是：`/key/info`、`/user/info`、`/spend/logs` 返回 403“Management routes are disabled for this instance.”；`/global/spend` 返回 403“Virtual key is not allowed to call this route. Only allowed to call routes: ['llm_api_routes']...”；`/v1/model/info` 与 `/model/info` 被入口层以“RBAC: access denied”挡下（实测，2026-09-24；来源 25）。平台的 OpenAPI 文档只包含云服务器与容器云的资源管理接口，没有账单、余额或代金券的查询接口（出处未记下，未核实）。

推理请求的响应头里的 `x-litellm-key-spend` 是单次请求的花费，不是 key 的累计余额：同一请求反复发出时这个值恒定（GLM-5.3-Flash 恒为 `2.3e-05`），换成 Kimi-K3 变为 `1.08e-04`，换回即恢复（实测，2026-09-24；来源 25）。这个值也与平台的展示价不一致：Kimi 那次按展示价应为 0.0219 元，按 2026-09-01 读得的汇率 6.7197 折算约 0.0033 美元，响应头里只有 `1.08e-04`，相差两个数量级，说明 LiteLLM 内部配置的价格与模型广场的展示价是两套（实测，2026-09-24；来源 25）。所以 `x-litellm-key-spend` 既不能当作余额，也不能当作计费的依据，本地累计只能得到估算的下限。

响应头另带 `x-ratelimit-*`，给出 RPM 与 TPM 的余量和 team 级的配额，量级与平台标称的 RPM、TPM 相同（实测，2026-09-01；来源 25）。

## 9. OpenRouter 的公开模型目录

核对：2026-12-01

`GET https://openrouter.ai/api/v1/models` 是公开接口，不带凭据即返回 200（实测，2026-12-01；来源 9）。

- 顶层是 `{"data": [条目, …]}`。条目的键是 `alias_target`、`architecture`、`benchmarks`（只有部分条目有）、`canonical_slug`、`context_length`、`created`、`default_parameters`、`description`、`endpoints`、`expiration_date`、`hugging_face_id`、`id`、`knowledge_cutoff`、`links`、`name`、`per_request_limits`、`pricing`、`reasoning`、`supported_parameters`、`supported_voices`、`top_provider`（实测，2026-12-01；来源 9）。
- 上下文长度在顶层的 `context_length`（整数）；`top_provider` 里另有 `context_length` 与 `max_completion_tokens`。
- 单价在 `pricing`，是取值为字符串的对象，单位是每个 token 的美元数，键有 `prompt`、`completion`、`input_cache_read`、`input_cache_write`、`image`、`audio`、`web_search`、`internal_reasoning` 等；官方 `PublicPricing` 结构将 `prompt` 与 `completion` 列为必需字段，缓存两项可以缺失。供应商有多种缓存保留时长时，`input_cache_write` 是默认的 5 分钟写入单价（官方文档，2026-12-19；来源 23）。
- 推理档位在 `reasoning`，部分条目是对象、部分是 `null`。对象的键组合有六种：`{default_effort, default_enabled, mandatory, supported_efforts}`，再加 `supports_max_tokens`，`{default_effort, mandatory, supported_efforts}`，`{default_enabled, mandatory}`，`{default_enabled, mandatory, supports_max_tokens}`，`{mandatory}`。`supported_efforts` 是字符串的列表，出现过的取值是 `max`、`xhigh`、`high`、`medium`、`low`、`minimal`、`none`，按从高到低排列。例子：`{"mandatory": false, "default_enabled": false, "supported_efforts": ["high", "medium", "low", "none"], "default_effort": "medium"}`；`{"mandatory": false, "default_enabled": false}`。
- `supported_parameters` 是字符串的列表，其中与推理有关的有 `reasoning`、`reasoning_effort`、`include_reasoning`，不列出档位。
- `architecture` 里有 `input_modalities` 与 `output_modalities`，都是字符串的列表。
- `benchmarks` 是对象，只有部分条目带它。其中 `artificial_analysis` 一组是 OpenRouter 转载的 Artificial Analysis（一家独立的模型评测机构）的指数，键有 `intelligence_index`、`coding_index`、`agentic_index` 与若干分领域的指数，取值是整数或 `null`；`benchmarks` 另有 `design_arena` 一组，取值是列表（实测，2026-12-05；来源 10）。`intelligence_index` 只在一部分带 `benchmarks` 的条目里有值；`coding_index` 与 `agentic_index` 在全部条目里都是 `null`（实测，2026-12-05；来源 10）。带 `benchmarks` 的条目不都有 `artificial_analysis` 一组：267 个里有 216 个带这一组；`design_arena` 一组在这 267 个条目里都具备，可以是空列表，元素是带 `arena`、`category`、`elo`、`rank`、`win_rate` 五个键的对象（实测，2026-12-05；来源 10）。

由此，一个条目受支持的推理档位只能从 `reasoning.supported_efforts` 读出；其中 `none`、`minimal` 两个取值不属于 Claude Code 的五个档位，`reasoning` 为 `null` 或没有 `supported_efforts` 的条目读不出档位。智能指数从 `benchmarks.artificial_analysis.intelligence_index` 读出，一个条目只有一个值，不分推理档位；没有 `benchmarks`、没有这一组或者取值为 `null` 的条目读不出指数。

## 10. 其余配置键：缺省、作用与旧名

核对：2026-12-03

### 10.1 缺省值

下表是生成的配置之外常用的键（v8 路径），缺省取自 v8.1.8 的源码或示例配置（源码与官方文档，2026-12-03，v8.1.8；来源 15）：

| 键 | 缺省 | 作用 |
| --- | --- | --- |
| `requests.proxy-url` | `""` | 全局出站代理，接受 socks5、http、https；为空时走进程环境里的代理变量（§10.2“出站的代理”） |
| `requests.passthrough-headers` | `false` | 将过滤之后的上游响应头转给下游客户端，对经网关的一切路由都生效 |
| `routing.strategy` | `round-robin` | 多份凭据同时匹配时怎样选；另有 `weighted-round-robin`、`fill-first` |
| `routing.session-affinity` | `false`（`-ttl` 1h，`-subagents` true） | 会话绑定到凭据；亲和关闭时 `-subagents` 被忽略 |
| `routing.retry.request-retry` | 源码 0，文档与示例配置 3 | 首轮之后额外的凭据轮数；适用 403、408、429、500、502、503、504，来源与 key 上可以单独覆盖 |
| `routing.retry.max-retry-interval` | 源码 0，文档与示例配置 30 | 两轮之间等待冷却的最长秒数；0 或负数不等待 |
| `routing.retry.max-retry-credentials` | 0（尝试全部） | 每一轮最多换几份凭据 |
| `routing.cooldown.disable-cooling` | `false` | 全局关闭冷却；provider 与凭据层可以覆盖，越内层越优先 |
| `routing.cooldown.save-cooldown-status` | `false` | 冷却状态写成凭据旁的文件 |
| `routing.cooldown.transient-error-cooldown-seconds` | 0，表示沿用 60 秒；负数关闭 | 408、500、502、503、504、520 至 526 的冷却秒数，不含 429（§13.3“冷却”） |
| `upstream.codex.model-level-cooling`、`upstream.claude.model-level-cooling` | `false` | `usage_limit_reached` 只冷却被请求的模型，而不是整份凭据 |
| `oauth.providers.antigravity.antigravity-credits` | 源码 false，文档与示例配置 true | Antigravity 免费额度用尽（429、503）之后，改用带 Google One AI credits 的凭据重试 Claude 型号 |
| `management.allow-remote` | `false` | 非本机访问管理接口 |
| `management.disable-auto-update-panel` | `false` | 关闭面板的定期自动更新 |
| `observability.logs.logging-to-file` | `false`（写标准输出） | 应用日志写入轮转文件 |
| `observability.logs.logs-max-total-size-mb` | 0（不限） | 日志目录的总量上限，失败快照计入（§13.1“日志与失败快照的位置与轮转”） |
| `observability.logs.error-logs-max-files` | 10 | `request-log` 关闭时保留的失败快照件数 |
| `observability.logs.request-log` | `false` | 全量请求日志 |
| `observability.usage.usage-statistics-enabled` | `false` | 内存里的用量记录（§7.6“其余端点与带凭据的字段”） |
| `observability.pprof.enable`、`addr` | `false`、`127.0.0.1:8316` | 调试用的 pprof 服务 |
| `multimedia.disable-image-generation` | `false` | `true` 关闭一切生图并使 `/v1/images/*` 返回 404；`"chat"` 只关闭非图像端点上的注入；`"passthrough"` 在非图像端点上原样转发 |
| `requests.streaming.keepalive-seconds`、`bootstrap-retries` | 0、0 | SSE 心跳间隔；首字节之前的安全重试次数 |
| `requests.tls-handshake-timeout-seconds` | 0（不限） | 共享的 uTLS 客户端上游 TLS 握手的上限；注释写上游接受连接却不回应 ClientHello 时请求会无限等待，request-retry 也无法介入 |
| `upstream.codex.stream-bootstrap-buffering`、`stream-bootstrap-timeout` | `false`、`"0"` | 在首个生成事件之前缓冲握手帧，使流内的过载拒绝能换凭据重试；文档写在 `oauth.providers.codex.*`，示例配置与迁移表写在 `upstream.codex.*` |
| `server.tls.enable` | `false` | 网关以 HTTPS 监听 |
| `server.discovery.enabled` | `false` | mDNS 局域网广播 |
| `server.trusted-proxies` | `[]` | 允许提供转发 IP 头的代理 |
| `server.response-compression.enabled`、`min-bytes` | `true`、1024 | 客户端声明 zstd 或 gzip 时压缩下游响应，SSE 也在内 |
| `server.shutdown-timeout` | 0 | 收到 SIGTERM 时让在途请求完成的秒数；0 表示立即关闭连接 |
| `server.github-token` | `""`，空时用环境的 `GITHUB_TOKEN` | 网关对 GitHub 的请求（发布与资产下载） |
| `oauth.providers.aistudio.ws-auth` | `true` | `/v1/ws` 的鉴权 |
| `upstream.codex.disable-codex-cloaking`、`response-steering`、`orphan-delegation-compatibility`、`upstream-request-compression` | 都是 `false` | Codex 请求的伪装、WebSocket steering、孤立委派输出的兼容、发往 ChatGPT Codex 后端的请求体压缩 |
| `plugins.enabled` | `false` | 动态库插件 |

文档与源码不一致的三处是 `request-retry`（3 对 0）、`max-retry-interval`（30 对 0）、`antigravity-credits`（true 对 false）。源码读法是启动时的校验函数没有给这三个字段设初值，全仓里对它们的赋值只出现在管理接口的写入处理里，所以省略时的实际值是 0、0、false；这是读源码的结论，没有经过实测（源码，2026-12-03，v8.1.8；来源 15）。取值有后果时应当在配置里显式写出，结果就不取决于哪一方对。

凭据级的错误规则 `request-scoped-errors` 写在各来源条目的内部，一条规则有 `status`、`match`、`match-regexr`、`action` 四个字段，动作取 stop、stop-and-cooldown、continue、continue-and-cooldown 之一；顶层的 `oauth-request-scoped-errors` 只作用于 OAuth 与文件型凭据，凭据元数据里的同名规则优先级最高；没有隐藏的缺省规则（源码，v7.2.159，读取日期未留存，早于 2026-09-24；来源 13）。未核实（按 7.3.20 读）；v8.1.8 的 v0 管理接口仍有 `oauth-request-scoped-errors` 的读写路由（源码，2026-12-07，v8.1.8；来源 16）。

`quota-exceeded.switch-project` 与 `switch-preview-model` 在 v8 没有对应的新键：示例配置写“Compatibility-only quota switches have no new v8 counterpart. They remain readable/editable in legacy files … but are omitted from the active v8 template”（官方文档，2026-12-03，v8.1.8；来源 15）。v7.2.139 的源码里没有在运行时读取这两个键的代码（源码，v7.2.139，读取日期未留存，早于 2026-09-24；来源 13）。

### 10.2 出站的代理

模型请求取代理的次序是：请求级的覆盖，凭据的 `proxy_url`（API key 来源取 key 或来源组上的 `proxy-url`，OAuth 凭据取凭据文件里的 `proxy_url`），全局 `requests.proxy-url`，上下文里的 RoundTripper，最后是不设代理的 transport，后者“keeps the inherited environment-proxy behavior”；`direct` 与 `none` 同时绕过全局代理与环境代理（源码，2026-12-03，v8.1.8 `internal/runtime/executor/helps/proxy_helpers.go`、`sdk/proxyutil/proxy.go`；来源 15）。`-login-proxy` 在登录时将代理存进新凭据的 `proxy_url`（官方文档，`-h` 的说明，2026-12-03；来源 15）。uTLS 的两条传输（Claude 与 Chrome ChatGPT/Codex）各自怎样取代理，未核实。管理接口代发的请求不看环境里的代理（§7.4“`requests/api-call`”）；后台的目录刷新只看环境里的代理（§3.5“启动之后的对外连接”）。

### 10.3 旧名与新名

与旧布局有关的映射（源码，2026-12-03，v8.1.8 `internal/config/config_v8.go` 的迁移表；来源 15）：`host`、`port` → `server.*`；`auth-dir` → `oauth.auth-dir`；`api-keys`（字符串列表）→ `access.api-keys`；`remote-management` → `management`；`proxy-url`、`passthrough-headers`、`payload` → `requests.*`；`request-retry`、`max-retry-interval` → `routing.retry.*`；`transient-error-cooldown-seconds` → `routing.cooldown.*`；`force-model-prefix` → `routing.force-model-prefix`；`tls`、`discovery`、`trusted-proxies`、`kv-store` → `server.*`；`debug`、`logging-to-file`、`logs-max-total-size-mb`、`error-logs-max-files`、`request-log` → `observability.logs.*`；`usage-statistics-enabled` → `observability.usage.*`；`pprof` → `observability.pprof`；`antigravity` → `oauth.providers.antigravity`；`ws-auth` → `oauth.providers.aistudio.ws-auth`；`disable-image-generation` → `multimedia.*`；`claude-api-key` → `api-keys.claude`；`openai-compatibility` → `api-keys.openai-compatibility`。`routing.strategy` 新旧同名。

## 11. 请求与响应的转换

核对：2026-09-24

### 11.1 Claude 到 Codex 的结构转换

Claude 格式到 Codex Responses 的转换在 `internal/translator/codex/claude/codex_claude_request.go`（源码，2026-09-24 至 2026-11-08，v7.3.2 至 v7.3.20 逐字相同；来源 13）。v8.1.8 上重读了其中几处：system 映射为 `developer` 消息，Claude 的 web search 工具（`web_search_20250305`、`web_search_20260209`）转成 Responses 的 `web_search`，thinking 块的签名写进 reasoning item 的 `encrypted_content`，顶层写入 `store: false` 与 `include: ["reasoning.encrypted_content"]`，`parallel_tool_calls` 取 `tool_choice.disable_parallel_tool_use` 的反值（源码，2026-12-07，v8.1.8；来源 16）。其余各点按 v7 读出，未核实（按 7.3.20 读）：

- 内容的转换：文本；图像转为 `input_image`；PDF 文档转为 `input_file`，只接收 `application/pdf`；`tool_use` 转为 `function_call`；`tool_result` 转为 `function_call_output`，其中的图片转为 `input_image`；`tool_choice` 原样转换。
- 工具声明的 `input_schema` 规范化为 `parameters`，并在声明路径上删去 `input_schema`、`parameters.$schema`、`cache_control` 与 `defer_loading`，`strict` 置为 false；这只作用于工具的声明。非 function 的工具被改成 function。v8.1.8 另有将带 `defer_loading` 的工具收进一个 `additional_tools` 的 developer 项的处理（源码，2026-12-07，v8.1.8 第 97、218、1005 至 1023 行；来源 16），这部分没有逐行读。
- Codex 与 OpenAI 两条转换链递归删去含 `\p{…}` 或 `\P{…}` 的 schema `pattern`，包括 JSON 的 Unicode 转义旁路与 `patternProperties` 的键；Claude 一组的直通链路不做 schema 的清洗。
- 工具名与 call id 超长时按稳定的规则缩短（v8.1.8 的 call id 上限是 64）。
- `reasoning.summary` 只按源请求的 `thinking.display` 决定是否请求；不带这个字段的客户端拿不到 Codex 的思考文本，只有加密的内容回填进签名。
- responses-lite 的原生保真只在客户端方言是 codex 或 openai-responses、并且带 `X-OpenAI-Internal-Codex-Responses-Lite` 头时生效，Claude 格式的请求恒不命中（源码，2026-09-24，v7.3.16；来源 13）。

结构转换不等于两家 API 语义等价。网关另向发往 Codex 的聊天请求注入托管的生图工具，`multimedia.disable-image-generation` 取 `"chat"` 时不注入，并从载荷里剥掉这个工具与对应的 `tool_choice`，`/v1/images/*` 照常工作（源码，2026-11-28，v7.3.20 与 v8.1.8；来源 14）。

v7.3.17 起，发往 ChatGPT 后端的 Codex 请求带 `X-Codex-Routing-Hint` 头，源码注释的原文是“applyCodexRoutingHint sends the routing hint native Codex attaches to every ChatGPT-backend Responses request: "model=<slug>" plus ";tier=<service_tier>" when the body requests a tier”；API key 型的 Codex 凭据不带这个头（源码，2026-11-08，v7.3.20 `codex_executor_request.go`；来源 13）。<!-- punct-ok: 源码注释的逐字原文 -->

### 11.2 Codex 路径的 session 身份

请求带有可解析的 Claude Code session（`X-Claude-Code-Session-Id` 头，或者请求体元数据里的 session id）、并且模型名非空时，网关按“模型名、根 session、agent scope（`X-Claude-Code-Agent-Id`，主 session 记为 `main`）”派生确定性的 UUIDv5，写入请求体的 `prompt_cache_key` 与请求头 `Session-Id`；缺少 session 或模型名时退回 provider 级的稳定 UUID，仍为空则不写（源码，2026-09-24，v7.3.2 与 v7.3.15；来源 13）。v8.1.8 的 `helps/claude_code_session.go` 仍以这两个请求头取 session，并以 `uuid.NewSHA1` 派生 `prompt_cache_key`（源码，2026-12-07，v8.1.8；来源 16）。

`codex.identity-confuse` 打开、并且路由为 fill-first（或者打开了 session 亲和）时，这些值再按凭据重映射（源码，2026-09-24，v7.3.15；来源 13）。Claude Code 每个请求都带 session 头，所以经 Claude Code 的请求进入按 session 派生的分支。

这是 session 身份，不是缓存命中或容量的保证，命中仍取决于服务端与请求的前缀。上游请求体里的 `prompt_cache_key` 与 `Session-Id` 本身是否稳定、主 session 与 subagent 是否分开，未核实：缺少上游请求体的直接观测，打开网关的调试日志可以读到。

### 11.3 usage 回传

客户端收到的 Anthropic `usage` 块按路径不同（源码与实测，2026-09-24，v7.3.16；来源 13、19）：

- Codex 路径：按上游的 `cache_write_tokens` 写出 `cache_creation_input_tokens`；将推理的 token 写成 `usage.output_tokens_details.thinking_tokens`，2026-09-24 经网关的真实请求的响应都带有这个字段（实测，2026-09-24，7.3.16；来源 19）；`input_tokens` 是扣除缓存命中之后的净值，v7.3.9 起还同时扣除 cache write。#5956 指出，旧版将 cache write 同时计入 `input_tokens` 与 `cache_creation_input_tokens`，按含缓存写入的单价计费时，花费与上下文的读数因此偏高。v8.1.8 的 `codex_claude_response.go` 仍写这两个字段（源码，2026-12-07，v8.1.8 第 213、478、916、962 行；来源 16）。
- `cache_read_input_tokens` 在 Codex、OpenAI 兼容、Antigravity 三条路径上大于 0 时才写出，为 0 时字段缺席；网关将 OpenRouter 回传的缓存计数放入 Anthropic 形态的 usage。
- Gemini 与 Antigravity 路径将思考 token 并入 `output_tokens`，回答一个“OK”可以记为 64 到 75 个输出 token，超过请求的 `max_tokens`（实测，2026-09-24，7.3.16；来源 19）。
- DeepSeek 直通的 usage 含有缓存的两个字段与 `service_tier`。
- OpenRouter 响应里的 `usage.cost` 不被采集、不透传；流式路径上，上游 `message_start` 的 `input_tokens` 为 0 时，网关以本地 tokenizer 估算一个值并填入。
- 内容块的顺序与形态随来源不同：有的 OpenAI 兼容上游将 thinking 块排在 text 之后，有的将推理内容作为 text 返回（实测，2026-09-24，7.3.16；来源 19）。

上面没有注明 v8.1.8 的读数只代表对应的旧版。另以模拟上游核对了以下路径（实测，2026-12-19；来源 34、35）：

- 8.1.8 和 8.1.31 的模拟 Codex 流式响应中，上游给出总输入 1000、其中缓存命中 900、输出 20。下游 `message_start` 报告输入 1057、输出 0，`message_delta` 才报告普通输入 100、缓存读 900、输出 20。非流式应答只有最终读数。开头的输入估计不能另算一次。
- 8.1.31 的 OpenAI 兼容与模拟 OpenRouter 两条路径，最终普通输入、缓存读、输出分别为 20、80、20。Anthropic 兼容路径的开头报告输入 30，末尾增量只补充输出 20。只取最后一个增量会在这条路径上丢失输入。

客户端转录里如何识别重复的内容块与未完成的响应，见调研档案“Claude Code 在专用启动设置与视图目录下的行为”§10.4“主对话的响应与用量”。

### 11.4 Codex 的公开说明与历史回放

Codex 的 `phase: commentary` 是公开消息，不是推理摘要。默认转换时，网关将公开说明放入带专用签名标记的 `thinking` 块，Claude Code 的普通视图不显示这段正文。开启 `client.claude.show-codex-commentary` 之后，网关还会输出一个 `text` 副本，普通视图能在工具调用之前显示这段说明。带标记的内容仍参与历史回放。模拟推理摘要没有出现在普通正文中（实测，2026-12-19，Claude Code 2.1.353，CLIProxyAPI 8.1.8、8.1.31；来源 29）。

网关进程的 `CPA_VISIBLE_CODEX_COMMENTARY=1` 也会开启显示，配置中的 `false` 不能抵消这个环境开关。网关为每次请求固定显示策略，热加载不改变已经开始的响应流（源码，2026-12-19，v8.1.31；来源 30）。

在流式与非流式的模拟历史中，两段公开说明和最终回答在两个版本上都各回放一次。8.1.8 回放末条回答时没有阶段值，8.1.31 保留 `final_answer`。交互验收中，在提问框等待作答时，普通视图已经依次显示读取文件前的说明、读取记录和提问前的说明；作答后两段说明仍可见。这一交互读数只覆盖 8.1.31 与模拟 Codex 上游（实测，2026-12-19，Claude Code 2.1.353；来源 29）。

## 12. tool_result 里的图片

核对：2026-09-24

OpenAI 的 tool 消息不能携带图片，所以转换器（`internal/translator/openai/claude/openai_claude_request.go`）将 tool_result 里的文本留在 tool 消息里，将图片移到紧随其后的 user 消息，前面加一句 `Images returned by the preceding tool call(s):`；这条 user 消息本身有内容时，图片并入这条消息（源码，2026-09-24，v7.3.16；来源 13）。

纯文本的护栏（`helps/openai_compat_tool_results.go`，#5884 的修复）只在配置里对这个 OpenAI 兼容模型显式声明了 `input-modalities`、并且不含 image 时才触发；触发之后删去图片与那句提示，在 tool 消息的末尾追加 `[image omitted: unsupported by upstream]`，不写日志；`input-modalities` 缺省时护栏不触发（源码，2026-09-24，v7.3.16；来源 13）。v8.1.8 的同名文件仍有这两句文本与按 `InputModalities` 判断的函数（源码，2026-12-07，v8.1.8；来源 16）；不写日志一点没有重读。

不收图的上游会给出看似正常的错误答案，而不报错：一次将图片经网关发往一个 OpenAI 兼容上游的请求返回 200，上游收到了那句提示，却将 `image_url` 序列化成一段 `<image_base64>` 文本，模型随即给出看似正常的错误答案，不报 400；两次请求的 `input_tokens` 只有 1567 与 1585，由此推断上游只放进了 base64 的一段短前缀（实测，2026-09-24，CLIProxyAPI 7.3.16；来源 19）。没有取得不带图的基线，同形态不带图的请求发一条即可查证。所以接入一个 OpenAI 兼容上游之前，要以带图的请求核对它是否真的读图，不能以 200 为准；不读图的模型应当声明不含 image 的 `input-modalities`，使护栏起作用。

## 13. 日志、失败快照与冷却

核对：2026-09-11

### 13.1 日志与失败快照的位置与轮转

网关有三种日志，是三个机制（源码，2026-09-27，v7.3.20；来源 13）：

- 应用日志 `main.log`：由 lumberjack 按单个文件 10 MB 轮转（`MaxSize: 10, MaxBackups: 0, MaxAge: 0, Compress: false`），`logs-max-total-size-mb` 另行控制整个日志目录的总量清理。
- 失败快照：在 `request-log: false` 之下仍然强制写出，文件名是 `error-*.log`，按 `error-logs-max-files` 删去最旧的几件；件数清理本身不设总字节的上限。
- 全量的请求日志：由 `request-log` 控制。

日志目录怎样求得见 §3.4“进程、日志与更新”。总量清理将失败快照一并计入：清理程序每分钟运行一次（启动时先运行一次），遍历日志目录里的常规文件，凡名字以 `.log` 或 `.log.gz` 结尾的都算入总量，总量超过上限时按修改时间从旧到新删去，只跳过当前写入的 `main.log`；失败快照的文件名以 `error-` 开头、以 `.log` 结尾，所以计入总量，也可能被删去（源码，2026-11-08 与 2026-12-07，v7.3.20 与 v8.1.8 `internal/logging/log_dir_cleaner.go`；来源 13、16）。由此推断，单件超过总量上限的失败快照会在写下之后的一分钟之内被删去；件数上限与总量上限同时设定时，起作用的是更紧的一个。这是读源码得出的推论，没有经过实测。

### 13.2 main.log 与失败快照的内容

`main.log` 含访问行、状态码与错误体的摘要，不含 prompt，但它属于半敏感的运行态（源码与实测，2026-09-24；来源 13、19）：

- `util.HideAPIKey` 将长于 8 个字符的 API key 写成“前 4 个字符、`...`、后 4 个字符”，前 4 个字符已含 `sk-` 一类的前缀（源码，2026-12-07，v8.1.8 `internal/util/provider.go` 第 186 至 195 行，v7.3.2 相同；来源 13、16）。API key 型凭据的执行失败行（`upstream execution failed … auth=api_key=<掩码>`）与冷却告警行（`are in cooldown: [api_key=<掩码> …]`）都带这种片段，首尾的片段同样是凭据内容的一部分。
- OAuth 凭据的行带 `auth=` 身份标签，可能带有账户标识；上游的限速错误体可能带有团队或账户的标识串。
- lumberjack 轮转出的备份文件同样带有这些片段。

v7.3.8 起，`main.log` 还记录“upstream served model … for requested model …”告警，按凭据与模型对节流（官方文档，2026-09-24；来源 17）；这条告警在 v7.3.20 源码里的位置没有找到（源码，2026-11-08，不在 `response_model_rewriter.go` 里；来源 13）。对上游以去掉档位后缀的名字应答的模型，这条告警是良性的（§14.2“模型 id 与冷却”）。

失败快照含完整的请求现场，带有 `X-Cpa-Trace-Id`。单件的体量约为请求上下文的两倍，因为快照同时存放客户端的请求体与发往上游的转换副本；一次读数里单件到过 6.8 到 7.4 MB，更早的长会话单件到过 16 MB（实测，2026-09-24，7.3.16；来源 19）。失败快照有两处观测盲区（源码，v7.2.157，2026-09-11；来源 13）：`request-log: false` 时，上游响应的元数据、分块与底层读取错误的采集都提前返回，快照里没有逐事件的时间线与原始的读取错误；错误快照只缓存错误状态之后的响应内容，此前已发给客户端的正常流块不保留。

流内出错时处理函数调用 `c.Status(408)`，只改了包装对象自己的字段，线上已经提交的 HTTP 200 不能重写，所以同一次失败在访问日志里是 200、在快照里是 408，两者不矛盾；访问日志的 200 只证明 SSE 已经建立并提交了响应头，不等于推理完成（源码，v7.2.157，2026-09-11；来源 13）。

除注明 v8.1.8 的两处之外，本小节未核实（按 7.3.20 读）。

### 13.3 冷却

冷却由下面几组键控制，各键的 v8 路径与缺省见 §10.1“缺省值”（源码，v7.2.159，读取日期未留存，早于 2026-09-24，后续版本按发布说明采信；来源 13、17）：

- `transient-error-cooldown-seconds` 是全局、进程级的键：0 沿用内建的 60 秒，正数改为这个秒数，负数彻底关闭；作用面是 408、500、502、503、504、520 到 526 与缺省分支，不含 429，没有 provider 或凭据级的覆盖。
- 网关将 Cloudflare 的 5xx 错误页稳定地归入 1 分钟的瞬时档，并按上游的 `Retry-After` 冷却，不再误判为挑战页、按配额的退避阶梯冷却；OpenRouter 与并行智算云在 Cloudflare 后面。
- `request-scoped-errors` 见 §10.1“缺省值”末尾。
- `disable-cooling` 在全局、provider、凭据三层都可以覆盖，越靠内的一层越优先。
- `model-level-cooling`（上游缺省 false）只改变一种错误的作用域：Codex 返回 `usage_limit_reached` 时缺省冷却整份凭据，打开之后只冷却被请求的模型。

v7.3.16 将凭据级的配额冷却与模型级的冷却状态隔离开（官方文档，2026-09-24；来源 17）；v7.3.18 起，两处 404 与不支持模型的冷却在 `RetryAfter` 为正数时使用这个值，否则冷却 12 小时（源码，2026-11-08，v7.3.20；来源 13）。冷却在管理接口上的投影见 §7.3“凭据清单与额度信号”，冷却造成的故障簇见 §15.2“冷却故障簇”。本小节在 v8.1.8 上没有重读，未核实（按 7.3.20 读）。

## 14. Antigravity 通道

核对：2026-09-05

### 14.1 拒绝的形态

Antigravity 通道的上游有内容识别：额度充足时，含某些系统提示的请求也会被以 429 `RESOURCE_EXHAUSTED`“Resource has been exhausted (e.g. check quota).”拒绝，这种拒绝不是额度用尽（实测，2026-09-05 与 2026-12-05，CLIProxyAPI 7.2.147 与 8.1.8；来源 19、20）。所以额度充足时出现的 429 不能按额度用尽处理。被拒的内容随上游的规则而变，不是固定的清单。上游 #5037 报告了同一现象，以 not planned 关闭（官方文档，2026-09-24；来源 18）。

上游以违反服务条款为由拒绝时返回 403 `PERMISSION_DENIED`，错误里带 `TOS_VIOLATION` 与申诉的入口；网关随即停用这份凭据（源码，tag `v8.1.8`，2026-12-06；来源 12）；停用的凭据不再参与选取，所以这个通道的请求此后不再发往上游（推断，依据是停用的含义），本地返回的报错形态没有在源码里逐行核对。凭据清单里怎样读出这种停用，见 §7.3“凭据清单与额度信号”。网关的示例配置另写有“protective pause after the first 403 TOS_VIOLATION”（官方文档，2026-12-05，v8.1.8；来源 2）。经网关使用这个订阅是否符合服务条款，网关不作任何保证。

### 14.2 模型 id 与冷却

Antigravity 的模型 id 是固定的清单，id 里的 `-high` 与 `-low` 是上游分配的真实模型名，并不表示推理档位（源码与实测，2026-09-24，7.3.16；来源 13、19）。上游对带 `-high` 的 id 可能以去掉后缀的名字应答，网关记录一条“upstream served model”告警，这条告警是良性的（§13.2“main.log 与失败快照的内容”）。一次报错里网关写出的模型名是 `-high` 结尾的 id，而请求的 id 以 `-xhigh` 结尾，即网关可能按档位改写了 id；这对额度分组、显示与计价有什么影响，未核实，缺少一次以调试日志读出改写规则的读数（实测，2026-12-05，8.1.8；来源 20）。

一次 429 使凭据对这个模型进入本地冷却，首次约两分钟，按次数递增；冷却的 `reason` 是 `quota`（实测，2026-09-24，7.3.16；来源 19）。冷却可以从凭据清单的 `cooldowns` 只读查看，也可以经 §7.6“其余端点与带凭据的字段”的冷却重置端点清掉，body 为 `auth_index`。

v7.3.19 起，对 Claude 型号的请求，网关调用 `SplitGeminiFunctionResponseTurns` 与 `MergeAdjacentGeminiUserContents`，使工具结果与相邻的消息保持衔接（源码，2026-11-08，v7.3.20 `internal/translator/antigravity/claude/antigravity_claude_request.go`；来源 13）。v8.0.29 起，Claude 型号请求的多分支工具联合类型改为展平；v8.0.13 将退役的 Claude 4.6 换成 5.5，v8.0.14 又恢复 4.6 的定义（官方文档，2026-11-08；来源 17）。

### 14.3 工具 schema 的白名单

Google 对工具 schema 按严格的白名单校验。网关的 Gemini 清洗器（`internal/util/gemini_schema.go`）删去 `$schema`、`$defs`、`const`、`$ref`、`additionalProperties`、`propertyNames`、`patternProperties`、`if`、`then`、`else`、`minLength`、`maxLength`、`pattern`、`format`、`default`、`examples` 等关键字（源码，2026-09-24 与 2026-11-08，v7.2.159 至 v7.3.20；来源 13）。v7.2.159 至 v7.3.20 上检索 `writeOnly` 都是零命中，所以那几版里任何 schema 带上 `writeOnly`（例如工具签名里出现 Pydantic 的 `SecretStr`）时，Antigravity 上会返回 400（源码，2026-09-24 与 2026-11-08；来源 13）。v8.1.8 的清洗器将 `readOnly`、`writeOnly`、`discriminator` 等列为“Schema metadata fields unsupported by Gemini”并删去（源码，2026-12-07，v8.1.8 第 1337、2587 行；来源 16），`discriminator` 的删去始于 v8.0.30（官方文档，2026-11-08；来源 17）。所以在 v8.1.8 上，`writeOnly` 不再是 400 的原因；这是源码读法，没有在上游实测。

`#3551`（true 布尔 schema）在 v7.3.8 修复；`#3662`（Antigravity 的工具 schema）在 2026-10-14 有一次回归报告，维护者写“This regression has been fixed in 5efe97582c054c4a779d199fc6e22c6d02679740, currently on `dev`”，根因是“The schema cleaner had no awareness of the target model.”，回归出自 `a0fd8448`，出现在 v8.0.26 到 v8.0.28 之间的构建里（转述）；这次修复与 v8.0.29 的“flatten multi-branch tool unions for Claude model requests”是否同一提交，未核实（官方文档，2026-11-08；来源 18）。

## 15. 故障的判读

核对：2026-09-01

### 15.1 上游握手失败

症状：`/v1/messages` 返回 500，错误体是 `Post "https://chatgpt.com/backend-api/codex/responses": utls: TLS handshake: EOF`，失败快照按每次失败一件的节奏堆积（实测，2026-09-11，网关版本未记下；来源 19）。

同一句错误对应两类成因：出站代理或网络在握手阶段断开；网关的 uTLS 握手实现在某条代理路径上有问题。区分的办法是对照出站代理在同一秒有没有对这个域名的拨号告警；网关进程持有代理变量、与代理之间有活跃的连接，这两项只证明代理路径在用，不证明握手的实现正确（实测，2026-09-01 至 2026-09-11；来源 19）。握手实现有没有问题，依据的是网关版本里相关的修复与升级之后的日志；升级本身不说明问题已经解决。

v7.3.3 起，握手之前的传输失败（拨号、TLS、DNS、reset、EOF）归为 `transient_transport`，不再冷却凭据，可以进入 request-retry 的一轮重试（官方文档，2026-09-24；来源 17）。v8.0.29 为静默的 TLS 握手加上了超时与重试（官方文档，2026-11-08；来源 17）；v8.1.8 另有 `requests.tls-handshake-timeout-seconds`（§10.1“缺省值”）。

### 15.2 冷却故障簇

一次上游的协议错误或额度耗尽将同一份凭据对这个模型打入冷却，随后同一模型的请求在几十毫秒之内返回 503 `auth_unavailable: no auth available (providers=codex, model=…)`。这是网关自己的凭据选择层的拒绝，没有发出上游请求；换一个模型即恢复（实测，日期与网关版本未留存；来源 19）。模型的冷却不等于凭据被停用。只有一份凭据时，冷却只会将一次上游错误变成之后一段时间里的本地 503；瞬时错误的冷却可以经 `transient-error-cooldown-seconds` 关闭，额度耗尽的 429 不受这个键影响（§13.3“冷却”）。

### 15.3 流内断流

流内断流的症状是 HTTP 200 之后缺少终态，客户端看到的 `stream error: stream disconnected before completion: stream closed before response.completed` 是网关的归一化错误。Codex 的流式执行器在没有见到 `response.completed`、`response.incomplete` 或 `response.done` 就遇到 EOF 或读取错误时，统一生成 408、请求范围的 incomplete-stream 错误，不冷却凭据，在 `/v1/messages` 上以 SSE `error` 事件下发，线上的事件类型是 `invalid_request_error`（源码，v7.2.157 与 v7.3.15；来源 13）。非流式路径只认 `response.completed` 与 `response.incomplete` 两种终态。这条错误信息不区分上游正常结束连接时的 EOF、HTTP/2 流错误、代理中断与终态在转换中丢失。

v7.3.17 至 v7.3.20 对 Codex 流式执行器的改动只有 routing hint 与翻译函数的返回值，没有触及缺终态的分支（源码，2026-11-08，按补丁推断；来源 13）；v7.3.3 到 v7.3.16 的流相关条目同样都不改变缺终态被归一化为显式错误事件的行为（源码与官方文档，2026-09-24；来源 13、17）。v8.1.8 的执行器仍认这三种终态，并将“第一个载荷之前上游就关闭”的情形报成 502“upstream stream closed before first payload”（源码，2026-12-07，v8.1.8 `codex_executor_stream.go` 第 343、423、580 行；来源 16），与 v8.0.7 的发布说明一致；已交付载荷之后缺终态的分支在 v8.1.8 上是否仍归一化为 408 的错误事件，未核实（按 7.3.20 读）。v8.0.33 的发布说明写各执行器检测上游流的截断（官方文档，2026-11-08；来源 17）。

与这一症状并列的还有两种错误：上游给出终态而没有任何输出项时，是 502 的 empty-incomplete 错误；打开 `stream-bootstrap-buffering` 之后，首个可交付块之前的读取错误按原始错误返回（源码，v7.3.15；来源 13）。另有两类独立的故障都返回 500，都不是这一症状：TLS 握手阶段的 EOF（§15.1“上游握手失败”）；对端发来的 HTTP/2 RST_STREAM（`stream ID 1; PROTOCOL_ERROR; received from peer`），按 x/net v0.57.0 的源码，这是收到对端 RST_STREAM 的标记（源码，x/net v0.57.0；来源 21）。

传输层有三个事实（源码，v7.2.157；来源 13）：内建的 ChatGPT transport 每次 RoundTrip 新建 uTLS HTTP/2 连接，响应体关闭时关闭，没有跨请求的连接池；`GODEBUG=http2client=0` 只作用于 `net/http` 内部的 h2 bundle，不控制显式的 `x/net/http2.NewClientConn`；凭据的 `websockets: true` 要下游也是 WebSocket 才走 WS 执行器，普通的 Messages 请求不会因此切换。“没有连接池”的结论以 v7.2.157 的源码为依据；上游 #5261（复用 uTLS HTTP/2 连接）合并、或者 v8.0.50 的按 key 连接池启用之后，这个结论没有源码依据，需要重读源码核对。网关流式路径的客户端超时为 0，uTLS 传输没有读空闲的探活。

上游 #5545 的报告者在深推理模型上读到流在流动中随机中断，样本中断率 15% 到 20%（转述；来源 18）；这个 issue 的关闭评论写明“the ~30s silent-phase stream cutoff on deep-reasoning models (`gpt-5.6-terra`, `gpt-6-astra`) when no intermediate reasoning events are emitted is upstream `chatgpt.com` server-side behavior rather than a `CLIProxyAPI` transport bug.”，并引用了 `openai/codex` 的 #18960、#20739、#24533（官方文档，2026-11-08；来源 18）。上游 #4527、#4760 以 not_planned 关闭，维护者的立场是不向客户端暴露底层的原因、要 request log 才能归因（官方文档，2026-09-24；来源 18）。

网关一侧有几种修复办法不成立：提高超时（失败早于声明的期限，网关本地没有会中途放弃的计时器）；网关内重试（已经提交的流不能透明地重放，bootstrap 重试只在首个可交付块之前）；SSE keepalive（只向下游写入，不能维持上游连接的活动）；伪造终态。另一种思路是在客户端与网关之间加一层，将错误事件换成断开下游连接，使客户端按断连的规则重发；这一思路是否有用，取决于客户端对显式的错误事件与断开连接怎样分别处理，这一处理随客户端的版本而变，不在本档案里。

归因所需的最小观测，是同一个 request ID 上“上游最后的事件、底层的读取错误、下游最后的事件”三段互相对照，快照与主日志都没有这些字段；v7.3.16 起的 request ID 与 trace ID 只进入用量记录。`internal/logging/diagnostic.go` 的 `SafeErrorDiagnostic` 只提取封闭的错误信号，是现成的脱敏代码（源码，v7.3.15；来源 13）。PR #5989（给 incomplete 错误附上最后的事件与静默的时长）合并之后，错误本身就会带上这两项。官方 Codex 客户端以整轮重连掩盖流的中断：`codex-rs/model-provider-info/src/lib.rs` 里 `DEFAULT_STREAM_MAX_RETRIES` 为 5、`DEFAULT_STREAM_IDLE_TIMEOUT_MS` 为 300000，两个常量都以 `unwrap_or` 取用（源码，2026-11-08，rust-v0.166.0 与 rust-v0.167.0；来源 22）。

取证方法上有两个事实（实测，2026-09-11 至 2026-09-15；来源 19）：按失败快照对齐得出的簇形态，会被快照的件数上限截断；以 `--limit-rate` 限速下载测试代理链路时，curl 配 HTTP/2 测到的是每条 h2 流 10 MiB 接收窗口收满之后的空等，约 505 到 525 秒以 `PROTOCOL_ERROR` 终止，改用 HTTP/1.1，限速才靠 TCP 反压成立。

## 16. 上游的版本与变化

核对：2026-11-08

v7.3.20 发布于 2026-09-27T06:11:34Z，同一天约四小时之后发布了 v8.0.0，v7 此后没有新版本（官方文档，2026-11-08；来源 17）。v8.0.0 的发布说明只有四条，主体是配置层的迁移：`feat(config): add v8 configuration API`、`feat(api): use query params for v8 oauth routes`、合并 v8 分支的一条与 `feat: migrate CLIProxyAPI to version 8`（官方文档，2026-11-08；来源 17）。

v7.3.20 与 v8.1.8 的对照阅读里，与 claudex 有关的差别（源码，2026-11-28；来源 14）：

- 配置文件的监视改为同时监视目录并在改名替换之后重挂（§3.3“热加载”）。
- 启动与每次重新加载的写回多了 `server-id` 与删去冲突的旧路径，写法改为加锁的就地覆写（§3.2“写回”）。
- 新增缓存库 `kv.db`（§3.4“进程、日志与更新”）；凭据文件改为临时文件加改名写入（§3.4“进程、日志与更新”）；启动之后多一处 xAI 版本的查询（§3.5“启动之后的对外连接”）。
- 管理接口多了 v8 一组路由，认证结果缓存一小时；冷却的 `reason` 多了 `payment_required` 与 `transient_rate_limit`；模型定义多了 `disable_type`（§7“管理接口与 `/v1/models` 的应答形状”）。
- 请求日志中间件对请求体解压设了上限：取 `max-request-body-bytes` 与 32 MiB 中较小者，支持 zstd 与 gzip，zstd 另限窗口 8 MiB；v7.3.20 的内联路径没有上限。
- 旧布局的键、`/v1/models`、`model-definitions`、`auth-files`、`api-call` 的路由与 claudex 读取的字段两版相同。

v8.0.0 至 v8.0.60 的发布说明按关键词筛选（config、migrat、thinking、log、codex、antigravity、image、retry、stream），与本档案有关的条目如下（官方文档，2026-11-08，v8.0.0 至 v8.0.60；来源 17）。这些条目只阅读了发布说明，除注明的之外没有核对源码：

- 配置与热加载：修正配置的并发访问与重载时的数据竞争（8.0.28）；管理接口保存时防止过期的重载，并串行化文件更新（8.0.30）；凭据文件写到一半时不被当作删除（8.0.34）；按 API key 的连接池设置与上游 transport 池（8.0.50）；`discovery` 的 `advertise-management` 弃用（8.0.44）；从 v8 的接口里删去已弃用的凭据配额端点（8.0.5，§7.6“其余端点与带凭据的字段”）。
- thinking：开启 thinking 的 Claude 请求支持 `output_config.effort`（8.0.5）；Codex 请求保留单独的 Claude effort（8.0.38）；OpenAI 请求保留单独的 `output_config.effort`（8.0.60）。
- 流与断流：Codex 在第一个载荷之前的上游断流按 bad gateway 处理（8.0.7，§15.3“流内断流”）；HTTP/2 连接关闭的错误按瞬时的生命周期断开处理（8.0.28）；各执行器检测上游流的截断（8.0.33）；截断的 Gemini 200 流与没有 `[DONE]` 的 OpenAI 流不进入凭据冷却（8.0.44、8.0.48）；静默的 TLS 握手加上超时与重试（8.0.29）。
- 日志：request ID 改用 UUIDv7（8.0.4）；修正请求日志文件名的路径穿越（8.0.42）；流中途的 cyber 拦截归为 400，并写下错误日志（8.0.56）。
- Fast 与 tier：用量报告带上 payload 规则之后实际出站的 service tier（8.0.39），Claude 的 `usage.speed` 传入响应的 service tier（8.0.40），见 §6“`requests.payload` 的规则”末尾。
- Antigravity：见 §14.2“模型 id 与冷却”。
- 模型与 schema：注册表加入 `claude-haiku-5-5`（8.0.28）；为 Gemini 与 Antigravity 剥掉 schema 里不支持的 `discriminator`（8.0.30）。

v8 的发布说明里没有与 `error-logs-max-files`、`transient-error-cooldown-seconds` 相关的条目（官方文档，2026-11-08；来源 17）。v8.0.18 与 v8.0.47 两个编号取回的发布说明是空的，tag 是否存在未核实，再读取一次 tag 列表即可查证。

v7.3.3 至 v7.3.20 之间与本档案各节有关的改动，已经并入所在的节：传输失败不冷却（v7.3.3，§15.1“上游握手失败”）、`input_tokens` 扣除 cache write（v7.3.9，§11.3“usage 回传”）、上游应答的模型告警（v7.3.8，§13.2“main.log 与失败快照的内容”）、冷却状态的隔离与 12 小时冷却（v7.3.16、v7.3.18，§13.3“冷却”）、`X-Codex-Routing-Hint`（v7.3.17，§11.1“Claude 到 Codex 的结构转换”）、Antigravity 工具结果的衔接（v7.3.19，§14.2“模型 id 与冷却”）。v7.3.19 的 `feat(codex): support service tier in OpenAI request translation` 落在 OpenAI Chat 格式的入站请求上，Claude 格式入站的映射没有改（源码，2026-11-08，v7.3.20；来源 13）。

v7 中期另有一批行为变化，v8 承袭，只读了发布说明，没有在 v8.1.8 上重读（官方文档，2026-09-24 与 2026-10-06；来源 17）：

- v7.3.5：修复 Claude 完成之后客户端断开导致的流失败。
- v7.3.7：凭据清单的分页只在带 `page` 参数时启用；Claude 支持模型级冷却。
- v7.3.9：过期的冷却回写为 active。
- v7.3.12：请求转换的缓存。
- v7.3.13：按凭据关闭 Codex cloaking 的开关（§10.1“缺省值”）。
- v7.3.15：claude CLI 的基线升到 2.1.280，并支持按特性开关启用的 beta。
- v7.3.16：Antigravity 的 Claude 工具 ID 清洗与冲突消解；Gemini 对含 `$ref` 的 function response 字符串化；相邻 text 块合并为一条 assistant 消息。
- v7.3.17：`fix(claude): align 2.1.280 fingerprint and thinking visibility`、`fix(translator): sanitize tool names for Claude and inject fallback schema for parameterless tools`、`fix(api): immediately close connections on stop and guard state access`；对应的补丁没有逐条阅读。

### 16.1 升级时的分来源核对

安装链接指向的版本和正在运行的版本可能不同。`claudex gateway status` 分别报告两者。同步配置也可能触发热加载，因此比较版本时使用独立进程、临时配置和随机回环端口。以下结果来自 CLIProxyAPI 8.1.8 与 8.1.31 的隔离对照，以及 8.1.31 的协议实验，不代表真实账户的服务能力（实测，2026-12-19；来源 27、29、31 至 35）。

| 来源 | 已核实的行为 | 未验证的部分 |
| --- | --- | --- |
| Codex | 两版都支持公开说明开关，8.1.31 的交互视图与历史回放见 §11.4“Codex 的公开说明与历史回放”。模拟 Responses 上游收到的服务档见 §6“`requests.payload` 的规则”。 | 模拟 API key 路径不能证明 OAuth 调度、提速或订阅扣量。 |
| OpenAI 兼容 | 本地 Chat Completions 服务收到原始模型名，分块返回的工具参数能还原，未因专用头增加优先档。 | 具体供应商的工具执行、图像理解和文档解析能力。 |
| OpenRouter | 模拟兼容端点收到保留斜杠和变体后缀的上游模型名。缓存读与普通输入分别回传。 | 实际托管商选择、费率与能力。 |
| Anthropic 兼容 | 模拟 Messages 服务保持正文和工具调用次序，输入与输出可以分别出现在起始事件与末尾增量。 | 真实上游对图片、文件与档位的支持。 |
| Antigravity | 离线夹具覆盖文本与图像模型筛选、登录状态、同名冲突与探测拒绝（来源 36）。 | 未在该版本上用真实 OAuth 或模拟其他来源替代该通道的协议验收。 |

复核入口时，在临时目录中准备独立的配置、数据、状态、缓存、网关版本和链接目录，以及模拟的 Claude 配置目录和 `.claude.json`。为每个来源设置同一个主模型与四个级别，提供合成模型定义或目录，在假网关和假客户端上分别检查启动参数、`models --json`、`doctor --json` 与 `probe`。将唯一登记目标的凭据改为需要登录，再分别增加能提供同一模型和只能提供其他模型的凭据。判据是客户端是否实际启动、目标是否列为可用、诊断是否指出对应位置，以及假网关实际收到的模型请求数。单个目标的探测失败会记在结果里，不能仅凭整条命令的退出码判断是否发送了请求（实测，2026-12-20；来源 36）。

协议核对另用 `-local-model` 启动临时网关，禁用控制面板，用不可达的外部代理隔离网络，只允许回环通信。对相同的模型名分别发送原始 id 和带前缀 id，比较模拟上游实际收到的路径。在带工具声明、图片与文件标记的请求上，让模拟上游拆开发送含中文和非基本多文种平面字符的工具参数，核对下游拼接出的 JSON、正文出现次数以及终止事件。图片和文件标记到达只表示载荷传递成功。流式断开与取消的客户端对照见调研档案“Claude Code 在专用启动设置与视图目录下的行为”§10.4“主对话的响应与用量”。

## 17. 易变的读数

核对：2026-12-01

下面的读数是某一天的计数、时长与状态，口径写在各条里。

| 读数 | 取值 | 日期与版本 |
| --- | --- | --- |
| 网关最新的正式发布 | v8.1.8，2026-11-27 发布 | 2026-11-29（来源 3） |
| Codex 凭据 `quota.signals` 的键数 | 12 | 2026-12-01，8.1.8（来源 6）；2026-11-08，7.3.20 同为 12（来源 7） |
| 改动配置文件到 `/v1/models` 出现新模型的时间 | 约 0.3 秒，改名替换与就地覆写相同 | 2026-12-01，8.1.8（来源 5） |
| OpenRouter 目录的条目数 | 472，其中 `reasoning` 是对象的 353 个、是 `null` 的 119 个 | 2026-12-01（来源 9） |
| OpenRouter 目录里带指数的条目 | 470 个条目里带 `benchmarks` 的 267 个，其中有 `artificial_analysis` 一组的 216 个，`intelligence_index` 有值的 114 个 | 2026-12-05（来源 10） |
| v7 的最后一个版本 | v7.3.20，2026-09-27T06:11:34Z | 2026-11-08（来源 17） |
| v8.0.0 的发布时间 | 2026-09-27T10:22:32Z | 2026-11-08（来源 17） |
| v8.0.60 的发布时间 | 2026-11-07T20:13:52Z，当时的最新版本 | 2026-11-08（来源 17） |

上游 issue 与 PR 在 2026-11-08 的状态如下（官方文档，2026-11-08；来源 18）。表里写“未取得”的几项，内容没有取得，正文也没有读过。

| 编号 | 类别 | 内容 | 状态 |
| --- | --- | --- | --- |
| #5545 | issue | 深推理模型的流在流动中随机中断 | 2026-10-13 关闭，not_planned |
| #5261 | PR | 复用 uTLS HTTP/2 连接 | open，未合并 |
| #5442 | PR | 可选 HTTP/1.1 | open，未合并 |
| #4955 | PR | 按 ALPN 选协议 | open，未合并 |
| #5618 | PR | 安全的逐请求观测接口 | 2026-09-25 关闭，未合并 |
| #4580 | PR | 未取得 | open，未合并 |
| #5667 | PR | 未取得 | open，未合并 |
| #5724 | PR | 首段缓冲，只改 bootstrap buffering、不触及缺终态的分支 | 2026-09-14 合并；合并进 v7.3.3 的说法没有核对 tag |
| #5818 | PR | 未取得 | 2026-09-14 合并 |
| #5820 | PR | 未取得 | 2026-09-20 合并 |
| #5931 | issue | 修复只在 Responses 路径 | 2026-09-18 关闭，completed |
| #5932 | PR | 未取得 | open，未合并 |
| #5956 | issue | `input_tokens` 重复计入 cache write | 2026-09-19 关闭，completed |
| #5989 | PR | 给 incomplete 错误附上最后的事件与静默时长 | open，未合并 |
| #3551 | issue | true 布尔 schema | 2026-09-18 关闭，completed |
| #3662 | issue | Antigravity 的工具 schema | 2026-10-14 关闭，completed |
| #4527 | issue | 维护者答复：不向客户端暴露底层原因，归因要靠 request log | 2026-07-27 关闭，not_planned |
| #4760 | issue | 同 #4527 | 2026-08-14 关闭，not_planned |
| #5037 | issue | Antigravity 按内容拒绝请求 | 2026-08-18 关闭，not_planned |

#5545 里一条 2026-10-11 的评论另提到“streams that never end”的一类故障，根因在 #6534、修复在 #6535，并写明那一处修复不改变约 30 秒静默阶段的中断；#6534 与 #6535 没有查证（转述；来源 18）。#5545 的关闭评论只读取了前 600 个字符。

## 来源

1. 官方文档：仓库 `router-for-me/CLIProxyAPIDocs` 的 `docs/en/` 下 `configuration/options.md`、`configuration/thinking.md`、`configuration/hot-reloading.md`、`management/apiv8.md`、`management/api.md` 的原文，经 `gh api` 的 `repos/router-for-me/CLIProxyAPIDocs/contents/<路径>` 接口取得，2026-11-29；线上的文档站是 `https://help.router-for.me/`。
2. 官方文档：示例配置 `config.example.yaml`，经 `gh api` 的 `repos/router-for-me/CLIProxyAPI/contents/config.example.yaml` 接口取得，默认分支，2026-11-29；tag `v8.1.8` 的同名文件，2026-12-05。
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
13. 源码：CLIProxyAPI v7 各 tag 的逐文件阅读与文件级 diff：v7.2.139（`quota-exceeded` 的运行时读取）、v7.2.146（`internal/thinking/validate.go`）、v7.2.157（Codex 流式执行器、请求日志的采集、内建的 ChatGPT transport）、v7.2.159（冷却的各键、凭据清单的序列化、`gemini_schema.go`），逐项的读取日期未留存，早于 2026-09-24；v7.3.2（`7fa443dc`）、v7.3.15（`673131f5`）、v7.3.16（`c404af96`）三棵源码树与 v7.3.15 到 v7.3.16 的 diff，2026-09-24；v7.3.20（tag 指向 `ef9e71201e0ca72b03a540d9b6e0862f8c053347`）的配置监视、日志目录、无档位模型的 `thinking` 写法、跨通道同名模型与出站 updater，2026-09-27；`gh api repos/router-for-me/CLIProxyAPI/compare/v7.3.16...v7.3.20` 的文件清单与补丁（33 个提交、158 个文件），以及 `gh api 'repos/router-for-me/CLIProxyAPI/contents/<路径>?ref=v7.3.20'` 读取的 `codex_claude_request.go`、`codex_executor_request.go`、`cooldown_view.go`、`gemini_schema.go`、`types.go`、`selector.go`、`service_lifecycle.go`、`auth_files.go`、`log_dir_cleaner.go` 等，2026-11-08。
14. 源码：CLIProxyAPI v7.3.20 与 v8.1.8 两个 tag 的对照阅读：配置的读取与写回（`internal/config/`）、监视与热加载（`internal/watcher/`）、日志目录与 `WRITABLE_PATH`、命令行（`cmd/server/main.go`、`.github/workflows/release.yaml`）、`kv.db`（`internal/kvstore/`、`sdk/cliproxy/kv_store.go`）、凭据文件的写入（`sdk/auth/filestore.go`、`internal/misc/credentials.go`）、启动之后的对外连接、管理接口的路由与认证、凭据清单与模型定义的字段、OpenAI 兼容与 Claude 两组的模型条目与 `internal/thinking/`、请求日志中间件；按 tag 取回源码之后以 `grep -rn` 与 `sed -n` 阅读，2026-11-28。
15. 源码与官方文档：CLIProxyAPI tag `v8.1.8` 的配置缺省值（`internal/config/parse.go`、`config.go`、`config_types.go`）、新旧键名的迁移表（`internal/config/config_v8.go`）、出站代理的次序（`internal/runtime/executor/helps/proxy_helpers.go`、`sdk/proxyutil/proxy.go`）、模型目录的 updater（`internal/registry/catalog_sources.go`、`model_updater.go`）与同 tag 的 `config.example.yaml`，以及 `cli-proxy-api -h` 的说明，2026-12-03。
16. 源码：CLIProxyAPI tag `v8.1.8` 的 `internal/logging/log_dir_cleaner.go`、`internal/util/provider.go`、`internal/util/gemini_schema.go`、`internal/thinking/validate.go`、`internal/translator/codex/claude/codex_claude_request.go`、`codex_claude_response.go`、`internal/runtime/executor/codex_executor_stream.go`、`internal/runtime/executor/helps/claude_code_session.go`、`helps/openai_compat_tool_results.go`、`internal/api/handlers/management/auth_files.go`、`internal/api/server_management.go`、`internal/api/server_management_v8.go`，以 `gh api --method GET 'repos/router-for-me/CLIProxyAPI/contents/<路径>?ref=v8.1.8' -H 'Accept: application/vnd.github.raw'` 取回之后以 `grep -n` 与 `sed -n` 检索，2026-12-07。
17. 官方文档：CLIProxyAPI 的发布说明，v7.3.3 至 v7.3.16（2026-09-24）、v7.3.17 至 v7.3.20（2026-10-06）逐条读取；`gh api 'repos/router-for-me/CLIProxyAPI/releases?per_page=100'` 的发布列表与 `gh api repos/router-for-me/CLIProxyAPI/releases/tags/<tag> --jq .body` 读取的 v8.0.0 至 v8.0.60，按 config、migrat、thinking、log、codex、antigravity、image、retry、stream 取行，2026-11-08。
18. 官方文档与转述：`gh api repos/router-for-me/CLIProxyAPI/issues/<号>` 读取 #5545、#5261、#5442、#4955、#5618、#4580、#5667、#5724、#5818、#5820、#5931、#5932、#5956、#5989、#3551、#3662、#4527、#4760、#5037 的状态，`issues/5545/comments` 与 #3662 的评论，2026-11-08；这些 issue 与 PR 的正文，2026-09-24。
19. 实测：在运行中的网关上取得的读数，CLIProxyAPI 7.2.147 至 7.3.20，2026-08-22 至 2026-11-08：管理接口的只读探针（凭据清单、删除凭据的返回、无鉴权的回调路由），请求级的重放与对照（Antigravity 的拒绝，按请求头匹配的规则），经网关的真实请求（各来源的 usage 与内容块、带图的 tool_result），日志的模式计数与失败快照的白名单解析，握手失败与流内断流的取证；只取计数、键名与白名单字段，不读取凭据与请求正文；原始记录不随仓库保存，读数以本档案为准。
20. 实测：在运行中的网关上取得的读数，CLIProxyAPI 8.1.8，2026-12-05：Antigravity 通道 429 的拒绝形态，报错里的模型 id，额度汇总的组；原始记录不随仓库保存，读数以本档案为准。
21. 源码：golang.org/x/net v0.57.0 的 HTTP/2 客户端（RST_STREAM 的错误标记），读取日期未留存，早于 2026-09-24。
22. 源码：`gh api 'repos/openai/codex/contents/codex-rs/model-provider-info/src/lib.rs?ref=rust-v0.166.0' --jq .content | base64 -d | grep -nP 'DEFAULT_STREAM_MAX_RETRIES|DEFAULT_STREAM_IDLE_TIMEOUT_MS'`，另读 `rust-v0.167.0` 的同一文件，2026-11-08。
23. 官方文档：`https://openrouter.ai/openapi.json` 的 `/key` 与 `/credits` 两个路径（以 `jq` 读取）；`https://openrouter.ai/docs/api-reference/limits.md` 第 207 至 212 行；2026-11-08。2026-12-19 复核 `/credits` 的成功应答结构，以及 `/models` 经 `ModelsListResponse`、`ModelsListResponseData` 与 `Model` 引用的 `PublicPricing`。
24. 官方文档：`https://api-docs.deepseek.com/api/get-user-balance`；2026-11-08。
25. 实测：并行智算云 `GET https://llmapi.paratera.com/v1/models` 与六条 LiteLLM 管理路由、推理请求的响应头 `x-litellm-key-spend`，2026-09-24；`x-ratelimit-*` 响应头，2026-09-01；只取状态码、报错原文与响应头的取值，不读账户的标识；原始记录不随仓库保存。
26. 源码：本仓库 tag `v0.5.1` 的 `src/claudex/quota.py` 第 40 至 45 行（`ANTIGRAVITY_QUOTA_URLS`），2026-12-07。
27. 实测：分别以 `cli-proxy-api -config <临时目录>/gateway.yaml -local-model` 启动 CLIProxyAPI 8.1.8、8.1.31 的临时实例。配置一个带前缀的兼容来源、一条独有别名和一份只供本地登记的虚构 Codex 凭据，另作一组对照，加入一条与订阅模型同名的别名。依次读取 `GET /v1/models`、`GET /v8/management/credentials` 与 `GET /v8/management/credentials/models?name=<编码后的文件名>`。以改名替换方式开启、关闭强制前缀，分别观察带前缀和不带前缀的模型名。未请求模型或验证真实账户，2026-12-19。
28. 源码：`gh api --method GET 'repos/router-for-me/CLIProxyAPI/contents/<路径>?ref=v8.1.31' -H 'Accept: application/vnd.github.raw'`，路径为 `internal/api/server_management_v8.go`、`internal/api/handlers/management/auth_files.go` 的 `GetAuthFileModels` 与同目录 `config_v8.go` 的 `ConfigV8`，2026-12-19。
29. 实测：临时网关与本地模拟 Responses 上游，交替启用和关闭 `client.claude.show-codex-commentary`。按主请求中的工具结果依次返回公开说明、读取工具、第二段说明、提问工具和最终回答，另提供模拟推理摘要。核对 Claude 消息块和下一轮转回的 Responses 历史；Claude Code 以临时配置目录启动，非交互模式读取 `-p --output-format stream-json --verbose` 结果，交互模式由项目负责人在提问框等待作答时核对普通视图。Claude Code 2.1.353，CLIProxyAPI 8.1.8、8.1.31，2026-12-19。
30. 源码：同来源 28 的读取命令，路径为 `internal/runtime/executor/helps/codex_commentary.go`、`internal/translator/common/codex_commentary.go`、`internal/translator/codex/claude/codex_claude_response.go`，2026-12-19。
31. 实测：按来源 27 的隔离方式，每版各启动两个实例。在第二个实例中额外配置一个仅提供同名模型的无前缀兼容来源，启用强制前缀。确认订阅登记之前该模型已单独出现，再等待订阅登记、移除额外来源，间隔约 0.05 秒读取来源 27 的三个端点与 `GET /v1/models/<id>`，2026-12-19。
32. 实测：按来源 27 的隔离方式，将虚构订阅的一个已登记模型经 `oauth.model-alias.codex` 映射为 `oa/model-a`，与前缀为 `oa`、模型别名为 `model-a` 的兼容来源对照。启用强制前缀，仅比较订阅登记前后的聚合清单和逐凭据模型清单，未发出模型请求，2026-12-19。
33. 官方文档与实测：同来源 28 的读取命令，路径为 `config.example.yaml`，核对第 12 至 21 行。临时实例中将 `models.catalog`、`models.codex-catalog`、`models.devin-catalog` 同时写为 `embed` 时遇到目录解析错误，省略这些键并使用 `-local-model` 则成功启动；没有分别测试各键，2026-12-19，8.1.31。
34. 实测：临时 CLIProxyAPI 8.1.31，回环模拟 Chat Completions、Messages 和 Responses 上游。用同一条带工具声明、图片与文件标记的流式请求，对照 OpenAI 兼容、带变体名的模拟 OpenRouter、Anthropic 兼容和模拟 Codex API key 路径。分别记录上游收到的服务档和下游起始与结束事件的用量，2026-12-19。
35. 实测：临时 CLIProxyAPI 8.1.8 与 8.1.31，模拟 Codex 上游提供固定的输入、缓存命中与输出计数，分别对照流式开头、末尾与非流式的用量，2026-12-19。
36. 实测：独立的五来源入口实验复用 `tests/conftest.py` 的临时根、假客户端、假网关和假目录，步骤见 §16.1“升级时的分来源核对”。仓库中的 `uv run --locked python -m pytest tests/test_probe.py tests/test_launch.py tests/test_doctor.py` 可以复核订阅凭据的目标注册与冲突等情形，不能单独复现当日五来源的全部入口实验，2026-12-20。
37. 源码：同来源 28 的读取命令，路径为 `internal/api/handlers/management/auth_files.go`、`sdk/cliproxy/service_models.go` 与 `sdk/cliproxy/auth/credential_renewal.go`，核对 `requires_sign_in`、`next_action` 和凭据停用条件，2026-12-20，8.1.31。
38. 官方文档与源码：同来源 28 的读取命令，路径为 `config.example.yaml`、`internal/config/config_v8.go`、`internal/config/config_types.go`、`internal/config/config_normalization.go`、`internal/modelconfig/exclusion.go` 与 `sdk/cliproxy/service_models.go`，核对文件键的优先次序、`ExpandV8Groups`、`applyExcludedModels` 与别名和前缀的登记，2026-12-20，8.1.31。
39. 实测：2026-12-21，CLIProxyAPI 8.1.31。在同一次对照中，先从 `GET /v8/management/credentials` 读取 `model_quotas` 的窗口时长，再经同一份凭据查询账户窗口（§8.1“Codex 的用量接口”）。`tests/test_quota.py` 的 `test_zero_model_window_does_not_block_weekly_quota` 使用合成数据复核该组合，不依赖真实账户。
