# claudex

claudex 以一份专用的启动设置运行 Claude Code，将模型请求经本机回环地址上的 CLIProxyAPI 网关转到使用者选定的后端。claudex 是一个 uv 项目，开发使用 Python 3.14，语法以 3.12 为准。本文件只记录本项目特有的信息：README 写给使用者阅读，本文件写给在本仓库做开发的 agent 阅读。

## 开始之前先读

- `docs/architecture.md`：开工之前通读。其中“改动时要守住的约束”一节列出不能放松的设计前提。
- `docs/iteration.md`：只阅读“当前状态”一节。
- `README.md` 第 5 节到第 13 节：配置、启动选项、推理强度、与普通会话的关系、命令、诊断、状态栏与 `slots` 的格式、网关、文件与环境变量，这是 claudex 的对外接口，改动之前先了解现状。
- `docs/decisions.md`：不通读，按关键词检索之后阅读命中的条目。

项目的调研档案：

| 标题 | 何时查 |
| --- | --- |
| Claude Code 在专用启动设置与视图目录下的行为 | 改动启动设置的键、`modelPicker` 或 `modelSettings` 的写法之前；改动视图目录的同步、链接与用户设置的叠加之前；改动状态栏适配器读取或改写的字段之前；Claude Code 升级之后核对这些行为是否仍然成立时 |
| CLIProxyAPI v8：claudex 用到的配置与接口 | 改动 `gateway/render.py` 生成的键、`requests.payload` 的规则或写入的办法之前；改动 `gateway/client.py`、`lineup.py`、`quota.py` 读取的管理接口与应答字段之前；改动假网关的应答形状之前；判读网关的报错、冷却与断流之前；网关升级之后核对这些读数是否仍然成立时 |
| 模型来源：接口、型号与计价 | 为某个来源写模型条目（`context`、`efforts`、`catalog`、`behaves_as`）或新增来源类型之前；改动 `lineup.py`、`effort.py` 对型号与档位的判断、费用估算或 OpenRouter 目录字段的读取之前；某个来源上架、改名或退役型号，或者改动 Fast 的写法之前 |

## 怎样运行与验证

环境按锁文件同步：`uv sync --locked --group dev --python 3.14`。运行与测试一律带 `--locked`。

| 项 | 取值 |
| --- | --- |
| 怎样运行测试 | 定向：`uv run --locked python -m pytest tests/test_<模块>.py`（10 秒之内）；全量：`uv run --locked python -m pytest -rs`（60 秒之内，`-rs` 的输出应为空，即没有跳过的用例）；列出全部测试：`uv run --locked python -m pytest --collect-only -q` |
| 怎样调用项目的命令 | `uv run --locked python -P -m claudex.cli <命令>`，命令见 `help`。在仓库里试运行时，先将 `CLAUDEX_CONFIG_DIR`、`CLAUDEX_DATA_DIR`、`CLAUDEX_STATE_DIR`、`CLAUDEX_CACHE_DIR`、`CLAUDEX_GATEWAY_DIR`、`CLAUDEX_BIN_DIR` 与 `CLAUDEX_MAIN_CLAUDE_DIR`、`CLAUDEX_MAIN_CLAUDE_JSON` 指到临时目录，不读写真实的配置、网关与 Claude 配置 |
| 开始之前要读的文档 | 见上方“开始之前先读”一节 |
| 改了什么要同步改什么 | 见下方“改了什么要同步改什么”一节 |
| 决策与状态记在哪里 | 决策记在 `docs/decisions.md`；当前状态、已知问题与路线图记在 `docs/iteration.md` |
| 改了哪些目录就运行哪些测试 | 全量只需十几秒，任何改动都运行全量；定向的命令只在反复调试一个模块时使用。类型检查每次都对整个项目运行 |
| 怎样检查与格式化 | `ruff check .` 与 `ruff format --check .`，规则集在仓库的 `ruff.toml`；`basedpyright --pythonpath .venv/bin/python`，standard 档，配置在 `pyproject.toml`；补全脚本 `shellcheck -x src/claudex/templates/completion.bash` 与 `shfmt -d -ln bash -i 2 -ci -bn src/claudex/templates/completion.bash`。都以零问题为准。ruff 与 basedpyright 不在项目环境里，使用 PATH 上的命令 |
| 查引用时检索哪些目录 | `src/claudex/`（包括 `templates/`）、`tests/`、`examples/`、`docs/`、`README.md` 与本文件；扩展名 `.py`、`.md`、`.toml`、`.yaml`、`.json`、`.bash` |
| 本机配置与数据在哪里 | 配置目录 `~/.config/claudex/`（`claudex.toml`、两份片段与 key 文件，由使用者维护）；数据目录 `~/.local/share/claudex/`（网关的 OAuth 凭据）；状态目录 `~/.local/state/claudex/`（网关配置、进程记录、会话的启动设置与记录、额度缓存、各 profile 记住的主模型 `profiles.json`、视图目录）；缓存目录 `~/.cache/claudex/`。各自先读取 `CLAUDEX_*_DIR`，前四个再读取对应的 `XDG_*_HOME`。claudex 依赖使用者的 Claude 配置目录（`CLAUDE_CONFIG_DIR` 或 `~/.claude`），只读取，不写入其中的用户设置 |

## 只能用指定的办法修改的内容

下表是完整的清单，新增时在这里添加一行。

| 内容 | 唯一的修改办法 |
| --- | --- |
| 项目环境 `.venv/` 与锁文件 `uv.lock` | uv 命令；增减依赖与改写锁文件（`uv add`、`uv remove`、`uv lock`）由维护者执行 |
| 起步配置 `src/claudex/templates/claudex.toml` | 与 `examples/claudex.toml` 逐字相同，由测试断言；更改一处时必须同时更改另一处 |
| 本机的配置目录与数据目录 | 只由 `claudex init`、`claudex key set`、`claudex login` 写入，此后由使用者维护；测试不得读写真实的目录 |
| 状态目录与缓存目录 | 只经 claudex 的命令与状态栏适配器写入；测试不得读写真实的目录 |
| 使用者的 Claude 配置目录 | claudex 只将视图目录里 Claude Code 新建的条目并入使用者的 Claude 配置目录，不覆盖已有的内容，不写入其中的用户设置；测试只使用临时目录里伪造的一份 |

## 改了什么要同步改什么

下表是完整的清单。

| 改动 | 必须同步 |
| --- | --- |
| `claudex.toml` 的键或校验规则 | `config.py`，`src/claudex/templates/claudex.toml` 与 `examples/claudex.toml`，README 第 5 节，`tests/test_config.py`；键的含义改变时更改键的名字 |
| 两份片段的规则 | `config.py`，`gateway/render.py` 或 `launch.py`，`examples/` 下的示例，README 第 5.4 节，对应的测试 |
| 网关配置生成的键、规则或写入的办法 | `gateway/render.py`，README 第 12 节，`docs/architecture.md`，`tests/test_gateway_render.py`；读数有变时同步项目的调研档案 |
| 启动设置的键 | `launch.py`，README 第 6 节，`tests/test_launch.py`；读数有变时同步项目的调研档案 |
| 视图目录的同步规则 | `view.py`，README 第 8 节，`docs/architecture.md`，`tests/test_view.py` |
| 状态栏改写的字段、`slots` 的键或附加行 | `statusline.py`，README 第 11 节，`tests/test_statusline.py` |
| 命令、启动选项或退出码 | `cli.py` 的 `COMMANDS` 与 `LAUNCH_OPTIONS`，`src/claudex/templates/completion.bash`，README 第 6 节与第 9 节，`tests/test_cli.py` |
| 诊断的节或修复的范围 | `doctor.py`，README 第 10 节，`tests/test_doctor.py` |
| 文件的位置或环境变量 | `paths.py`，README 第 13 节，`docs/architecture.md` 的“数据的位置”一节，`tests/test_paths.py` 与 `tests/conftest.py` |
| 计价或额度的来源 | `lineup.py`、`quota.py`、`statusline.py`，README 第 11 节，对应的测试 |
| 推理档位的换算 | `effort.py`（只有 `resolve` 一个换算函数），README 第 7 节，`tests/test_effort.py` |
| 上游或网关的行为有新的读数 | `docs/surveys/` 下对应的档案，`tests/fake_gateway.py` 或 `tests/fake_services.py` 的应答形状 |
| 运行依赖的版本 | `pyproject.toml` 里固定的版本；由维护者改写锁文件之后重新运行全部验证 |
| 发布新版本 | `src/claudex/__init__.py` 的 `__version__`，git tag，README 第 3 节安装命令里的 tag |
| 模块的职责或设计原则 | `docs/architecture.md` |

## 本项目特有的约定

- 注释、docstring、面向使用者的字符串与提交信息使用中文；面向使用者的文本使用“您”称呼读者。
- 测试全部离线：网关由 `tests/fake_gateway.py` 的假程序代替，`claude` 由 `tests/fake_claude.py` 代替，OpenRouter 目录、网关的发布页与额度接口由 `tests/fake_services.py` 代替；`tests/conftest.py` 的自动夹具将六个可写的根、`HOME` 与 Claude 配置目录指到临时目录，将外部地址常量指到不可达的本机地址。测试不得访问真实的网关、网络与 Claude 配置，不得运行真实的 `claude`。
- 测试与示例里的来源名、模型 id 与地址都使用虚构的写法（来源名如 `sub`、`or`、`plan`，模型 id 如 `model-a`、`vendor/model-c`，域名使用 `example.invalid`）；源码里不出现任何具体的模型名与网关的版本号。
- 假网关与假服务的应答形状照真实接口的读数编写，读数记在项目的调研档案里；改应答形状之前先核对读数。
- 下面几种问题必须立即修复：key 进入命令行参数、日志、错误信息、启动设置、会话记录或缓存；key 文件或网关配置的权限不是 0600；claudex 写入了使用者的用户设置，或者覆盖了使用者 Claude 配置里已有的内容；状态栏的费用重复计算或漏算。
- 下面几种问题应在合并之前修复：文档里的命令与 `claudex help` 不一致；报错没有写明期望什么与怎样解决；测试依赖真实的网关、网络或主目录。
- 版本处于 0.x，不承诺兼容；不兼容的改动应当提升次版本号，升级之后要做的事应当写入附注 tag 的消息。
