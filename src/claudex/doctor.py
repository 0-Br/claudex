"""分节的诊断与修复：`claudex doctor [--fix] [--json]`（设计 §9）。

检查分七节进行，每一节是一个函数，在入口处各自包住异常，一节出错不影响其余各节。
每条结果有级别：`ok` 正常、`warn` 提醒、`fail` 问题、`info` 说明；问题与提醒带解决
的办法。网关没有运行时，依赖网关的各项标为说明，不算问题。

`--fix` 只修下面几类确定的问题：收紧文件与目录的权限；删去残留的进程记录；重新
生成与输入不一致的网关配置；刷新缓存；重建视图目录里缺失或指错的链接；删去 0.1
留下的状态文件。`--fix` 不动 claudex 一侧的设置差异，不搬动视图目录里不是链接的
条目。使用者的 Claude 配置只读取，不修改；对其中的设置只写键的路径，不写取值。
"""

import shlex
import shutil
import stat
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from claudex import keys, launch, lineup, paths, profiles, view
from claudex.config import (
    GENERIC_TYPES,
    SUBSCRIPTION_TYPES,
    TIERS,
    Config,
    load_claude_extra,
    load_config,
    load_gateway_extra,
    parse_ref,
)
from claudex.gateway import process, render
from claudex.gateway.client import GatewayClient
from claudex.output import ClaudexError, GatewayError, LaunchError, Level

CONFIG_VERSION_MAJOR = "8"
VERSION_TIMEOUT = 10.0
FILE_MODE = 0o600
DIR_MODE = 0o700
MIN_COMPACT_WINDOW = launch.MIN_COMPACT_WINDOW
# 0.1 留在状态目录里的文件与目录
LEGACY_STATE = (
    "catalog.json",
    "quota.json",
    "refresh.json",
    "refresh.lock",
    "gateway-release.json",
    "gateway-start.lock",
    "gateway-bootstrap.log",
    "upgrade.lock",
    "rollouts",
)
LEGACY_CONFIG = ("gateway.base.yaml", "settings.base.json")
STRANDED_TEXT = {
    "file_exists": "主配置里已有同名的文件",
    # 并入途中出错时，已搬入的部分留在主配置里（设计 §12）
    "dir_conflict": "目录里有并不进主配置的内容；可能已有一部分并进了您的 Claude 配置",
    "cross_device": "与主配置不在同一个文件系统上",
    "link_failed": "建链接时原处又出现了同名的条目",
}
# 设置改动的种类在输出里的写法
CHANGE_KIND_TEXT: dict[view.ChangeKind, str] = {
    "set": "新增",
    "delete": "删去",
    "replace": "改动",
    "add_items": "列表新增元素",
    "remove_items": "列表删去元素",
}
LOGIN_FILES = (".credentials.json",)
PROJECT_KEYS = ("availableModels", "modelOverrides")


@dataclass(frozen=True)
class Finding:
    """一条诊断结果。"""

    section: str
    level: Level
    message: str
    fix: str | None = None


@dataclass
class _Context:
    """各节共用的状态：配置、是否修复、网关的现状与清单。"""

    config_path: Path
    fix: bool
    config: Config | None = None
    status: process.Status | None = None
    client: GatewayClient | None = None
    found: lineup.Lineup | None = None
    findings: list[Finding] = field(default_factory=list)


def _add(
    ctx: _Context, section: str, level: Level, message: str, fix: str | None = None
) -> None:
    ctx.findings.append(Finding(section, level, message, fix))


# -----------------------------------------------------------------------------
# 配置


def _legacy_state() -> list[Path]:
    state = paths.state_dir()
    found = [state / name for name in LEGACY_STATE if (state / name).exists()]
    sessions = paths.sessions_dir()
    if sessions.is_dir():
        for profile in sorted(sessions.glob("*.profile.json")):
            found.append(profile)
            stem = profile.name.removesuffix(".profile.json")
            companion = sessions / f"{stem}.settings.json"
            if companion.exists():
                found.append(companion)
    return found


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _section_config(ctx: _Context) -> None:
    section = "配置"
    try:
        ctx.config = load_config(ctx.config_path)
        _add(ctx, section, "ok", f"{ctx.config_path} 能解析")
    except ClaudexError as error:
        _add(ctx, section, "fail", error.message, error.fix)
    for loader, name in (
        (load_gateway_extra, "gateway.extra.yaml"),
        (load_claude_extra, "claude.extra.json"),
    ):
        try:
            loader()
            _add(ctx, section, "ok", f"{name} 能解析（不存在时按空处理）")
        except ClaudexError as error:
            _add(ctx, section, "fail", error.message, error.fix)
    legacy = _legacy_state()
    if legacy:
        names = "、".join(path.name for path in legacy)
        if ctx.fix:
            for path in legacy:
                _remove(path)
            _add(ctx, section, "ok", f"已删去 0.1 留下的状态文件：{names}")
        else:
            _add(
                ctx,
                section,
                "warn",
                f"0.1 留下的状态文件：{names}",
                "运行 claudex doctor --fix 删去",
            )
    for name in LEGACY_CONFIG:
        path = paths.config_dir() / name
        if path.exists():
            _add(
                ctx,
                section,
                "warn",
                f"0.1 的片段 {path} 在 0.2 里不读取",
                "改名为 gateway.extra.yaml（v8 布局）或 claude.extra.json 并改写，"
                "删去其中 Fast 的规则；不需要时删去它",
            )


# -----------------------------------------------------------------------------
# key 与登录


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _check_mode(
    ctx: _Context, section: str, path: Path, mode: int, level: Level
) -> None:
    if not path.exists() or path.is_symlink() or _mode(path) == mode:
        return
    if ctx.fix:
        path.chmod(mode)
        _add(ctx, section, "ok", f"已把 {path} 的权限收紧到 {mode:04o}")
    else:
        _add(
            ctx,
            section,
            level,
            f"{path} 的权限是 {_mode(path):04o}，应当是 {mode:04o}",
            "运行 claudex doctor --fix 收紧",
        )


def _default_sources(config: Config) -> set[str]:
    """各 profile 五个位置的模型所在的来源：key 有问题时选中这个 profile 的启动中止。"""
    result: set[str] = set()
    for profile in config.profiles.values():
        refs = (profile.main, *profile.tiers.values())
        result.update(parse_ref(ref)[0] for ref in refs)
    return result


def _used_sources(config: Config) -> set[str]:
    """全部 profile 的五个位置与 `menu` 所在来源的并集，只用于报告。"""
    result: set[str] = set()
    for profile in config.profiles.values():
        result.update(
            parse_ref(item)[0] if "/" in item else item for item in profile.menu
        )
    return result | _default_sources(config)


def _section_keys(ctx: _Context) -> None:
    section = "key 与登录"
    for directory in (
        paths.config_dir(),
        paths.data_dir(),
        paths.auth_dir(),
        paths.keys_dir(),
        paths.state_dir(),
        paths.cache_dir(),
    ):
        _check_mode(ctx, section, directory, DIR_MODE, "warn")
    # 生成的网关配置里写着本机的两枚 key 与上游的 key
    for path in (
        paths.client_key_file(),
        paths.management_key_file(),
        paths.gateway_config_file(),
    ):
        _check_mode(ctx, section, path, FILE_MODE, "fail")
    for reader, name in (
        (keys.read_client_key, "下游 key"),
        (keys.read_management_key, "管理密钥"),
    ):
        try:
            reader()
            _add(ctx, section, "ok", f"{name}正常")
        except ClaudexError as error:
            _add(ctx, section, "fail", error.message, error.fix)
    config = ctx.config
    if config is None:
        _add(ctx, section, "info", "配置读不到，没有检查来源的 key 与登录")
        return
    defaults = _default_sources(config)
    used = _used_sources(config)
    files = _credential_list(ctx, section)
    for source in config.sources.values():
        if source.type in GENERIC_TYPES:
            # key 不可用的来源都不写进网关配置；某个 profile 的五个位置用到这个来源
            # 时，选中那个 profile 的启动中止，记 fail
            level: Level = "fail" if source.name in defaults else "warn"
            if source.name in defaults:
                usage = "，某个 profile 的位置用到它，选中那个 profile 的启动会中止"
            elif source.name in used:
                usage = "，只有 profile 的 menu 用到它，它不写进网关配置"
            else:
                usage = "，没有 profile 用到它，它不写进网关配置"
            path = paths.source_key_file(source.name)
            _check_mode(ctx, section, path, FILE_MODE, level)
            try:
                key = keys.read_source_key(source.name)
            except ClaudexError as error:
                _add(ctx, section, level, error.message + "；" + usage[1:], error.fix)
                continue
            if key is None:
                _add(
                    ctx,
                    section,
                    level,
                    f"来源 {source.name} 没有 key 文件{usage}",
                    f"运行 claudex key set {source.name}",
                )
            else:
                _add(ctx, section, "ok", f"来源 {source.name} 的 key 正常")
        elif source.type in SUBSCRIPTION_TYPES:
            _check_credential(ctx, section, source.name, source.type, files)
    _check_stray_keys(ctx, section, config)
    _check_unowned_credentials(ctx, section, config, files)


def _credential_list(ctx: _Context, section: str) -> list[dict[str, object]] | None:
    """经网关的管理接口取凭据清单；网关没有运行或者取不到时为 None。"""
    if ctx.client is None:
        return None
    try:
        return ctx.client.credentials()
    except GatewayError as error:
        _add(ctx, section, "warn", f"取不到网关的凭据清单：{error.message}")
        return None


def _check_stray_keys(ctx: _Context, section: str, config: Config) -> None:
    """配置目录里没有对应通用来源的 key 文件（设计 1.7）。只报告，不删除。"""
    directory = paths.keys_dir()
    if not directory.is_dir():
        return
    generic = {s.name for s in config.sources.values() if s.type in GENERIC_TYPES}
    for path in sorted(directory.glob("*.key")):
        if path.is_file() and path.stem not in generic:
            _add(
                ctx,
                section,
                "warn",
                f"key 文件 {path.name} 没有对应的通用来源",
                f"配置里没有名为 {path.stem} 的通用来源；不再需要时删去 {path}",
            )


def _check_unowned_credentials(
    ctx: _Context,
    section: str,
    config: Config,
    files: list[dict[str, object]] | None,
) -> None:
    """网关里没有对应类型订阅来源的凭据，按类型报出份数（设计 1.7）。只报告，不删除。

    凭据清单里的账户属于个人信息，不写进输出。
    """
    if ctx.client is None:
        _add(ctx, section, "info", "网关没有运行，没有核对无主的凭据")
        return
    if files is None:
        return
    configured = {
        s.type for s in config.sources.values() if s.type in SUBSCRIPTION_TYPES
    }
    counts: dict[str, int] = {}
    for entry in files:
        provider = entry.get("provider")
        if isinstance(provider, str) and provider not in configured:
            counts[provider] = counts.get(provider, 0) + 1
    for provider, count in counts.items():
        _add(
            ctx,
            section,
            "warn",
            f"网关里有 {count} 份 {provider} 类的凭据，配置里没有对应这一类的订阅来源",
            "需要时在配置里加上这一类的订阅来源；不再需要时到网关的认证目录里删去"
            "这些凭据，claudex 不替您删除",
        )


def _check_credential(
    ctx: _Context,
    section: str,
    name: str,
    source_type: str,
    files: list[dict[str, object]] | None,
) -> None:
    if ctx.client is None:
        _add(ctx, section, "info", f"网关没有运行，没有核对来源 {name} 的凭据")
        return
    if files is None:
        return
    if any(entry.get("provider") == source_type for entry in files):
        _add(ctx, section, "ok", f"来源 {name} 有凭据")
    else:
        _add(
            ctx,
            section,
            "warn",
            f"来源 {name} 在网关里没有凭据",
            f"运行 claudex login {name}",
        )


# -----------------------------------------------------------------------------
# 网关


def _prepare_gateway(ctx: _Context) -> None:
    """取得网关的现状与客户端；网关不健康时客户端为 None。"""
    if ctx.config is None:
        return
    ctx.status = process.status(ctx.config)
    if ctx.status.healthy:
        try:
            ctx.client = GatewayClient(
                ctx.config.port, keys.read_client_key(), keys.read_management_key()
            )
        except ClaudexError:
            ctx.client = None


def _section_gateway(ctx: _Context) -> None:
    section = "网关"
    config, status = ctx.config, ctx.status
    if config is None or status is None:
        _add(ctx, section, "info", "配置读不到，没有检查网关")
        return
    if status.binary is None:
        _add(
            ctx,
            section,
            "fail",
            f"网关的二进制 {paths.gateway_link()} 不存在",
            "运行 claudex gateway install",
        )
    else:
        _add(
            ctx,
            section,
            "ok",
            f"网关的二进制：{status.binary}，已安装的版本 "
            f"{status.installed_version or '未知'}",
        )
        installed = status.installed_version
        if installed is not None and installed.split(".")[0] != CONFIG_VERSION_MAJOR:
            _add(
                ctx,
                section,
                "warn",
                f"已安装的网关 {installed} 不是 v8，claudex 按 v8 的布局生成配置",
                "运行 claudex gateway install 安装 v8 的版本",
            )
    running = status.running_version
    if running is not None and running != status.installed_version:
        _add(
            ctx,
            section,
            "warn",
            f"运行中的网关是 {running}，已安装的是 "
            f"{status.installed_version or '未知'}",
            "运行 claudex gateway restart 换成已安装的版本；"
            "这会切断正在经网关工作的会话",
        )
    record = paths.gateway_pid_file()
    if record.exists() and status.pid is None:
        if ctx.fix:
            record.unlink(missing_ok=True)
            _add(ctx, section, "ok", "已删去残留的进程记录")
        else:
            _add(
                ctx,
                section,
                "warn",
                f"进程记录 {record} 指向的进程已经不是网关",
                "运行 claudex doctor --fix 删去",
            )
    if status.healthy:
        pid = f"进程 {status.pid}，" if status.pid is not None else ""
        _add(ctx, section, "ok", f"网关在运行：{pid}端口 {status.port}，健康检查通过")
    elif status.running:
        _add(
            ctx,
            section,
            "fail",
            f"网关的进程在，但端口 {status.port} 的健康检查没有通过",
            "运行 claudex gateway restart",
        )
    else:
        _add(
            ctx,
            section,
            "info",
            f"网关没有运行（端口 {status.port}）；依赖网关的各项只作说明",
        )
    # 不带 --fix 时不在线取 OpenRouter 目录，也不改写缓存
    metadata = lineup.static_metadata(config, refresh=ctx.fix, readonly=not ctx.fix)
    if render.is_current(config, metadata):
        _add(ctx, section, "ok", "生成的配置与输入一致")
    elif ctx.fix:
        render.sync(config, metadata)
        _add(ctx, section, "ok", "已重新生成网关配置")
    else:
        _add(
            ctx,
            section,
            "warn",
            "生成的配置与输入不一致",
            "运行 claudex doctor --fix 重新生成，或者启动一次 claudex",
        )


# -----------------------------------------------------------------------------
# 模型与 profile


def _section_models(ctx: _Context) -> None:
    section = "模型"
    config = ctx.config
    if config is None:
        _add(ctx, section, "info", "配置读不到，没有检查模型")
        return
    found = lineup.build_lineup(
        config, ctx.client, refresh=ctx.fix, readonly=not ctx.fix
    )
    ctx.found = found
    if ctx.client is None:
        _add(ctx, section, "info", "网关没有运行，清单只取自缓存，没有与网关核对")
    layer = {"live": "在线", "cache": "缓存", "none": "没有数据"}
    for name, origin in found.origins.items():
        _add(ctx, section, "info", f"来源 {name} 的数据出自{layer[origin]}")
    for ref in found.missing:
        _add(
            ctx,
            section,
            "warn",
            f"{ref} 不在网关的清单里",
            "核对模型 id，或者运行 claudex models <来源名> --upstream",
        )
    for ref in config.models:
        if found.get(ref) is None:
            _add(
                ctx,
                section,
                "warn",
                f"[models] 里的引用 {ref} 不在清单里",
                "核对引用，或者删去这一节",
            )
    for model in found.models:
        missing: list[str] = []
        if model.context is None:
            missing.append("上下文长度")
        if model.source_type == "openrouter" and model.price is None:
            missing.append("计价条目")
        if missing:
            _add(ctx, section, "info", f"{model.ref} 缺少：{'、'.join(missing)}")
        if model.efforts is None:
            _add(
                ctx,
                section,
                "info",
                f"{model.ref} 的推理档位未核实，档位原样发给上游",
                f"运行 claudex probe {model.ref}，把结果写进 [models]",
            )
        if model.context is not None:
            window = min(
                int(model.context * config.compact_factor), launch.MAX_COMPACT_WINDOW
            )
            if window < MIN_COMPACT_WINDOW:
                _add(
                    ctx,
                    section,
                    "info",
                    f"{model.ref} 的压缩窗口 {window} 小于 100000，启动设置里没有写",
                )


def _check_profile(
    ctx: _Context,
    config: Config,
    found: lineup.Lineup,
    name: str,
    remembered: profiles.Remembered | None,
) -> None:
    """列出一个 profile 的五个位置与 `menu`，核对它们在不在清单里（设计 1.7）。"""
    section = "profile"
    profile = config.profiles[name]
    _check_slots(ctx, config, found, name)
    if profile.menu:
        _add(ctx, section, "info", f"profile {name} 的 menu：{'、'.join(profile.menu)}")
    for item in profile.menu:
        if "/" not in item or found.get(item) is not None:
            continue
        if ctx.client is None:
            _add(
                ctx,
                section,
                "info",
                f"profile {name} 的 menu 里的 {item} 不在缓存的清单里；"
                "网关没有运行，没有核对",
            )
        else:
            _add(
                ctx,
                section,
                "warn",
                f"profile {name} 的 menu 里的 {item} 不在清单里，/model 里不列出它",
                "改正 menu，或者运行 claudex models 查看清单",
            )
    if remembered is not None:
        stale = (
            "；配置里的 main 已经改过，下一次以这个 profile 启动、不带 --model 与"
            " --all 时删去这条记录"
            if remembered.main != profile.main
            else ""
        )
        _add(
            ctx,
            section,
            "info",
            f"profile {name} 记住的主模型：{remembered.model}{stale}",
            f"要回到 main，运行 claudex profile reset {name}",
        )


def _check_slots(
    ctx: _Context, config: Config, found: lineup.Lineup, name: str
) -> None:
    """核对一个 profile 的主模型与四个级别在不在清单里。"""
    section = "profile"
    profile = config.profiles[name]
    option = "" if name == config.default_profile else f"--profile {name} "
    slots = [("主模型", "--model", profile.main)]
    slots.extend((f"{tier} 级", f"--{tier}", profile.tiers[tier]) for tier in TIERS)
    for label, flag, ref in slots:
        if found.get(ref) is not None:
            _add(ctx, section, "ok", f"profile {name} 的{label}：{ref}")
        elif ctx.client is None:
            _add(
                ctx,
                section,
                "info",
                f"profile {name} 的{label} {ref} 不在缓存的清单里；"
                "网关没有运行，没有核对",
            )
        else:
            _add(
                ctx,
                section,
                "fail",
                f"profile {name} 的{label} {ref} 不在清单里",
                f"改正配置，或者临时替换：claudex {option}{flag} <模型引用>",
            )


def _section_profiles(ctx: _Context) -> None:
    section = "profile"
    config, found = ctx.config, ctx.found
    if config is None or found is None:
        _add(ctx, section, "info", "配置或清单取不到，没有检查 profile")
        return
    _add(ctx, section, "info", f"默认的 profile 是 {config.default_profile}")
    try:
        records = profiles.read()
    except ClaudexError as error:
        _add(ctx, section, "fail", error.message, error.fix)
        records = {}
    for name in config.profiles:
        _check_profile(ctx, config, found, name, records.get(name))
    for orphan in (name for name in records if name not in config.profiles):
        _add(
            ctx,
            section,
            "warn",
            f"配置里已经没有 profile {orphan}，{paths.profiles_file().name} 里留有它"
            f"记住的主模型 {records[orphan].model}",
            f"运行 claudex profile reset {orphan}",
        )


# -----------------------------------------------------------------------------
# Claude Code


def _section_claude(ctx: _Context) -> None:
    section = "Claude Code"
    try:
        claude = launch.claude_binary()
    except ClaudexError as error:
        _add(ctx, section, "fail", error.message, error.fix)
    else:
        version = "未知"
        try:
            result = subprocess.run(
                [str(claude), "--version"],
                capture_output=True,
                text=True,
                timeout=VERSION_TIMEOUT,
                check=False,
            )
            version = (
                result.stdout.strip().splitlines()[0]
                if result.stdout.strip()
                else "未知"
            )
        except (OSError, subprocess.TimeoutExpired):
            version = "未知"
        _add(ctx, section, "ok", f"claude：{claude}，版本 {version}")
    if ctx.config is None:
        return
    if ctx.config.renderer is None:
        # 渲染器要从主设置里取；主设置读不了时照报错自带的办法报告，不当作没有渲染器
        try:
            view.main_settings()
        except LaunchError as error:
            _add(ctx, section, "fail", error.message, error.fix)
            return
    renderer = launch.resolve_renderer(ctx.config)
    if renderer is None:
        _add(ctx, section, "info", "没有状态栏的渲染器，状态栏用 claudex 内置的一行")
        return
    try:
        program = shlex.split(renderer)[0]
    except (ValueError, IndexError):
        program = ""
    runnable = shutil.which(program) is not None if program else False
    if runnable:
        _add(ctx, section, "ok", "状态栏的渲染器能运行")
    else:
        _add(
            ctx,
            section,
            "warn",
            "状态栏的渲染器的程序找不到",
            "核对 [statusline] renderer 或者您的用户设置里 statusLine.command",
        )


# -----------------------------------------------------------------------------
# 视图


def _gateway_ids(found: lineup.Lineup | None) -> set[str]:
    return {model.gateway_id for model in found.models} if found is not None else set()


def _section_view(ctx: _Context) -> None:
    section = "视图"
    # 主配置目录不存在、主设置不能解析这类使用者的配置问题，照报错自带的办法报告
    try:
        state = view.inspect()
        current = view.view_dir()
    except LaunchError as error:
        _add(ctx, section, "fail", error.message, error.fix)
        return
    for name in view.OWN_FILES:
        _check_mode(ctx, section, current / name, FILE_MODE, "warn")
    if state.broken:
        names = "、".join(state.broken)
        if ctx.fix:
            rebuilt = view.repair()
            _add(
                ctx,
                section,
                "ok",
                f"已重建视图目录里的链接：{'、'.join(rebuilt) or '没有'}",
            )
        else:
            _add(
                ctx,
                section,
                "warn",
                f"视图目录里缺失或指错的链接：{names}",
                "运行 claudex doctor --fix 重建",
            )
    else:
        _add(ctx, section, "ok", "视图目录里的链接都指向您的 Claude 配置")
    main = view.main_claude_dir()
    for item in state.stranded:
        handling = (
            f"比较 {current / item.name} 与 {main / item.name} 两份，"
            f"把要留的内容放进后者，再删去 {current / item.name}，"
            "下一次启动重新建起链接"
        )
        if item.name in LOGIN_FILES:
            handling += "；这是登录凭据，以能够登录的一份为准"
        _add(
            ctx,
            section,
            "warn",
            f"{item.name} 没能并进您的 Claude 配置：{STRANDED_TEXT[item.reason]}",
            handling,
        )
    for change in state.changes:
        _add(
            ctx,
            section,
            "info",
            "claudex 一侧的设置相对上一次的底稿有改动："
            f"{'.'.join(change.path)}（{CHANGE_KIND_TEXT[change.kind]}）",
        )
    if state.changes:
        _add(
            ctx,
            section,
            "info",
            "这些改动只在 claudex 的会话里生效",
            f"要放弃它们，删去 {current / view.SETTINGS_NAME}，"
            "下一次启动照您的用户设置重新写出",
        )
    root = paths.views_root()
    if root.is_dir():
        for item in sorted(root.iterdir()):
            if item.is_dir() and item != current:
                _add(
                    ctx,
                    section,
                    "info",
                    f"{item.name} 是另一份主配置的视图目录（{item}）",
                )
    try:
        settings = view.main_settings()
    except LaunchError as error:
        _add(ctx, section, "fail", error.message, error.fix)
        return
    model = settings.get("model")
    if (
        isinstance(model, str)
        and model not in TIERS
        and model in _gateway_ids(ctx.found)
    ):
        _add(
            ctx,
            section,
            "warn",
            "您的用户设置里的 model 是网关里的模型 id，普通会话会拿它去请求官方的后端",
            f"在 {main / 'settings.json'} 里改回",
        )
    present = [key for key in PROJECT_KEYS if key in settings]
    env = settings.get("env")
    if isinstance(env, dict):
        present.extend(f"env.{key}" for key in env if str(key).startswith("ANTHROPIC_"))
    if present:
        _add(
            ctx,
            section,
            "warn",
            f"您的用户设置里有 {'、'.join(present)}；"
            "从主目录启动时它们会作为项目设置生效",
            f"需要时在 {main / 'settings.json'} 里删去",
        )


# -----------------------------------------------------------------------------
# 入口


_SECTIONS: tuple[tuple[str, Callable[[_Context], None]], ...] = (
    ("配置", _section_config),
    ("key 与登录", _section_keys),
    ("网关", _section_gateway),
    ("模型", _section_models),
    ("profile", _section_profiles),
    ("Claude Code", _section_claude),
    ("视图", _section_view),
)


def run(config_path: Path, *, fix: bool) -> list[Finding]:
    """运行全部各节，返回结果。

    参数
    ----------
    config_path : Path
        `claudex.toml` 的路径。
    fix : bool
        为真时修复设计 §9 列出的几类确定的问题。
    """
    ctx = _Context(config_path, fix)
    for name, check in _SECTIONS:
        count = len(ctx.findings)
        try:
            if name == "key 与登录":
                _prepare_gateway(ctx)
            check(ctx)
        except Exception as error:  # noqa: BLE001  一节出错不影响其余各节
            _add(
                ctx,
                name,
                "fail",
                f"这一节出错：{type(error).__name__}：{error}",
                "把这条输出报告给维护者",
            )
        if len(ctx.findings) == count:
            _add(ctx, name, "info", "没有可报告的内容")
    return ctx.findings
