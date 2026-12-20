# 交互兼容性与网关集成：执行计划

- 日期：2026-12-19。
- 目标：使交互式工具调用、模型选择、订阅清单、费用与配置共享符合设计约定。
- 方法概述：先用已有的隔离测试建立可复现的故障条件，再分层修改网关数据读取、会话启动、计量与视图。对上游已经承担的行为只做对照验收，不在本地另设协议转换。
- Spec：`docs/specs/2026-12-19-interaction-design.md`，行为以设计为准。
- 范围外：不改动使用者的真实配置和凭据，不重启生产网关，不改写历史消息，不安装依赖，不自动切换付费来源，不增加新的 Fast 选项或另一套价格表。
- 分支：`fix-gateway-readiness`。
- 批次：6。
- 两栏：计划头部、全局约束、文件结构、批次依赖图以及各任务的改动对象、接口与验证条件是约定；任务内部的函数划分、辅助脚本写法与同批次内的实施顺序可以调整。

## Global Constraints

- 生产行为以设计的“设计边界”为准。先逐文件核对职责、实际调用方、失败路径、输入与文档，再修改。涉及的不变量包括保护主设置、不暴露 key、按输入摘要改写网关配置、推理档位只经 `effort.resolve` 换算。出处：`docs/architecture.md` 的“改动时要守住的约束”。
- 测试只用 `tests/conftest.py` 的隔离根目录和替身。先复现具体失败再修改相应实现，不用实时时间断言；客户端与网关版本核验独立于项目测试，使用临时目录、虚构标识和模拟上游。出处：`AGENTS.md` 的“本项目特有的约定”。
- 既有非冲突模型 ID 保持不变；来源与别名冲突按设计的“模型与来源”处理。生成文档由 `src/claudex/gateway/render.py:sync` 重新生成，不另建迁移入口。启动设置与会话记录保持原有数据结构。
- 费用只计入当前主对话已完成的响应，不按刷新次数计费。旧费用状态不作为初值，按现有转录重建。已独立的登录凭据和运行状态留在原位置，不覆盖、不回填。出处：设计的“Fast 与计价”“配置视图”。
- 每批独立验证与提交。每批在仓库根运行 `uv run --locked python -m pytest -rs`、`ruff check .`、`ruff format --check .`、`basedpyright --pythonpath .venv/bin/python`，预期无失败、无跳过、无诊断。修改前后分别运行 `uv run --locked python -m pytest --collect-only -q`，按用例标识核对每个用例的结果，以及删除或改名的用例由哪些测试取代。出处：`AGENTS.md` 的“怎样运行与验证”。

## 文件结构

下表为预定改动文件的完整清单。其余源码与测试用于审查及核对，不作无关改写。

| 文件 | 动作 | 职责与改法 | 消费者 |
| --- | --- | --- | --- |
| `docs/specs/2026-12-19-interaction-design.md`、`docs/plans/2026-12-19-interaction.md` | 新建 | 行为与实施约定。 | 维护者 |
| `tests/fake_gateway.py`、`tests/conftest.py`、`tests/test_fakes.py` | 修改 | 按请求次序提供局部就绪的响应并核对顺序。 | 启动、诊断、清单与探测测试 |
| `tests/fake_claude.py`、`tests/fake_services.py` | 修改 | 只记录测试需要的环境变量，提供中途断开的 HTTP 应答。 | 启动与网络错误测试 |
| `src/claudex/gateway/install.py`、`tests/test_gateway_install.py` | 修改 | 版本与下载查询对中断的应答报告请求失败。 | 网关命令与安装测试 |
| `src/claudex/gateway/client.py`、`src/claudex/gateway/process.py` | 修改 | 区分尚未监听与服务端错误，计算剩余时间。 | 四个入口 |
| `src/claudex/lineup.py` | 修改 | 实时订阅定义、逐通道缓存、来源冲突与复查。 | 四个入口 |
| `src/claudex/cli.py`、`src/claudex/doctor.py`、`src/claudex/probe.py` | 修改 | 查询、诊断、探测按照实际需要取数，诊断独立凭据。 | 命令行 |
| `src/claudex/launch.py` | 修改 | 正确判定主模型，合并设置，控制 Fast 头，清理可重建费用状态。 | 启动与状态栏 |
| `src/claudex/config.py`、`src/claudex/profiles.py` | 修改 | 别名换算与配置校验、保存项归属。 | 配置、清单与启动 |
| `src/claudex/templates/claudex.toml`、`examples/claudex.toml` | 修改 | 在通用来源注释中说明 ID 冲突，两份逐字一致。 | 初始化与模板测试 |
| `examples/gateway.extra.yaml`、`examples/claude.extra.json` | 核对与修改 | YAML 注释说明前缀隔离与正文开关，不重复设置默认值；JSON 用虚构模型示范保留同一条目内的档位和压缩窗口，不写保留头。 | 使用者与示例测试 |
| `tests/test_templates.py` | 核对 | 核对模板与示例的解析及一致性；现有断言不足时补充。 | pytest |
| `src/claudex/gateway/render.py` | 修改 | 来源前缀隔离、默认显示公开消息、统一网关 ID 换算。 | 配置生成与诊断 |
| `src/claudex/statusline.py`、`src/claudex/quota.py` | 修改 | 按完成响应结算，不将过期额度当作新数据。 | 状态栏与额度命令 |
| `src/claudex/view.py` | 修改 | 区分共享链接、独立登录凭据和独立运行状态。 | 启动、视图修复、诊断 |
| `tests/test_gateway_client.py`、`tests/test_gateway_process.py`、`tests/test_lineup.py` | 修改 | 网络错误分类、时间边界、缓存与冲突。 | pytest |
| `tests/test_cli.py`、`tests/test_doctor.py`、`tests/test_probe.py`、`tests/test_launch.py` | 修改 | 各入口的实际结果。 | pytest |
| `tests/test_config.py`、`tests/test_profiles.py`、`tests/test_gateway_render.py` | 修改 | 唯一性、覆盖优先级和生成内容。 | pytest |
| `tests/test_statusline.py`、`tests/test_quota.py`、`tests/test_view.py` | 修改 | 结算、额度失败与配置分离。 | pytest |
| `README.md`、`docs/architecture.md` | 修改 | 面向使用者与维护者说明行为、限制和升级影响。 | 使用者与维护者 |
| `docs/surveys/cliproxyapi.md`、`docs/surveys/claude-code-launch-settings.md`、`docs/surveys/model-sources.md` | 修改 | 记录版本核对的读数、来源与可重复的隔离验收。 | 维护者 |
| `docs/decisions.md`、`docs/iteration.md` | 修改 | 记录决定、设计入口、状态与未覆盖的边界。 | 维护者 |
| `src/claudex/__init__.py` | 修改 | 发布时更新唯一版本定义，同时更新 README 第 3 节。 | 安装与版本查询 |

## 批次依赖图

| 批次 | 内容 | 依赖 | 改动面 | 可并行性 |
| --- | --- | --- | --- | --- |
| 一 | 审查基线与验收夹具 | 无 | 设计与计划、假网关、夹具及其测试 | 先执行 |
| 二 | 入口校验、网关就绪和主模型 | 一 | 假客户端与假服务、直连请求、进程、清单、启动、查询、诊断、探测与测试 | 串行 |
| 三 | 来源隔离、公开正文与工具 | 二 | 配置、清单、归属、渲染、网关进程与各同步入口、测试 | 串行 |
| 四 | 费用、额度与 Fast | 三 | 状态栏、额度、启动及测试 | 串行 |
| 五 | 配置视图与模型设置 | 三、四 | 视图、诊断、启动及测试 | 串行 |
| 六 | 订阅模型凭据核对、版本整合及文档 | 一至五 | 清单与各入口回归、使用说明、架构与调查读数 | 最后执行 |

第一批提供其余批次的确定性输入；第二批建立实时清单，第三批依据同一份清单判断冲突，第四批才可以按正确的模型归属计量。第五批与前两批共用启动入口。最后以统一的行为核对实际实现与文档。各批遇到会误导使用者的对外行为变化时同步修改 `README.md` 与 `docs/architecture.md`，不推迟纠错。设计决定、迭代状态与安装示例按第六批的约定同步。

## 批次一：审查与确定性输入

- [ ] **T1.1 项目审查**：对照 `AGENTS.md`、`docs/architecture.md`、`docs/iteration.md` 与 `docs/decisions.md`，逐一核对 `src/claudex/` 全部受版本控制的模块、模板与 `tests/` 的对应行为，区分正确性、架构、约定一致性和维护成本。加入本设计与计划文件。只修改有证据的行为。
  验证：使用 `git ls-files src/claudex tests` 确定文件集合，核对公共入口引用、已知问题与用例；运行全量测试和静态检查。发现涉及新接口或范围时先单独评估。
- [ ] **T1.2 复现分步就绪**：修改 `tests/fake_gateway.py`、`tests/conftest.py`、`tests/test_fakes.py`。沿用 `FakeGateway.set_data`，按端点请求顺序提供最初几次不完整的成功响应，序列耗尽后采用原数据。只在鉴权完成之后推进序列。时限在进程内控制，子进程核对请求日志。
  Interfaces：`tests/conftest.py:FakeGateway.set_data` 支持 `startup` 映射，键为请求路径，值为依次返回的 JSON 对象列表。`FakeGateway.requests` 返回的日志需区分健康检查与首次数据读取的次序。
  验证：`uv run --locked python -m pytest tests/test_fakes.py`。两次 HTTP 200 分别用于健康检查和不完整清单，第三次恢复；未指定序列时行为不变。

## 批次二：网关就绪和主模型

- [ ] **T2.0 测试隔离与入口校验**：修改 `tests/fake_claude.py`、`tests/test_fakes.py`、`tests/test_launch.py`，只记录启动断言所需环境变量，保留对敏感变量是否清除的检验。修改 `src/claudex/cli.py`、`src/claudex/launch.py`、`src/claudex/doctor.py` 与对应测试，按设计“入口与错误处理”校验参数与客户端。`models` 的两种输出都按指定来源筛选，保留 profile 信息。
  验证：`uv run --locked python -m pytest tests/test_fakes.py tests/test_launch.py tests/test_cli.py tests/test_doctor.py`。断言无关合成环境标记不落盘；无效参数退出码 2，未操作进程、发出请求或写入配置；无效客户端在启动和诊断中均报错，版本查询失败单独报告；混合来源的缺项和 `origins` 不越出筛选范围。
- [ ] **T2.0a 直连 HTTP 请求中断**：修改 `tests/fake_services.py`、`src/claudex/lineup.py`、`src/claudex/quota.py`、`src/claudex/gateway/install.py`、`src/claudex/cli.py` 与对应测试，在原有错误处理处识别应答体中断。
  验证：`uv run --locked python -m pytest tests/test_lineup.py tests/test_quota.py tests/test_gateway_install.py tests/test_cli.py`。假服务声明的长度大于实发长度，检查目录缓存回退、额度旧值、版本与下载错误、直连查询失败，确认不增加重试。

- [ ] **T2.1 启动窗口与取数**：修改 `src/claudex/gateway/client.py`、`src/claudex/gateway/process.py`、`src/claudex/lineup.py` 及三个对应测试文件。用已核对身份与端口的进程读取 Linux `/proc/<pid>/stat` 第 22 字段，以 `SC_CLK_TCK` 和 `CLOCK_BOOTTIME` 推得进程年龄；复用剩余窗口，不能确定时不猜测。沿用 10 秒时限与 0.2 秒间隔，只对连接被拒绝的首次监听等待，不能把鉴权失败当作尚未监听。睡眠结束时再次检查是否到期。
  Interfaces：`src/claudex/gateway/process.py:lineup_deadline(pid: int | None, *, started: bool = False, rewritten: bool = False) -> float | None` 返回单调时钟截止点。`query_status(config: Config) -> tuple[Status, float | None]` 供不启动网关的查询使用。`src/claudex/lineup.py:wait_for_lineup(config: Config, client: GatewayClient | None, *, deadline: float | None, assess: Callable[[Lineup], WaitDecision], refresh: bool = False, readonly: bool = False) -> Lineup` 在每轮调用一次判定，包括首次与末次。`WaitDecision` 含 `pending: bool` 与 `incomplete_channels: frozenset[str]`；`Lineup` 增加带默认值的内部字段 `routable: frozenset[str] | None`、`defined: Mapping[str, frozenset[str]]`，后者只记录成功取得的各通道原始 ID。不输出新 JSON 字段。保留 `build_lineup` 的单次取数用法。
  验证：`uv run --locked python -m pytest tests/test_gateway_client.py tests/test_gateway_process.py tests/test_lineup.py`。覆盖身份、端口、时限、认证失败、配置改写、首轮齐全、就绪变化、定义更新与失败回退，替换旧的有效期内不查询订阅定义的断言。两通道同时成功但一个仍缺所需定义时，仅完整通道更新；空结果、仍有路由的旧定义缺失、冷启动超时与稳定空结果分别检查。首轮即返回也要按通道保护。外部目录不随轮询重复访问。
- [ ] **T2.2 接入四个入口**：修改 `src/claudex/launch.py`、`src/claudex/cli.py`、`src/claudex/doctor.py`、`src/claudex/probe.py` 与对应测试。每轮按当前命令给出缺少目标定义的通道名，不能以有路由为前提。仅等待本次必需模型，输入上限已知不足不等。推迟依赖缓存的已保存候选判定，后备项不能提前阻断有效候选。`models` 按筛选来源和所选 profile 复查；`doctor` 按所有 profile 的必需项和可用凭据对应的路由复查，`--fix` 先完成配置同步再取最终清单。`probe` 等待目标路由，不因输入上限阻止探测，不重试模型请求。
  Interfaces：消费 T2.1 的时间与清单接口。由 `doctor` 的 `assess` 每轮取得一次凭据，在 `_Context` 中将本轮清单与凭据结果配对，区分异常、成功空列表与正常结果，只用最后一轮报告；清单失败时仍独立报告凭据。保留各节的错误归属和输出顺序。
  验证：`uv run --locked python -m pytest tests/test_launch.py tests/test_cli.py tests/test_doctor.py tests/test_probe.py`。覆盖配置未变冷启动、后备缺 key 或输入不足、候选后到、无网关、只读、最后一轮凭据变化、部分模型先到、修复后重读、完成时限。即时与延迟就绪在同一份最终清单下有相同探测请求序列。

## 批次三：来源与公开正文

- [ ] **T3.0 片段与来源校验**：修改 `src/claudex/config.py`、`src/claudex/gateway/render.py` 和对应测试。按设计“入口与错误处理”检查生成内容需要的映射，保留显式关闭选项；来源类型传入列表或表时报告配置错误。`src/claudex/probe.py`、`src/claudex/cli.py` 与对应测试区分工具声明被接受和实际调用成功，订阅空档位不承诺省略字段；第五批在 `src/claudex/launch.py` 与 `tests/test_launch.py` 同步启动提示。
  验证：`uv run --locked python -m pytest tests/test_config.py tests/test_gateway_render.py tests/test_probe.py tests/test_cli.py tests/test_launch.py`。覆盖生成配置父键的空值、标量和合法空映射，检查错误路径与用法；核对订阅和通用来源提示，不额外发送探测请求。

- [ ] **T3.1 模型标识及来源**：修改 `src/claudex/config.py`、`src/claudex/gateway/render.py`、`src/claudex/profiles.py`、`src/claudex/lineup.py`、`src/claudex/launch.py`、`src/claudex/probe.py`、`src/claudex/doctor.py`、`src/claudex/cli.py` 与相应测试。先用同来源 `vendor/model-a` 与 `vendor-model-a` 复现配置冲突，再验证不同来源同名、额外片段与菜单冲突。使用网关原生前缀隔离；显式关闭导致不能保证来源时报告原因，不能悄悄改写使用者的明确选择。未选目标的动态冲突只在诊断中列明。对网关不可观测的注册关系说明证据边界。
  Interfaces：`src/claudex/config.py:gateway_id_for(source: Source, upstream_id: str) -> str` 为唯一 ID 换算入口，更新原 `lineup.gateway_id_for` 的所有引用。生成别名和检查冲突复用同一个换算。另修改 `src/claudex/gateway/client.py`、`tests/test_gateway_client.py` 与 `tests/fake_gateway.py`，为 `GatewayClient` 增加 `registered_model_ids(name: str) -> frozenset[str]`，读取 `/v8/management/credentials/models` 的 `models[].id`，凭据标识作编码后的查询参数，不进入错误与日志。订阅归属结合逐凭据注册和来源类型，配置型来源不依赖凭据枚举。`Lineup` 内部按目标 ID 传递唯一、冲突、未核实的判定及原因，启动、探测、菜单和归属共用。启动早期不能确证归属的保存只作为候选，在取得证据前不写入 profile。不能按缓存和显示过滤结果给有歧义的保存定归属。不得把来源不明的 ID 直接交给 `_probe_one`。
  验证：`uv run --locked python -m pytest tests/test_config.py tests/test_profiles.py tests/test_gateway_render.py tests/test_gateway_client.py tests/test_lineup.py tests/test_launch.py tests/test_probe.py tests/test_cli.py tests/test_doctor.py tests/test_templates.py`。加入被排除或未配置的来源仍登记同名 ID、凭据接口失败及回车保存的负例。以隔离实例先确认 `credentials/models` 返回形状和能见范围。配置切换必须用相同的必需 ID 始终在场、但旧的裸别名稍后才消失的场景核验；能通过前缀独有的注册变化证实生效时以该变化为准，若不可观察，不能依赖磁盘 `/config` 或摘要。旧路由不能排除时在既有截止点后报告未核实，不向有歧义的目标发送请求。通过假上游实际接收路径验证，不拿生成文件代替结果。核对模板与副本逐字相同、两份片段可解析，并同步 README 第 5、12 节。
- [ ] **T3.1a 在线切换的写入条件**：修改 `src/claudex/gateway/process.py`、`src/claudex/gateway/render.py`、`src/claudex/cli.py`、`src/claudex/doctor.py` 和对应测试。按设计“来源隔离”统一核对会话启动、探测、网关启动、登录与诊断修复的配置同步。对运行中无法核实的来源切换，在改写配置与摘要前拒绝，不记录待核实目标。保持正常热加载和只读查询，不自动操作现有进程。
  验证：`uv run --locked python -m pytest tests/test_gateway_process.py tests/test_gateway_render.py tests/test_cli.py tests/test_doctor.py tests/test_launch.py tests/test_probe.py`。模拟删除唯一一个与订阅同名且没有前缀的配置来源，前后清单不变。连续两次命令都不能误放行，原配置与摘要逐字不变，未发出推理请求。核对正常设置变化、存在独有注册信号的切换、旧进程已退出后冷启动的正例和只读查询。
- [ ] **T3.1b 启动路由摘要**：在 `src/claudex/config.py`、`src/claudex/gateway/process.py`、`src/claudex/gateway/render.py`、`src/claudex/lineup.py` 和四个入口中，按设计“来源隔离”核对进程的启动路由与实际注册。删除按文件时间推断加载顺序的逻辑，进程年龄只用于就绪窗口。
  Interfaces：`gateway-process.json` 增加可缺失的 `routing_digest`，由进程层记录。没有保存的证据不能根据已经运行后的配置重建。沿用原有配置输入摘要与进程锁，不另设状态文件。
  验证：运行 T3.1a 的测试和 `tests/test_lineup.py`、`tests/test_config.py`。在隔离环境核对只有一个带前缀的同名模型时冷启动与复用成功，修改日志后仍正常，凭据变化不进入摘要，旧记录不能证明冷启动，路由改变再改回不会误用旧证明。重复核对不可观测的危险切换在写入之前被拒绝。
- [ ] **T3.2 公开正文**：修改 `src/claudex/gateway/render.py`、`tests/test_gateway_render.py`，通过现有合并规则实现默认启用与显式关闭，其他相邻键保留。不改写历史阶段。
  验证：`uv run --locked python -m pytest tests/test_gateway_render.py`。检查默认、覆盖、旧配置首次同步、重复同步不改写与文件权限。隔离交互另核对说明、工具、作答前画面、最终回复、回放去重与推理摘要的区别。

## 批次四：费用、额度与 Fast

- [ ] **T4.0 单价与额度的数据校验**：修改 `src/claudex/lineup.py`、`src/claudex/quota.py`、`src/claudex/statusline.py` 与对应测试。按设计“Fast 与计价”分别读取四项报价、识别异常额度和损坏的派生缓存。没有启动记录时移除客户端原生金额。
  Interfaces：`src/claudex/lineup.py:Price` 的 `input` 与 `output` 同两项缓存报价一样允许 `None`。沿用会话记录的四个价格键。无有效报价时不提供价格。
  验证：`uv run --locked python -m pytest tests/test_lineup.py tests/test_quota.py tests/test_statusline.py`。分别覆盖缺输入或输出报价、零价、负单价、非有限数、额度比例越界与两端、余额为负、缓存结构损坏、读取会话记录失败。

- [ ] **T4.1 费用**：修改 `src/claudex/statusline.py`、`tests/test_statusline.py`，在 `src/claudex/launch.py` 与 `tests/test_launch.py` 核对费用缓存的清理规则。使用 `session_id` 和客户端提供的 `transcript_path`，仅读取当前主对话；按转录中经验证的响应边界计量，不能以 `prompt_id`、用量比较或全局唯一的消息 ID 代替。增量位置只推进到完整记录，单次刷新内与跨刷新时同一响应都只计一次。继续使用按 session 区分的私有费用缓存，保证并发更新不会覆盖彼此，旧状态可重建；转录不可用或无法可靠计算时不伪造费用。
  Interfaces：`src/claudex/statusline.py:settle(payload: dict[str, object], record: SessionRecord) -> tuple[float | None, bool]` 返回可核实的参考金额与是否仅覆盖部分用量。第二项改为表示部分统计，调用方同步更新；金额存在时一律为估算。原有增量状态只需另记覆盖是否完整，沿用一份累计；普通附加行、内置渲染与 `slots` 均须标明“部分”。只认当前 `sessionId` 的主转录中非旁支、非合成、非错误的 assistant 响应。优先以请求标识分组，没有时依据同一模型和 `message.id` 在一次调用内的连续内容块；跨用户输入或工具结果不可仅凭同名 ID 合并。分组跨刷新延续。完整 JSONL 行不等于响应完成：需有已验证的终止原因和对应的最终 `usage`，同组多块只结算一次；同组读数不一致时不累加各块。以实际完成响应所属模型与可核实的价格归属结算，不使用用户当前选中模型反推，不能以本次启动记录回填未能归属的旧响应。渲染器仍读取 `cost.total_cost_usd` 与估算前缀，非交互结果不作为交互状态栏输入。
  先行验证：以合成实验的 4、4、2 个内容块构造无正文夹具，模拟工具返回穿插在同一请求的多个块之间，另以模拟上游中途断流、取消、不完整记录、辅助响应和相邻调用重用 ID 验证判据。对零用量、零报价、缺价、跨来源同名模型及从原生接续分别验收。已知费用与未能归属的历史并存时保留已知金额且标“部分”。普通输入 10000 token、参考价每百万 8 美元、缓存读取 490000 token 且无缓存单价时，只计 0.08 美元并标“部分”；若明确缓存单价为零且无其他缺项，则同额不标“部分”。验证部分标记跨刷新和接续保留，全部缺价时不显示伪造的零值。不把未完成响应、未计价部分或预估快照当作完成的费用；未验证的终止类型不得推测。
  验证：`uv run --locked python -m pytest tests/test_statusline.py tests/test_launch.py`。使用合成转录验证两次用量相同的响应、同响应多块、中途刷新、文件末尾不完整、接续、模型切换、无单价与并发。三次主响应的四类用量合计分别应为 `3000, 28000, 0, 320`；另以两笔合成用量 `1000, 500000, 100, 800` 和 `2000, 510000, 200, 900` 按每百万 `8, 0.4, 10, 40` 美元计，最终合计 `0.499`，不计入流式开头的输入预估。检查不缓存正文、工具内容或凭据，不从头重复扫描未变化的文件。
- [ ] **T4.2 Fast 与额度**：修改 `src/claudex/launch.py`、`src/claudex/statusline.py`、`src/claudex/quota.py`、`tests/test_launch.py`、`tests/test_statusline.py`、`tests/test_quota.py`。对环境与片段统一使用 `_strip_fast_header`，不改变其他头的优先级。仅根据实际来源显示已请求 Fast。额度仍按来源最后一次读取状态显示，刷新失败时不得把保留的旧值表述为新值。
  验证：运行三个对应测试文件与全量测试。覆盖 Fast 开关、主模型与辅助模型分别来自不同来源、片段有重复内部头、普通自定义头保留、费用不乘倍率及额度刷新失败与恢复。隔离网关由模拟上游核对实际出站，比较请求体未指定服务档与自带 `speed` 或 `service_tier` 的情况，仅将专用头及对应规则的影响归于 claudex。刷新失败时核对显示的是旧数据及该来源最近成功时间，而不是本轮尝试时间。

## 批次五：视图与设置

- [ ] **T5.1 视图**：修改 `src/claudex/view.py`、`src/claudex/doctor.py`、`src/claudex/launch.py`、`tests/test_view.py`、`tests/test_doctor.py`、`tests/test_launch.py`。`sync`、`inspect` 与 `repair` 采用设计的“配置视图”分类。用临时占位文件复现改名替换链接、主配置有或没有同名文件。不得在诊断中要求手工合并凭据。
  验证：`uv run --locked python -m pytest tests/test_view.py tests/test_doctor.py tests/test_launch.py`。逐一核对初始链接、独立凭据、两种状态文件、其他冲突、诊断修复与重复启动。对旧版两类共享链接分别直接执行 `doctor`、`doctor --fix`，均只说明下次同步将拆分，不在诊断时移除或重建。首次正常同步只移除确认指向主配置的两种旧链接；指向其他位置的同名链接只报告，不交给通用的过期链接清理。主设置、链接目标及独立文件不得被改写。
- [ ] **T5.2 设置合并**：修改 `src/claudex/launch.py`、`tests/test_launch.py`。按模型内字段合并而非整项替换，保留所选档位和压缩窗口。区分启动时的保存值和已验证的实际请求，不重写 Claude Code 的保存机制。
  验证：`uv run --locked python -m pytest tests/test_launch.py tests/test_view.py`。核对同模型 `effortLevel`、`autoCompactWindow` 与生成的上限并存，其他模型与普通配置不变。

## 批次六：整合与升级验收

- [ ] **T6.0 订阅模型的可用凭据**：修改 `src/claudex/lineup.py`、`tests/test_launch.py`、`tests/test_doctor.py`、`tests/test_probe.py`。按设计“订阅模型的凭据可用性”核对已登记的目标。复用原有注册查询与 `src/claudex/quota.py:credential_usable`。启动、诊断、清单和探测共用 `Lineup.source_problem`，网关配置同步仍核对全部可能的注册来源。
  Interfaces：`src/claudex/lineup.py:registered_providers` 返回 `dict[str, dict[str, bool]]`，由模型 ID 和提供方映射到该提供方是否至少有一份可用凭据登记了该模型。`SourceProof` 增加带默认值的内部可用性判据，不改变外部 JSON 键。
  验证：`uv run --locked python -m pytest tests/test_launch.py tests/test_doctor.py tests/test_probe.py tests/test_cli.py tests/test_gateway_render.py`。分别模拟 Codex 与 Antigravity 需要重新登录、冷却、同一模型另有健康凭据及只有其他模型有健康凭据。核对假客户端启动次数、模型清单、菜单与保存记录、诊断中的目标及假网关收到的消息数。另一个来源需要重新登录时仍须识别同名冲突。

- [ ] **T6.1 文档与验收**：修改 `README.md`、`docs/architecture.md`、`docs/surveys/cliproxyapi.md`、`docs/surveys/claude-code-launch-settings.md`、`docs/surveys/model-sources.md`。按来源记录隔离实验的输入、观测位置和局限，不把 API key 模拟路径当作 OAuth 实测。区分安装与切换运行版本，区分服务档意图、真实速度、参考价与账户扣量。记录升级时可复用的最小验证步骤。
  验证：`grep -nP '第一次取到|24 小时|指纹|force-model-prefix|show-codex-commentary|登录凭据|Fast' README.md docs/architecture.md src/claudex/*.py src/claudex/gateway/*.py`，人工核对新旧表述、历史文档边界与命令行帮助。完成全量回归、格式和类型检查。
  分来源验收：以下是最小验收表，按当前支持的五种来源分类。在隔离目录用固定客户端与网关版本、随机回环端口、合成配置和本地模拟上游。先指定来源运行会话启动、`models`、`doctor` 与 `probe` 的项目用例，再把同一组请求通过真实网关，核对模拟上游实际收到的模型、工具参数、图片与档位，记录下游的块类型、次序和计量。实际协议为各源共同支持的部分才横向比较。每项分别记录通过、失败、未验证或不适用及理由。已有有效的同版本同路径证据不重复采集。

  | 来源 | 入口与重点 | 成功判据 |
  | --- | --- | --- |
  | `codex` | Claude 消息到模拟 Responses，比较显示开关与同名路由。 | A、读取、B、提问、最终回复依次到达，回放各一次，只有请求 Fast 的 Codex 目标附加优先档。OAuth 另列。 |
  | `openai` | 模拟 Chat Completions，检查分块工具参数、缓存与 ID。 | 正文与推理字段分离，工具参数完整，最终用量只计一次，无 claudex 附加的 Fast。 |
  | `openrouter` | 以假目录与模拟兼容端点组合检查多层名、变体、目录价格。 | 名称按原始上游 ID 送达，目录映射正确，公开说明可读；不能用兼容接口通过推断真实供应商支持。 |
  | `anthropic` | 以原生消息形状作对照，检查空档位与不连续档位。 | 消息次序和工具调用保持，档位按配置换算，不把省略档位说成关闭思考。 |
  | `antigravity` | 只用合成定义、凭据状态与可隔离的转换样本，检查文字与图像筛选、同名和拒绝。 | 禁用或需要登录时不误报可用。无法模拟真实 OAuth 时明确该链路未验证，不调用停用账户或以其他来源替代。 |

  共用判据：对客户端记录新建、接续、换模型、输出上限、工具失败与取消、含图或文件载荷。核对状态栏模型 ID 的后缀、辅助请求与同用量响应。只有真实会话的读数满足 `docs/iteration.md` 中的验收条件，才能将相应项目从路线图中移除。实际询问前的可读性以等待作答时的画面为准；已有 `2.1.353` 和 `8.1.31` 的 Codex 合成场景验收。强制行为的用例失败则修复后再交付；真实账户、服务端权限审查与无法模拟的能力不以离线成功代替，也不承诺已验证。没有许可时不触碰生产实例。
- [ ] **T6.2 合并后同步设计记录与安装示例**：修改 `docs/decisions.md`、`docs/iteration.md`，写明本设计与计划的入口、实际验证边界、与旧决定的取代关系；发布时修改 `src/claudex/__init__.py` 与 README 安装示例。
  验证：核对 `uv lock --check`、安装示例与版本定义、当前状态及已知问题，不能用旧版测试替代最终检出上的全量验证。
