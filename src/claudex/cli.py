"""命令分发与各命令的入口（设计 §8）。

claudex 只在完全认得输入时才启动会话：第一个参数是命令名时执行命令，是启动选项或者
`--` 时进入启动，没有参数时进入启动，其余情形以退出码 2 报错。进入启动之后，`--`
之前只接受启动选项，`--` 之后的参数原样交给 `claude`。命令表 `COMMANDS` 是分发、
帮助与补全共用的名字来源。
"""

import difflib
import http.client
import json
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from importlib import resources
from pathlib import Path
from typing import cast

from claudex import (
    __version__,
    doctor,
    effort,
    keys,
    launch,
    lineup,
    paths,
    probe,
    profiles,
    quota,
    view,
)
from claudex.config import (
    GENERIC_TYPES,
    SLOT_KEYS,
    SUBSCRIPTION_TYPES,
    TIERS,
    Config,
    Profile,
    Source,
    Tier,
    load_claude_extra,
    load_config,
)
from claudex.gateway import install, process, render
from claudex.gateway.client import (
    ANTHROPIC_VERSION,
    AUTHENTICATED_OPENER,
    GatewayClient,
)
from claudex.output import (
    ClaudexError,
    ConfigError,
    GatewayError,
    KeyFileError,
    UsageError,
    emit,
    mark,
    note,
    report,
)

PRIVATE_DIR_MODE = 0o700
LOGIN_TIMEOUT = 600.0
UPSTREAM_TIMEOUT = 15.0
LOGIN_FLAGS: dict[str, list[str]] = {
    "codex": ["-codex-device-login"],
    "antigravity": ["-antigravity-login", "-no-browser"],
}
# 启动选项：除 --fast 之外都带一个取值
LAUNCH_OPTIONS: tuple[str, ...] = (
    "--profile",
    "--model",
    *(f"--{name}" for name in TIERS),
    "--all",
    "--fast",
)
HELP_ALIASES = ("--help", "-h")
VERSION_ALIASES = ("--version", "-V")
LAUNCH_HINT = "交给 claude 的参数写在 -- 之后，例如 claudex -- --resume"


@dataclass(frozen=True)
class Command:
    """一个命令：处理函数（参数是命令名之后的参数，返回退出码）与一句说明。"""

    handler: Callable[[list[str]], int]
    summary: str


# -----------------------------------------------------------------------------
# 参数的小工具


def _flags(
    args: Sequence[str], allowed: Sequence[str], *, allow_values: bool = False
) -> tuple[list[str], set[str]]:
    """仅接受名称或引用的命令允许用 `--` 终止选项解析。"""
    positional: list[str] = []
    flags: set[str] = set()
    for index, arg in enumerate(args):
        if arg == "--" and allow_values:
            positional.extend(args[index + 1 :])
            break
        if arg.startswith("-"):
            if arg not in allowed:
                accepted = (
                    f"此命令接受的选项：{' '.join(allowed)}"
                    if allowed
                    else "此命令不接受选项"
                )
                raise UsageError(f"无法识别的选项 {arg}", accepted)
            flags.add(arg)
        else:
            positional.append(arg)
    return positional, flags


def _only_flags(args: Sequence[str], allowed: Sequence[str] = ()) -> set[str]:
    """解析不接受位置参数的命令。"""
    positional, flags = _flags(args, allowed)
    if positional:
        raise UsageError(f"此命令不接受位置参数 {positional[0]!r}")
    return flags


def _config() -> Config:
    return load_config(paths.config_file())


def _private_dir(path: Path) -> list[Path]:
    """以 0700 建立目录（含缺失的上级），返回新建的目录。"""
    created: list[Path] = []
    missing: list[Path] = []
    current = path
    while not current.exists():
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        directory.mkdir(mode=PRIVATE_DIR_MODE)
        directory.chmod(PRIVATE_DIR_MODE)
        created.append(directory)
    return created


def _source(config: Config, name: str) -> Source:
    if name not in config.sources:
        known = "、".join(config.sources)
        raise UsageError(
            f"配置里没有来源 {name!r}",
            f"已有的来源是 {known}" if known else "配置里没有任何来源",
        )
    return config.sources[name]


# -----------------------------------------------------------------------------
# 启动


def _launch(args: list[str]) -> int:
    """解析启动选项，读取配置，进入启动。"""
    profile: str | None = None
    model: str | None = None
    all_ref: str | None = None
    fast = False
    overrides: dict[Tier, str] = {}
    seen: set[str] = set()
    rest: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            rest = args[index + 1 :]
            break
        if arg not in LAUNCH_OPTIONS:
            raise UsageError(f"无法识别的启动选项 {arg}", LAUNCH_HINT)
        if arg in seen:
            raise UsageError(f"启动选项 {arg} 重复出现")
        seen.add(arg)
        if arg == "--fast":
            fast = True
            index += 1
            continue
        if index + 1 >= len(args) or args[index + 1] == "--":
            raise UsageError(f"启动选项 {arg} 缺少取值")
        value = args[index + 1]
        if arg == "--profile":
            profile = value
        elif arg == "--model":
            model = value
        elif arg == "--all":
            all_ref = value
        else:
            overrides[cast("Tier", arg.removeprefix("--"))] = value
        index += 2
    if all_ref is not None and (model is not None or overrides):
        raise UsageError(
            "--all 不能与 --model、--fable、--opus、--sonnet、--haiku 同时使用"
        )
    config = _config()
    # 两份片段在任何网络请求之前读取并校验（设计 §6.1 第 2 步）
    gateway_extra = render.check_extra(config)
    claude_extra = load_claude_extra()
    selection = launch.resolve_selection(
        config, profile=profile, model=model, overrides=overrides, all_ref=all_ref
    )
    # 启动前只读取会话保存的候选，归属与记录须等到在线核实之后。
    saved = launch.absorb_from_view(config)
    selection = launch.use_remembered(config, selection)
    launch.launch(
        config,
        selection,
        fast=fast,
        claude_args=rest,
        gateway_extra=gateway_extra,
        claude_extra=claude_extra,
        saved_at_start=saved,
    )


# -----------------------------------------------------------------------------
# 命令


def _init(args: list[str]) -> int:
    _only_flags(args)
    created: list[Path] = []
    for directory in (paths.config_dir(), paths.data_dir(), paths.auth_dir()):
        created.extend(_private_dir(directory))
    created.extend(keys.generate_local_keys())
    config_file = paths.config_file()
    if not config_file.exists():
        template = resources.files("claudex") / "templates" / "claudex.toml"
        config_file.write_text(template.read_text(encoding="utf-8"), encoding="utf-8")
        created.append(config_file)
    for path in created:
        emit(f"已建立 {path}")
    if not created:
        emit("配置目录、数据目录、两枚本机 key 与配置文件均已存在，未做改动")
    return 0


def _efforts_text(efforts: tuple[str, ...] | None) -> str:
    if efforts is None:
        return "档位：未核实"
    if not efforts:
        return "档位：不支持"
    return "档位：" + " ".join(efforts)


def _take_value(args: list[str], option: str) -> tuple[list[str], str | None]:
    """从参数里取出 `option <取值>`，返回其余的参数与取值；没有这个选项时为 None。

    与启动选项一样，下一个词一律当作取值，即使它以 `-` 开头。
    """
    rest: list[str] = []
    value = None
    words = iter(args)
    for word in words:
        if word == "--":
            rest.extend((word, *words))
            break
        if word != option:
            rest.append(word)
        elif value is not None:
            raise UsageError(f"选项 {option} 重复出现")
        else:
            value = next(words, None)
            if value is None:
                raise UsageError(f"选项 {option} 缺少取值")
    return rest, value


def _roles(profile: Profile, ref: str) -> list[str]:
    """模型在 profile 里担任的位置，按 main、fable、opus、sonnet、haiku 的次序。"""
    slots = {"main": profile.main, **profile.tiers}
    return [key for key in SLOT_KEYS if slots[key] == ref]


def _in_menu(profile: Profile, model: lineup.Model) -> bool:
    """模型是否因 `menu` 而在 `/model` 里可见：`menu` 点名它，或者列了它的来源。"""
    return model.ref in profile.menu or model.source in profile.menu


def _role_text(roles: list[str], menu: bool) -> str:
    names = ["主模型" if role == "main" else f"{role} 级别" for role in roles]
    if menu:
        names.append("menu")
    return "[" + "、".join(names) + "]" if names else ""


def _models(args: list[str]) -> int:
    args, profile = _take_value(args, "--profile")
    positional, flags = _flags(
        args, ("--upstream", "--refresh", "--json"), allow_values=True
    )
    if len(positional) > 1:
        raise UsageError("models 至多接受一个来源名")
    config = _config()
    source_name = positional[0] if positional else None
    if source_name is not None:
        _source(config, source_name)
    profile_name = config.default_profile if profile is None else profile
    if profile_name not in config.profiles:
        raise UsageError(
            f"配置里没有名为 {profile_name!r} 的 profile",
            f"已有的 profile 是 {'、'.join(config.profiles)}",
        )
    if "--upstream" in flags:
        if source_name is None:
            raise UsageError(
                "--upstream 需要一个来源名", "写成 claudex models <来源名> --upstream"
            )
        return _upstream_models(config, source_name, as_json="--json" in flags)
    status, deadline = process.query_status(config)
    client = None
    if status.healthy:
        client = GatewayClient(
            config.port, keys.read_client_key(), keys.read_management_key()
        )
    chosen = config.profiles[profile_name]
    refs = tuple(
        ref
        for ref in (chosen.main, *chosen.tiers.values())
        if source_name in (None, ref.split("/", 1)[0])
    )
    with lineup.cold_route_scope(lambda: process.cold_route_proof(config, status.pid)):
        found = lineup.wait_for_lineup(
            config,
            client,
            deadline=deadline,
            refresh="--refresh" in flags,
            assess=lambda current: lineup.assess_registration(config, current, refs),
        )
    for ref in dict.fromkeys(refs):
        if problem := found.source_problem(config, ref):
            note(f"claudex：{ref}：{problem}")
    try:
        record = profiles.read().get(profile_name)
    except profiles.RecordsError as error:
        note(f"claudex：{error.message}；{error.fix}")
        record = None
    remembered = record.model if record is not None else None
    models = [m for m in found.models if source_name in (None, m.source)]
    unusable = [
        item
        for item in found.unusable.values()
        if source_name in (None, item.model.source)
        and not found.source_problem(config, item.model.ref)
    ]
    missing = [
        ref for ref in found.missing if source_name in (None, ref.split("/", 1)[0])
    ]
    origins: dict[str, lineup.Origin] = {
        name: origin
        for name, origin in found.origins.items()
        if source_name in (None, name)
    }
    if "--json" in flags:
        entries: list[tuple[lineup.Model, lineup.Unusable | None]] = [
            (m, None) for m in models
        ]
        entries.extend((item.model, item) for item in unusable)
        payload = {
            "gateway": "running" if status.healthy else "not_running",
            "profile": profile_name,
            "remembered_main": remembered,
            "origins": origins,
            "missing": missing,
            "models": [
                {
                    "ref": m.ref,
                    "gateway_id": m.gateway_id,
                    "name": m.name,
                    "usable": item is None,
                    "unusable_reason": None if item is None else item.reason,
                    "input_limit": m.context,
                    "efforts": None if m.efforts is None else list(m.efforts),
                    "rewrites": dict(effort.rewrites(m.efforts)) if m.efforts else {},
                    "roles": _roles(chosen, m.ref),
                    "menu": _in_menu(chosen, m),
                    "aa_intelligence": m.intelligence,
                }
                for m, item in entries
            ],
        }
        emit(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    if not status.healthy:
        note("claudex：网关未运行，候选模型未与网关核对；元数据来源见各项说明")
    which = "默认的 profile" if profile is None else "--profile 所选"
    emit(f"profile {profile_name}（{which}）：")
    emit(f"  主模型：{chosen.main}")
    if remembered is not None:
        emit(f"  记住的主模型：{remembered}")
    for tier in TIERS:
        emit(f"  {tier} 级别：{chosen.tiers[tier]}")
    if chosen.menu:
        emit(f"  menu：{'、'.join(chosen.menu)}")
    for name, source_origin in origins.items():
        source = config.sources[name]
        origin = lineup.origin_text(source.type, source_origin)
        data = f"：{origin}" if origin is not None else ""
        emit(f"来源 {source.name}（类型 {source.type}）{data}")
        # 模型一行以两个空格加模型引用起头，补全脚本按这个形状抽取模型引用
        for m in (m for m in models if m.source == source.name):
            parts = [f"  {m.ref}", m.name]
            if m.context is not None:
                parts.append(f"输入上限 {m.context}")
            parts.append(_efforts_text(m.efforts))
            if m.intelligence is not None:
                parts.append(f"AA {m.intelligence}")
            roles = _role_text(_roles(chosen, m.ref), _in_menu(chosen, m))
            if roles:
                parts.append(roles)
            emit("  ".join(parts))
            if m.efforts:
                mapping = effort.rewrites(m.efforts)
                if mapping:
                    text = " ".join(f"{a}→{b}" for a, b in mapping.items())
                    emit(f"      换算：{text}")
    if unusable:
        # 这一组的行以“两个空格加短横”起头，补全脚本的抽取规则不会匹配它们
        emit(f"不可用（输入上限不足 {lineup.MIN_INPUT} 或无法取得）：")
        for item in unusable:
            parts = [f"  - {item.model.ref}", lineup.unusable_text(item)]
            roles = _role_text(
                _roles(chosen, item.model.ref), _in_menu(chosen, item.model)
            )
            if roles:
                parts.append(roles)
            emit("  ".join(parts))
    for ref in missing:
        emit(f"[!] {ref} 不在网关的清单里")
    return 0


def _upstream_models(config: Config, name: str, *, as_json: bool) -> int:
    source = config.sources[name]
    if source.type not in GENERIC_TYPES:
        raise UsageError(f"--upstream 只用于通用来源，{name!r} 是 {source.type} 类来源")
    key = keys.read_source_key(name)
    if key is None:
        raise KeyFileError(
            f"来源 {name!r} 没有 key 文件",
            f"运行 claudex key set {launch.positional_arg(name)}",
        )
    base = (
        render.OPENROUTER_BASE_URL if source.type == "openrouter" else source.base_url
    )
    url = f"{str(base).rstrip('/')}/models"
    headers = (
        {"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION}
        if source.type == "anthropic"
        else {"Authorization": f"Bearer {key}"}
    )
    hint = f"请检查来源 {name} 的地址、网络和 key"
    try:
        request = urllib.request.Request(url, headers=headers)
        with AUTHENTICATED_OPENER.open(request, timeout=UPSTREAM_TIMEOUT) as response:
            payload: object = json.loads(response.read())
    except urllib.error.HTTPError as error:
        error.close()
        raise GatewayError(f"上游 {name} 返回状态码 {error.code}", hint) from None
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise GatewayError(
            f"请求上游 {name} 失败：{type(error).__name__}", hint
        ) from None
    data = (
        cast("dict[str, object]", payload).get("data")
        if isinstance(payload, dict)
        else None
    )
    if not isinstance(data, list):
        raise GatewayError(f"上游 {name} 的应答里没有 data 列表", hint)
    ids = [
        str(cast("dict[str, object]", item).get("id"))
        for item in cast("list[object]", data)
        if isinstance(item, dict)
        and isinstance(cast("dict[str, object]", item).get("id"), str)
    ]
    if as_json:
        emit(json.dumps({"source": name, "models": ids}, ensure_ascii=False))
    else:
        for model_id in ids:
            emit(model_id)
    return 0


def _drop_pending(pending: view.PendingSave) -> None:
    """客户端不参与视图锁；再次读取失败或保存值变化时保留原记录。"""
    pending.drop()
    if pending.model is not None:
        raise ClaudexError(
            "视图设置已变化或无法读取，未重置",
            "请检查视图设置，并确认其他会话不再保存模型后重试",
        )


def _profile(args: list[str]) -> int:
    """`profile reset <名>|--all`：删去 profile 记住的主模型（设计 1.5）。

    离线核实当前视图中待处理的保存，确认归属后再删除记录。全量操作不区分归属，
    但仍需确认设置可读。正在运行的客户端仍可能另行保存。
    """
    match args:
        case ["reset", "--all"]:
            name = None
        case ["reset", "--", name] | ["reset", name]:
            pass
        case _:
            raise UsageError(
                "用法：claudex profile reset [--] <名> 或 claudex profile reset --all"
            )
    config = None if name is None else _config()
    record = None
    with view.pending_save() as pending:
        if not pending.readable:
            raise ClaudexError(
                "无法核实视图设置中保存的主模型，未重置",
                f"请检查 {view.view_dir() / view.SETTINGS_NAME} 的内容和读取权限后重试",
            )
        dropped = pending.model
        if config is None:
            _drop_pending(pending)
            profiles.forget(None)
        else:
            assert name is not None
            with profiles.edit() as records:
                if name not in config.profiles and name not in records:
                    known = "、".join(dict.fromkeys([*config.profiles, *records]))
                    raise UsageError(
                        f"配置和记忆中都没有名为 {name!r} 的 profile",
                        f"已有的 profile 与记录是 {known}",
                    )
                if dropped is not None and profiles.reset_includes(
                    config, name, dropped, lineup.cached_definition_ids()
                ):
                    _drop_pending(pending)
                else:
                    dropped = None
                record = records.pop(name, None)
    if dropped is not None:
        emit(f"已删除会话中尚未读取的已保存主模型 {dropped}")
    if config is None:
        emit("已删除全部 profile 记住的主模型；下次启动时各 profile 均从 main 开始")
        return 0
    if record is None:
        emit(f"profile {name} 没有记住的主模型")
        return 0
    emit(f"已删除 profile {name} 记住的主模型 {record.model}；下次启动时从 main 开始")
    return 0


def _key(args: list[str]) -> int:
    positional, _flags_found = _flags(args, (), allow_values=True)
    if positional[:1] != ["set"] or len(positional[1:]) != 1:
        raise UsageError("用法：claudex key set <来源名>，key 从标准输入读入")
    config = _config()
    name = positional[1]
    source = _source(config, name)
    if source.type not in GENERIC_TYPES:
        raise UsageError(
            f"{name!r} 是订阅来源，不需要 key",
            f"订阅来源使用 claudex login {launch.positional_arg(name)} 登录",
        )
    keys.write_source_key(name, sys.stdin.read())
    emit(f"已写入 {paths.source_key_file(name)}")
    return 0


def _login(args: list[str]) -> int:
    positional, _flags_found = _flags(args, (), allow_values=True)
    if len(positional) != 1:
        raise UsageError("用法：claudex login <来源名>")
    config = _config()
    name = positional[0]
    source = _source(config, name)
    if source.type not in SUBSCRIPTION_TYPES:
        raise UsageError(
            f"{name!r} 是通用来源，不需要登录",
            f"请使用 claudex key set {launch.positional_arg(name)} 写入 key",
        )
    for directory in (paths.data_dir(), paths.auth_dir()):
        if not directory.is_dir():
            raise ConfigError(f"数据目录 {directory} 不存在", "运行 claudex init")
    link = paths.gateway_link()
    if not link.exists():
        raise GatewayError(
            f"网关的二进制 {link} 不存在", "运行 claudex gateway install"
        )
    process.sync_config(config, lineup.static_metadata(config))
    command = [
        str(link),
        "-config",
        str(paths.gateway_config_file()),
        *LOGIN_FLAGS[source.type],
    ]
    try:
        result = subprocess.run(command, timeout=LOGIN_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        raise GatewayError(f"登录未在 {LOGIN_TIMEOUT:g} 秒内完成") from None
    if result.returncode != 0:
        raise GatewayError(f"网关的登录以退出码 {result.returncode} 结束")
    return 0


def _confirm(question: str, flags: set[str]) -> bool:
    """标准输入是终端并且没有 --yes 时请使用者确认。"""
    if "--yes" in flags or not sys.stdin.isatty():
        return True
    answer = input(f"{question} [y/N] ")
    return answer.strip().lower() in ("y", "yes")


def _gateway(args: list[str]) -> int:
    if not args:
        raise UsageError("用法：claudex gateway start|stop|restart|status|install")
    action, rest = args[0], args[1:]
    if action == "start":
        _only_flags(rest)
        config = _config()
        running = process.ensure_running(config, lineup.static_metadata(config))
        state = "已启动" if running.started else "已在运行"
        emit(f"网关{state}，端口 {running.port}")
        return 0
    if action in ("stop", "restart"):
        flags = _only_flags(rest, ("--yes",))
        config = _config()
        if not _confirm("此操作会中断正在经网关通信的会话。是否继续？", flags):
            note("claudex：已取消")
            return 1
        if action == "stop":
            emit("网关已停止" if process.stop(config) else "网关未运行")
            return 0
        running = process.restart(config, lineup.static_metadata(config))
        if not running.started:
            emit(f"网关已在运行，未重启，端口 {running.port}")
            return 1
        emit(f"网关已启动，端口 {running.port}")
        return 0
    if action == "status":
        _only_flags(rest)
        config = _config()
        status = process.status(config)
        emit(f"二进制：{status.binary or '未安装'}")
        emit(f"已安装的版本：{status.installed_version or '未知'}")
        if status.running:
            emit(f"运行中的版本：{status.running_version or '未知'}")
        if (
            status.running_version is not None
            and status.running_version != status.installed_version
        ):
            emit(
                "运行中的网关不是已安装的版本；运行 claudex gateway restart "
                "切换到已安装的版本；重启会中断正在经网关通信的会话"
            )
        pid = f"（进程 {status.pid}）" if status.pid is not None else ""
        emit(f"进程：{'运行中' if status.running else '未运行'}{pid}")
        emit(f"端口：{status.port}")
        emit(f"健康检查：{'通过' if status.healthy else '未通过'}")
        try:
            latest = install.latest_release()
        except GatewayError:
            latest = "未取得"
        emit(f"最新的正式发布：{latest}")
        return 0
    if action == "install":
        positional, _flags_found = _flags(rest, ())
        if len(positional) > 1:
            raise UsageError("用法：claudex gateway install [版本]")
        installed = install.install(positional[0] if positional else None)
        state = "已切换到" if installed.switched else "当前已是"
        emit(f"网关{state}版本 {installed.version}：{installed.path}")
        if _gateway_running():
            note(
                "claudex：网关正在运行，"
                "新版本在下次运行 claudex gateway restart 之后生效"
            )
        return 0
    raise UsageError(
        f"gateway 没有子命令 {action}",
        "子命令是 start、stop、restart、status、install",
    )


def _gateway_running() -> bool:
    """配置读得到并且网关在运行时为真；只用于安装之后的提示。"""
    try:
        return process.status(_config()).running
    except ClaudexError:
        return False


def _percent(fraction: float) -> str:
    return f"{fraction * 100:.0f}%"


def _moment(epoch: int) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(epoch))


def _window_text(window: quota.QuotaWindow, read_at: int | None) -> str:
    """一个窗口的一行。重置时刻已经过去时写“已过期（记于 <时刻>）”：记下的时刻
    取窗口自己的 `recorded_at`（逐模型信号的观测时刻），否则取来源的读取时刻。"""
    if window.expired(time.time()):
        recorded = window.recorded_at if window.recorded_at is not None else read_at
        when = f"（记于 {_moment(recorded)}）" if recorded is not None else ""
        return f"{window.label} 已过期{when}"
    text = f"{window.label} 已用 {_percent(window.used_fraction)}"
    if window.resets_at is not None:
        text += f"（{_moment(window.resets_at)} 重置）"
    return text


def _quota(args: list[str]) -> int:
    flags = _only_flags(args, ("--refresh", "--json"))
    config = _config()
    snapshot = quota.load_cache()
    stale = snapshot is None or time.time() - snapshot.written_at > quota.CACHE_MAX_AGE
    if "--refresh" in flags or stale:
        snapshot = quota.refresh(config)
    assert snapshot is not None
    if "--json" in flags:
        payload = {
            "written_at": snapshot.written_at,
            "sources": {name: asdict(item) for name, item in snapshot.items.items()},
        }
        emit(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    if not snapshot.items:
        emit("配置里没有带额度的来源")
    for item in snapshot.items.values():
        emit(f"来源 {item.source}（类型 {item.source_type}）")
        for window in item.windows:
            emit(f"  {_window_text(window, item.read_at)}")
        if item.credits is not None:
            emit(f"  credits {item.credits:g}")
        # 网关从响应头按模型记下的信号，文本模型也有，所以不称“图像”
        for model_id, windows in item.model_signals:
            texts = "；".join(_window_text(w, item.read_at) for w in windows)
            emit(f"  模型 {model_id}：{texts}")
        for bucket in item.buckets:
            emit(f"  {_window_text(bucket.window, item.read_at)}")
        if item.balance is not None:
            emit(f"  余额 ${item.balance:.2f}")
        if item.failure is not None:
            emit(f"  [!] 最近一次读取失败：{item.failure}")
        if item.read_at is None:
            emit("  尚未读取")
    return 0


def _doctor(args: list[str]) -> int:
    flags = _only_flags(args, ("--fix", "--json"))
    findings = doctor.run(paths.config_file(), fix="--fix" in flags)
    if "--json" in flags:
        emit(json.dumps([asdict(f) for f in findings], ensure_ascii=False, indent=2))
    else:
        for finding in findings:
            mark(finding.level, f"{finding.section}：{finding.message}", finding.fix)
    return 1 if any(f.level == "fail" for f in findings) else 0


def _yes_no(value: bool | None) -> str:
    if value is None:
        return "未检验"
    return "接受" if value else "不接受"


def _probe(args: list[str]) -> int:
    refs, _flags_found = _flags(args, (), allow_values=True)
    if not refs:
        raise UsageError("用法：claudex probe <模型引用>…")
    config = _config()
    for result in probe.probe(config, refs):
        emit(f"{result.ref}（网关里的 id：{result.gateway_id}）")
        emit(f"  应答：{'正常' if result.reply else '失败'}")
        if result.error is not None:
            emit(f"  {result.error}")
            continue
        emit(f"  工具声明：{_yes_no(result.tools)}")
        if result.efforts:
            texts = " ".join(
                f"{level}：{_yes_no(ok)}" for level, ok in result.efforts.items()
            )
            emit(f"  推理档位：{texts}")
        if result.efforts_note is not None:
            emit(f"  {result.efforts_note}")
        # 只说明上游没有拒绝带图片的请求，不说明上游读到了图片（设计 0.5 1.3）
        if result.image is None:
            emit("  带图片的请求：未检验")
        else:
            emit(f"  上游{'' if result.image else '不'}接受带图片的请求")
        if result.suggestion:
            emit("  可以写入 claudex.toml 的取值：")
            for line in result.suggestion:
                emit(f"    {line}")
    return 0


def _completion(args: list[str]) -> int:
    if args != ["bash"]:
        raise UsageError("用法：claudex completion bash")
    sys.stdout.write(completion_script())
    return 0


def completion_script() -> str:
    """为 Bash 生成与命令分发一致的候选，复用本次运行的 Python 环境。"""
    template = resources.files("claudex") / "templates" / "completion.bash"
    return (
        template.read_text(encoding="utf-8")
        .replace("@COMMANDS@", " ".join(COMMANDS))
        .replace("@OPTIONS@", " ".join(LAUNCH_OPTIONS))
        .replace("@TIERS@", " ".join(TIERS))
        .replace("@TIER_OPTIONS@", " | ".join(f"--{tier}" for tier in TIERS))
        .replace("@PYTHON@", shlex.quote(sys.executable))
    )


def _version(args: list[str]) -> int:
    _only_flags(args)
    emit(f"claudex {__version__}")
    return 0


def _help(args: list[str]) -> int:
    _only_flags(args)
    emit("用法：")
    emit("  claudex [启动选项] [-- <交给 claude 的参数>]")
    emit("  claudex <命令> [参数]")
    emit("  models、probe、login、key set 和 profile reset 可在位置值前写 --")
    emit("  例如 claudex profile reset -- --all 只重置名为 --all 的 profile")
    emit("")
    emit("启动选项：")
    emit("  --profile <名>   本次启动使用指定的 profile；省略时使用默认的 profile")
    emit(
        "  --model <级别名或模型引用>   主模型采用本次该级别上的模型，"
        "或者采用所给的模型"
    )
    emit("  --fable|--opus|--sonnet|--haiku <模型引用>   将该级别替换为所给的模型")
    emit("  --all <模型引用>   四个级别与主模型均采用所给的模型")
    emit("  --fast   对 Codex 来源的请求使用 Fast")
    emit("")
    emit("命令：")
    for name, command in COMMANDS.items():
        emit(f"  {name:<12}{command.summary}")
    return 0


COMMANDS: dict[str, Command] = {
    "init": Command(_init, "建立配置与数据目录，生成两枚 key 与初始配置"),
    "models": Command(
        _models,
        "models [来源名] [--profile <名>] [--upstream] [--refresh] [--json]："
        "列出各来源的模型、profile 的位置与 menu、记住的主模型、推理档位的换算"
        "与智能指数",
    ),
    "profile": Command(_profile, "profile reset <名>|--all：删除 profile 记住的主模型"),
    "doctor": Command(_doctor, "doctor [--fix] [--json]：分节的诊断与修复"),
    "quota": Command(_quota, "quota [--refresh] [--json]：订阅额度与余额"),
    "probe": Command(_probe, "probe <模型引用>…：探测模型的能力"),
    "key": Command(_key, "key set <来源名>：从标准输入读入通用来源的 key"),
    "login": Command(_login, "login <来源名>：订阅来源的登录"),
    "gateway": Command(
        _gateway, "gateway start|stop|restart|status|install [版本]：管理与安装网关"
    ),
    "completion": Command(_completion, "completion bash：输出 bash 的补全脚本"),
    "version": Command(_version, "显示版本"),
    "help": Command(_help, "显示用法"),
}


def main(argv: Sequence[str] | None = None) -> int:
    """claudex 的入口，返回退出码：0 成功，1 失败，2 用法错误。"""
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        if not args:
            return _launch([])
        first = args[0]
        if first in HELP_ALIASES:
            return _help(args[1:])
        if first in VERSION_ALIASES:
            return _version(args[1:])
        if first in COMMANDS:
            return COMMANDS[first].handler(args[1:])
        if first == "--" or first in LAUNCH_OPTIONS:
            return _launch(args)
        close = difflib.get_close_matches(first, list(COMMANDS), n=3)
        similar = f"；相近的命令：{'、'.join(close)}" if close else ""
        raise UsageError(f"无法识别的命令或选项 {first}{similar}", LAUNCH_HINT)
    except ClaudexError as error:
        return report(error)


if __name__ == "__main__":
    sys.exit(main())
