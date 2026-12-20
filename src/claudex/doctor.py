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

from claudex import keys, launch, lineup, paths, profiles, quota, view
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
    "file_exists": "您的 Claude 配置里已有同名的文件",
    # 并入途中出错时，已搬入的部分留在主配置里（设计 §12）
    "dir_conflict": ("目录中有未能并入您的 Claude 配置的内容；其中一部分可能已经并入"),
    "cross_device": "与您的 Claude 配置不在同一个文件系统上",
    "link_failed": "建立链接时原位置又出现了同名的条目",
}
# 设置改动的种类在输出里的写法
CHANGE_KIND_TEXT: dict[view.ChangeKind, str] = {
    "set": "新增",
    "delete": "删除",
    "replace": "改动",
    "add_items": "列表新增元素",
    "remove_items": "列表删除元素",
}
# 取不到输入上限、原因是这一次的数据源缺席时的说明（设计 0.5 1.1 第 9 条）
ABSENT_TEXT = "未取得数据，未核对输入上限"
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
    deadline: float | None = None
    credentials: list[dict[str, object]] | None = None
    credential_error: GatewayError | None = None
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
            _add(ctx, section, "ok", f"已删除 0.1 遗留的状态文件：{names}")
        else:
            _add(
                ctx,
                section,
                "warn",
                f"0.1 遗留的状态文件：{names}",
                "运行 claudex doctor --fix 删除",
            )
    for name in LEGACY_CONFIG:
        path = paths.config_dir() / name
        if path.exists():
            _add(
                ctx,
                section,
                "warn",
                f"0.1 的片段 {path} 自 0.2 起不再读取",
                "改名为 gateway.extra.yaml（v8 布局）或 claude.extra.json 并改写，"
                "删除其中 Fast 的规则；如不再需要，删除这个文件",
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
        _add(ctx, section, "ok", f"已将 {path} 的权限收紧到 {mode:04o}")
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
    for reader, label in (
        (keys.read_client_key, "下游 key 正常"),
        (keys.read_management_key, "管理 key 正常"),
    ):
        try:
            reader()
            _add(ctx, section, "ok", label)
        except ClaudexError as error:
            _add(ctx, section, "fail", error.message, error.fix)
    config = ctx.config
    if config is None:
        _add(ctx, section, "info", "无法读取配置，已跳过来源 key 与登录的检查")
        return
    defaults = _default_sources(config)
    used = _used_sources(config)
    for source in config.sources.values():
        if source.type in GENERIC_TYPES:
            # key 不可用的来源都不写入网关配置；某个 profile 的五个位置用到这个来源
            # 时，选中那个 profile 的启动中止，记 fail
            level: Level = "fail" if source.name in defaults else "warn"
            if source.name in defaults:
                usage = "；被某个 profile 的五个位置使用，以该 profile 启动时会中止"
            elif source.name in used:
                usage = "；仅被 profile 的 menu 使用，不写入网关配置"
            else:
                usage = "；未被任何 profile 使用，不写入网关配置"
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
                    f"运行 claudex key set {launch.positional_arg(source.name)}",
                )
            else:
                _add(ctx, section, "ok", f"来源 {source.name} 的 key 正常")
    _check_stray_keys(ctx, section, config)


def _section_credentials(ctx: _Context) -> None:
    """凭据与模型数据来自同一轮，只在凭据所属的一节报告凭据问题。"""
    section = "key 与登录"
    config = ctx.config
    if config is None:
        return
    if ctx.credential_error is not None:
        _add(
            ctx,
            section,
            "warn",
            f"无法取得网关的凭据清单：{ctx.credential_error.message}",
        )
    for source in config.sources.values():
        if source.type in SUBSCRIPTION_TYPES:
            _check_credential(
                ctx, section, config, source.name, source.type, ctx.credentials
            )
    _check_unowned_credentials(ctx, section, config, ctx.credentials)


def _read_credentials(ctx: _Context) -> None:
    """保存本轮凭据查询的三种结果：无客户端、请求失败或成功（可以为空）。"""
    if ctx.client is not None and ctx.credential_error is None:
        try:
            ctx.credentials = ctx.client.credentials()
        except GatewayError as error:
            ctx.credentials = None
            ctx.credential_error = error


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
                f"配置里没有名为 {path.stem} 的通用来源；如不再需要，删除 {path}",
            )


def _check_unowned_credentials(
    ctx: _Context,
    section: str,
    config: Config,
    files: list[dict[str, object]] | None,
) -> None:
    """网关里没有对应类型订阅来源的凭据，按类型报出份数（设计 1.7）。只报告，不删除。

    凭据清单里的账户属于个人信息，不写入输出。
    """
    if ctx.client is None:
        _add(ctx, section, "info", "网关未运行，未核对无主的凭据")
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
            f"网关里有 {count} 份 {provider} 类的凭据，配置里没有这一类的订阅来源",
            "如需使用，在配置中加入这一类的订阅来源；如不再需要，到网关的认证目录中"
            "手动删除这些凭据",
        )


def _check_credential(
    ctx: _Context,
    section: str,
    config: Config,
    name: str,
    source_type: str,
    files: list[dict[str, object]] | None,
) -> None:
    """订阅来源的凭据：按来源汇总每份凭据的状态，判断取 `quota.credential_state`。"""
    if ctx.client is None:
        _add(ctx, section, "info", f"网关未运行，未核对来源 {name} 的凭据")
        return
    if files is None:
        return
    entries = [entry for entry in files if entry.get("provider") == source_type]
    if not entries:
        _add(
            ctx,
            section,
            "warn",
            f"来源 {name} 在网关里没有凭据",
            f"运行 claudex login {launch.positional_arg(name)}",
        )
        return
    usable = [entry for entry in entries if quota.credential_usable(entry)]
    # 有一份可用就算这个来源可用，其余停用或要重新登录的只记提醒；没有可用的时，
    # 停用与要重新登录的那一份记问题，与是否被五个位置用到无关（设计 0.5 1.4）。
    # 错误状态的那一份只记提醒
    bad: Level = "warn" if usable else "fail"
    for index, entry in enumerate(entries, start=1):
        label = f"来源 {name} 的凭据 {index}"
        state = quota.credential_state(entry)
        if state == "disabled":
            _report_disabled(ctx, section, name, label, entry, bad)
        elif state == "error":
            _add(
                ctx,
                section,
                "warn",
                f"{label} 处于错误状态",
                f"运行 claudex login {launch.positional_arg(name)} 重新登录；"
                "如仍失败，查看网关的日志",
            )
        elif state == "sign_in":
            _add(
                ctx,
                section,
                bad,
                f"{label} 需要重新登录：网关自动续期失败",
                f"运行 claudex login {launch.positional_arg(name)}",
            )
        elif state == "cooling":
            _add(
                ctx,
                section,
                "warn",
                f"{label} 在冷却中，暂时受限",
                "等待冷却结束；运行 claudex quota 查看额度",
            )
    if usable:
        _add(ctx, section, "ok", f"来源 {name} 有可用的凭据")
        _check_source_models(ctx, section, config, name, source_type)
        return
    states = {quota.credential_state(entry) for entry in entries}
    if states & {"disabled", "sign_in"}:
        # 已经有一份按停用或需要重新登录记为问题，不另出汇总一行
        return
    # 全部处于错误状态：被某个 profile 的五个位置用到记问题，否则记提醒
    used = name in _default_sources(config)
    usage = (
        "被某个 profile 的五个位置使用" if used else "未被任何 profile 的五个位置使用"
    )
    _add(
        ctx,
        section,
        "fail" if used else "warn",
        f"来源 {name} 没有可用的凭据：{len(entries)} 份都处于错误状态；{usage}",
        f"运行 claudex login {launch.positional_arg(name)} 重新登录",
    )


def _report_disabled(
    ctx: _Context,
    section: str,
    name: str,
    label: str,
    entry: dict[str, object],
    level: Level,
) -> None:
    """停用的凭据。申诉链接只说明它在哪里，链接本身不打印、不写入任何文件，因为
    它可能带有账户的标识。"""
    appeal = entry.get("tos_appeal_url")
    if isinstance(appeal, str) and appeal.strip():
        _add(
            ctx,
            section,
            level,
            f"{label} 已被网关停用：上游以违反服务条款为由停用"
            "这份凭据，申诉入口记录在网关的凭据记录中",
            "按网关凭据记录中的申诉入口提出申诉；或者改用另一个账户，运行 "
            f"claudex login {launch.positional_arg(name)}",
        )
        return
    _add(
        ctx,
        section,
        level,
        f"{label} 已被网关停用",
        f"运行 claudex login {launch.positional_arg(name)} 重新登录，"
        "或者在网关中重新启用这份凭据",
    )


def _check_source_models(
    ctx: _Context, section: str, config: Config, name: str, source_type: str
) -> None:
    """凭据可用而网关的清单里没有这个订阅来源的任何模型（设计 0.5 1.4 第 5 条）：
    被某个 profile 的五个位置用到记问题，否则记提醒。"""
    found = ctx.found
    if found is None or found.routable is None or source_type not in found.defined:
        _add(ctx, section, "warn", f"无法取得来源 {name} 的模型")
        return
    if found.defined[source_type] & found.routable:
        return
    level: Level = "fail" if name in _default_sources(config) else "warn"
    _add(
        ctx,
        section,
        level,
        f"来源 {name} 的凭据可用，但网关的清单里没有属于这个来源的模型",
        f"运行 claudex login {launch.positional_arg(name)} 重新登录；"
        "如仍失败，查看网关的日志",
    )


# -----------------------------------------------------------------------------
# 网关


def _prepare_gateway(ctx: _Context) -> None:
    """取得网关的现状与客户端；网关不健康时客户端为 None。"""
    if ctx.config is None:
        return
    ctx.status, ctx.deadline = process.query_status(ctx.config)
    if ctx.status.healthy:
        try:
            ctx.client = GatewayClient(
                ctx.config.port, keys.read_client_key(), keys.read_management_key()
            )
        except ClaudexError:
            ctx.client = None


def _check_untracked(ctx: _Context, port: int) -> None:
    """网关健康而没有进程记录：按 `process.find_untracked` 的判据区分两种情形
    （设计 0.5 1.2 第 4 条）。"""
    section = "网关"
    if process.find_untracked() is not None:
        _add(
            ctx,
            section,
            "warn",
            "网关正在运行，但没有进程记录",
            "运行 claudex gateway restart，claudex 会找到并重启这个网关；"
            "重启会中断正在经网关通信的会话",
        )
    else:
        _add(
            ctx,
            section,
            "fail",
            f"端口 {port} 上的网关不是 claudex 启动的",
            "结束这个网关的进程，再运行 claudex gateway start；或者在 claudex.toml 的 "
            "[gateway] 里改用另一个 port",
        )


def _gateway_config(config: Config, *, fix: bool) -> tuple[Finding, bool]:
    """核对配置，并在取网关状态前执行显式要求的同步。"""
    section = "网关"
    try:
        metadata = lineup.static_metadata(config, refresh=fix, readonly=not fix)
        if render.is_current(config, metadata):
            return Finding(section, "ok", "生成的配置与输入一致"), False
        if fix:
            synced = process.sync_config(config, metadata)
            return Finding(section, "ok", "已重新生成网关配置"), synced.rewritten
    except ClaudexError as error:
        return Finding(section, "fail", error.message, error.fix), False
    return (
        Finding(
            section,
            "warn",
            "生成的配置与输入不一致",
            "运行 claudex doctor --fix 重新生成，或者启动一次 claudex",
        ),
        False,
    )


def _section_gateway(ctx: _Context) -> None:
    section = "网关"
    if ctx.config is None:
        _add(ctx, section, "info", "无法读取配置，已跳过网关检查")
        return
    configuration, rewritten = _gateway_config(ctx.config, fix=ctx.fix)
    _prepare_gateway(ctx)
    status = ctx.status
    assert status is not None
    if rewritten and status.healthy and ctx.deadline is None:
        ctx.deadline = process.lineup_deadline(status.pid, rewritten=True)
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
            f"网关的二进制：{status.binary}，已安装的版本："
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
            f"运行中的网关是 {running}，已安装的版本："
            f"{status.installed_version or '未知'}",
            "运行 claudex gateway restart 切换到已安装的版本；"
            "重启会中断正在经网关通信的会话",
        )
    record = paths.gateway_pid_file()
    if record.exists() and status.pid is None:
        if ctx.fix:
            if process.remove_stale_record():
                _add(ctx, section, "ok", "已删除残留的进程记录")
            else:
                _add(ctx, section, "info", "检查期间进程记录已变化，未删除")
        else:
            _add(
                ctx,
                section,
                "warn",
                f"进程记录 {record} 指向的进程已不是网关",
                "运行 claudex doctor --fix 删除",
            )
    if status.healthy:
        pid = f"进程 {status.pid}，" if status.pid is not None else ""
        _add(ctx, section, "ok", f"网关正在运行：{pid}端口 {status.port}，健康检查通过")
        if status.pid is None:
            _check_untracked(ctx, status.port)
    elif status.running:
        _add(
            ctx,
            section,
            "fail",
            f"网关的进程仍在运行，但端口 {status.port} 的健康检查未通过",
            "运行 claudex gateway restart",
        )
    else:
        _add(
            ctx,
            section,
            "info",
            f"网关未运行（端口 {status.port}）；依赖网关的各项仅作说明",
        )
    ctx.findings.append(configuration)


# -----------------------------------------------------------------------------
# 模型与 profile


def _assess_models(
    ctx: _Context, config: Config, found: lineup.Lineup
) -> lineup.WaitDecision:
    """同时核对各 profile 的位置和本轮凭据可用的订阅通道。"""
    if found.credentials is None:
        _read_credentials(ctx)
    else:
        ctx.credentials = found.credentials.files
        ctx.credential_error = found.credentials.error
    refs = {
        ref
        for profile in config.profiles.values()
        for ref in (profile.main, *profile.tiers.values())
    }
    decision = lineup.assess_registration(config, found, refs)
    incomplete = set(decision.incomplete_channels)
    pending = decision.pending
    if found.routable is not None:
        required_sources = _default_sources(config)
        if ctx.credentials is not None:
            providers = {
                provider
                for entry in ctx.credentials
                if isinstance(provider := entry.get("provider"), str)
            }
            pending |= any(
                source.name in required_sources
                and source.type in SUBSCRIPTION_TYPES
                and source.type not in providers
                for source in config.sources.values()
            )
        usable = {
            entry.get("provider")
            for entry in ctx.credentials or []
            if isinstance(entry.get("provider"), str) and quota.credential_usable(entry)
        }
        for source in config.sources.values():
            if source.type not in SUBSCRIPTION_TYPES or source.type not in usable:
                continue
            defined = found.defined.get(source.type)
            if defined is None:
                continue
            if not defined:
                incomplete.add(source.type)
            if not defined & found.routable:
                pending = True
    return lineup.WaitDecision(pending, frozenset(incomplete))


def _section_models(ctx: _Context) -> None:
    section = "模型"
    config = ctx.config
    if config is None:
        _add(ctx, section, "info", "无法读取配置，已跳过模型检查")
        return
    pid = ctx.status.pid if ctx.status is not None else None
    try:
        with lineup.cold_route_scope(lambda: process.cold_route_proof(config, pid)):
            found = lineup.wait_for_lineup(
                config,
                ctx.client,
                deadline=ctx.deadline,
                refresh=ctx.fix,
                readonly=not ctx.fix,
                assess=lambda current: _assess_models(ctx, config, current),
            )
    except GatewayError:
        # 即使清单失败，仍单独报告此刻取得的凭据。
        _read_credentials(ctx)
        raise
    ctx.found = found
    if ctx.client is None:
        _add(ctx, section, "info", "网关未运行，候选模型取自配置和缓存，未与网关核对")
    # 数据来源一行按来源类型写；openai、anthropic 类来源没有外部数据，不写
    for name, origin in found.origins.items():
        text = lineup.origin_text(config.sources[name].type, origin)
        if text is not None:
            _add(ctx, section, "info", f"来源 {name} 的{text}")
    for ref in found.missing:
        _add(
            ctx,
            section,
            "warn",
            f"{ref} 不在网关的清单里",
            "核对模型 id，或者运行 claudex models <来源名> --upstream",
        )
    for ref in config.models:
        # 指向不可用模型的条目由下面不可用的那一行报出，不建议删去这一节
        if found.get(ref) is None and ref not in found.unusable:
            _add(
                ctx,
                section,
                "warn",
                f"[models] 里的引用 {ref} 不在清单里",
                "核对引用，或者删除这一节",
            )
    refs = {
        ref
        for profile in config.profiles.values()
        for ref in (profile.main, *profile.tiers.values())
    }
    refs.update(config.models)
    for source in config.sources.values():
        upstream_ids = (
            source.models
            if source.models is not None
            else found.defined.get(source.type, ())
        )
        refs.update(f"{source.name}/{upstream}" for upstream in upstream_ids)
    for ref in sorted(refs):
        if problem := found.source_problem(config, ref):
            _add(ctx, section, "warn", f"{ref}：{problem}", "核对网关来源配置与注册")
    _report_unusable(ctx, config, found)
    for model in (*found.models, *(item.model for item in found.unusable.values())):
        if model.behaves_as is not None:
            _add(
                ctx,
                section,
                "warn",
                f"{model.ref} 写了 behaves_as：Claude Code 按 {model.behaves_as} 计算"
                "窗口与预留，窗口可能小于 1M",
                "如需 1M 的窗口，删除 behaves_as",
            )
    for model in found.models:
        missing: list[str] = []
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
                f"运行 claudex probe {launch.positional_arg(model.ref)}，"
                "按明确的探测结果填写 [models]",
            )


def _slot_users(config: Config) -> dict[str, list[str]]:
    """各模型引用被哪些 profile 的哪个键用到（五个位置，不含 menu）。"""
    users: dict[str, list[str]] = {}
    for name, profile in config.profiles.items():
        slots = [("main", profile.main)]
        slots.extend((tier, profile.tiers[tier]) for tier in TIERS)
        for key, ref in slots:
            users.setdefault(ref, []).append(f"profile {name} 的 {key} 键")
    return users


def _report_unusable(ctx: _Context, config: Config, found: lineup.Lineup) -> None:
    """每个不可用的模型报一行（设计 1.1 第 9 条）：被五个位置用到记问题，只被
    `menu` 用到或者没有被用到记提醒。"""
    section = "模型"
    users = _slot_users(config)
    for ref, item in found.unusable.items():
        where = users.get(ref)
        text = f"{ref} 不可用：{lineup.unusable_text(item)}"
        if item.source_absent:
            # 这一次的数据源缺席：启动时多半取得到，只作说明，不建议写 context
            _add(ctx, section, "info", f"{ref} {ABSENT_TEXT}")
        elif where:
            _add(
                ctx,
                section,
                "fail",
                f"{text}；使用这个模型的位置：{'、'.join(where)}",
                f"{lineup.unusable_fix(ref)}，或者在这些位置改用另一个模型",
            )
        else:
            _add(
                ctx,
                section,
                "warn",
                f"{text}；未被任何 profile 的五个位置使用，不在 /model 中列出",
                f"{lineup.unusable_fix(ref)}，或者从配置中删除这个模型",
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
        unusable = found.unusable.get(item)
        if unusable is not None and unusable.source_absent:
            _add(
                ctx,
                section,
                "info",
                f"profile {name} 的 menu 中有 {item}，{ABSENT_TEXT}",
            )
        elif unusable is not None:
            _add(
                ctx,
                section,
                "warn",
                f"profile {name} 的 menu 里的 {item} 不可用："
                f"{lineup.unusable_text(unusable)}；不在 /model 中列出",
                f"{lineup.unusable_fix(item)}，或者改正 menu",
            )
        elif ctx.client is None:
            _add(
                ctx,
                section,
                "info",
                f"profile {name} 的 menu 中的 {item} 不在缓存的清单里；"
                "网关未运行，未核对",
            )
        else:
            _add(
                ctx,
                section,
                "warn",
                f"profile {name} 的 menu 里的 {item} 不在清单里；不在 /model 中列出",
                "改正 menu，或者运行 claudex models 查看清单",
            )
    if remembered is not None:
        stale = (
            "；配置里的 main 已修改，下次以这个 profile 启动且不带 --model 与"
            " --all 时将删除这条记录"
            if remembered.main != profile.main
            else ""
        )
        _add(
            ctx,
            section,
            "info",
            f"profile {name} 记住的主模型：{remembered.model}{stale}",
            f"如需回到 main，运行 claudex profile reset {launch.positional_arg(name)}",
        )


def _check_slots(
    ctx: _Context, config: Config, found: lineup.Lineup, name: str
) -> None:
    """核对一个 profile 的主模型与四个级别在不在清单里。"""
    section = "profile"
    profile = config.profiles[name]
    option = "" if name == config.default_profile else f"--profile {name} "
    # 标签带着“的”一起写：“的”与英文的级别名之间加空格，与“主模型”之间不加
    slots = [("的主模型", "--model", profile.main)]
    slots.extend(
        (f"的 {tier} 级别", f"--{tier}", profile.tiers[tier]) for tier in TIERS
    )
    for label, flag, ref in slots:
        unusable = found.unusable.get(ref)
        if problem := found.source_problem(config, ref):
            _add(
                ctx,
                section,
                "fail",
                f"profile {name} {label} {ref}：{problem}",
                "核对网关的来源配置与注册",
            )
        elif found.get(ref) is not None:
            _add(ctx, section, "ok", f"profile {name} {label}：{ref}")
        elif unusable is not None and unusable.source_absent:
            _add(ctx, section, "info", f"profile {name} {label} {ref}：{ABSENT_TEXT}")
        elif unusable is not None:
            _add(
                ctx,
                section,
                "fail",
                f"profile {name} {label} {ref} 不可用："
                f"{lineup.unusable_text(unusable)}",
                f"{lineup.unusable_fix(ref)}；或者改用另一个模型，临时替换："
                f"claudex {option}{flag} <模型引用>",
            )
        elif ctx.client is None:
            _add(
                ctx,
                section,
                "info",
                f"profile {name} {label} {ref} 不在缓存的清单里；网关未运行，未核对",
            )
        else:
            _add(
                ctx,
                section,
                "fail",
                f"profile {name} {label} {ref} 不在清单里",
                f"改正配置，或者临时替换：claudex {option}{flag} <模型引用>",
            )


def _section_profiles(ctx: _Context) -> None:
    section = "profile"
    config, found = ctx.config, ctx.found
    if config is None or found is None:
        _add(ctx, section, "info", "无法取得配置或清单，已跳过 profile 检查")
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
            f"配置里已没有 profile {orphan}，{paths.profiles_file().name} 中仍留有"
            f" profile {orphan} 记住的主模型 {records[orphan].model}",
            f"运行 claudex profile reset {launch.positional_arg(orphan)}",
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
        try:
            result = subprocess.run(
                [str(claude), "--version"],
                capture_output=True,
                text=True,
                timeout=VERSION_TIMEOUT,
                check=False,
            )
        except OSError:
            _add(ctx, section, "warn", f"claude：{claude}，无法执行版本查询")
        except subprocess.TimeoutExpired:
            _add(ctx, section, "warn", f"claude：{claude}，版本查询超时")
        else:
            if result.returncode:
                _add(
                    ctx,
                    section,
                    "warn",
                    f"claude：{claude}，版本查询以退出码 {result.returncode} 结束",
                )
            elif not result.stdout.strip():
                _add(ctx, section, "warn", f"claude：{claude}，版本查询没有输出")
            else:
                version = result.stdout.strip().splitlines()[0]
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
        _add(
            ctx, section, "info", "未配置状态栏的渲染器，状态栏使用 claudex 内置的一行"
        )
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
            "无法找到状态栏渲染器的程序",
            "核对 [statusline] renderer 或者您的用户设置里 statusLine.command",
        )


# -----------------------------------------------------------------------------
# 视图


def _gateway_ids(found: lineup.Lineup | None) -> set[str]:
    """清单里全部模型的网关 id，不可用的模型也算：它们同样是网关里的 id。"""
    if found is None:
        return set()
    usable = {model.gateway_id for model in found.models}
    return usable | {item.model.gateway_id for item in found.unusable.values()}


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
    if state.broken and ctx.fix:
        rebuilt = view.repair()
        state = view.inspect()
        if rebuilt:
            _add(ctx, section, "ok", f"已重建视图目录里的链接：{'、'.join(rebuilt)}")
    if state.broken:
        _add(
            ctx,
            section,
            "fail" if ctx.fix else "warn",
            f"视图目录里缺失或指错的链接：{'、'.join(state.broken)}",
            "核对视图目录的写入权限后重试"
            if ctx.fix
            else "运行 claudex doctor --fix 重建",
        )
    elif not state.pending and not state.stranded:
        _add(ctx, section, "ok", "视图目录里需要共享的链接均正常")
    if state.pending:
        _add(
            ctx,
            section,
            "info",
            f"下次正常启动时将尝试并入主配置：{'、'.join(state.pending)}",
        )
    main = view.main_claude_dir()
    if state.independent_login:
        _add(
            ctx,
            section,
            "info",
            f"视图使用独立登录凭据 {current / view.CREDENTIALS_NAME}；"
            "分离不表示登录失效",
            f"claudex 的登录目录是 {current}，普通会话的登录目录是 {main}。"
            "请在需要登录的会话中完成登录。",
        )
    for name in state.shared_runtime:
        _add(
            ctx,
            section,
            "info",
            f"视图里的 {name} 仍与主配置共享，下次正常启动时将解除视图中的共享链接",
        )
    for name in state.foreign_runtime:
        _add(ctx, section, "warn", f"视图里的 {name} 指向其他位置，未改动")
    for item in state.stranded:
        handling = (
            f"比较 {current / item.name} 与 {main / item.name}，"
            f"将需要保留的内容放入后者，再删除 {current / item.name}；"
            "下次启动时将重新建立链接"
        )
        _add(
            ctx,
            section,
            "warn",
            f"{item.name} 未能并入您的 Claude 配置：{STRANDED_TEXT[item.reason]}",
            handling,
        )
    for change in state.changes:
        _add(
            ctx,
            section,
            "info",
            "claudex 一侧的设置相对上次的底稿有改动："
            f"{'.'.join(change.path)}（{CHANGE_KIND_TEXT[change.kind]}）",
        )
    if state.changes:
        _add(
            ctx,
            section,
            "info",
            "这些改动只在 claudex 的会话里生效",
            f"如需放弃这些改动，删除 {current / view.SETTINGS_NAME}；"
            "下次启动时将按您的用户设置重新生成",
        )
    root = paths.views_root()
    if root.is_dir():
        for item in sorted(root.iterdir()):
            if item.is_dir() and item != current:
                _add(
                    ctx,
                    section,
                    "info",
                    f"{item.name} 是另一份 Claude 配置的视图目录（{item}）",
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
            "您的用户设置里的 model 是网关的模型 id，"
            "普通会话会以这个 id 请求官方的后端",
            f"在 {main / 'settings.json'} 里将 model 改回官方的模型名或级别名（例如"
            " opus），或者删除 model",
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
            "从主目录启动时，这些设置会作为项目设置生效",
            f"如需避免，在 {main / 'settings.json'} 里删除这些设置",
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
    with lineup.catalog_scope():
        for name, check in (*_SECTIONS, ("key 与登录", _section_credentials)):
            try:
                check(ctx)
            except Exception as error:  # noqa: BLE001  一节出错不影响其余各节
                _add(
                    ctx,
                    name,
                    "fail",
                    f"本节出错：{type(error).__name__}",
                    "请将这条输出报告给维护者",
                )
    order = {name: index for index, (name, _) in enumerate(_SECTIONS)}
    reported = {finding.section for finding in ctx.findings}
    for name in order.keys() - reported:
        _add(ctx, name, "info", "没有可报告的内容")
    return sorted(ctx.findings, key=lambda finding: order[finding.section])
