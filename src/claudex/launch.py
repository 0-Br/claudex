"""启动：四个级别的选择、启动设置与记录文件的生成、启动的校验与 `exec claude`。

启动的次序照设计 §6.1：命令行与配置已经由调用方解析并校验，四个级别与主模型已经
由 `resolve_selection` 按所选 profile 与启动选项确定（profile 设计 1.2、1.3）；这里
依次取不依赖网关的元数据、准备网关、取清单、核对这次用到的模型在清单里，再同步
视图目录、写出启动设置与记录文件、整理环境变量，最后
`exec claude --settings <文件> <其余参数>`。

启动时的提示与报错只写级别、模型引用、条目的名字与设置的键路径，不写设置的取值。
"""

import copy
import difflib
import hashlib
import json
import os
import re
import shlex
import shutil
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn, TypedDict, cast

from claudex import effort, keys, lineup, paths, view
from claudex.config import (
    GENERIC_TYPES,
    TIERS,
    Config,
    Tier,
    is_member,
    load_claude_extra,
    parse_ref,
    profile_defaults,
)
from claudex.gateway import process
from claudex.gateway.client import GatewayClient
from claudex.gateway.render import FAST_HEADER
from claudex.lineup import Lineup, Model
from claudex.output import ConfigError, LaunchError, UsageError, note

CLAUDE_BIN_ENV = "CLAUDEX_CLAUDE_BIN"
SESSION_FILE_ENV = "CLAUDEX_SESSION_FILE"
# 启动之前从继承来的环境里清掉的变量
CLEARED_ENV = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_MODEL",
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
    SESSION_FILE_ENV,
)
CUSTOM_HEADERS_ENV = "ANTHROPIC_CUSTOM_HEADERS"
FAST_HEADER_LINE = f"{FAST_HEADER}: fast"
# 刚改写过网关配置时，等待这次用到的模型出现在 /v1/models 里的时限
LINEUP_WAIT = 10.0
LINEUP_POLL = 0.2
MAX_COMPACT_WINDOW = 1_000_000
MIN_COMPACT_WINDOW = 100_000
SESSION_MAX_AGE = 7 * 86400
SESSION_FILE_MODE = 0o600
SETTINGS_SUFFIX = ".settings.json"
RECORD_SUFFIX = ".record.json"
DIGEST_LENGTH = 16
# 状态栏适配器的费用结算文件：`cost-<会话标识的摘要>.json`
COST_PREFIX = "cost-"
_SESSION_NAME = re.compile(
    rf"[0-9a-f]{{{DIGEST_LENGTH}}}\.(settings|record)\.json"
    rf"|{COST_PREFIX}[0-9a-f]{{{DIGEST_LENGTH}}}\.json"
)


@dataclass(frozen=True)
class Selection:
    """这次启动的 profile、四个级别与主模型。`main` 是级别名，或者一个模型引用。

    `profile` 决定 `/model` 里先列哪些成员；带 `--all` 时它仍是所选或默认的 profile，
    但四个级别不取它的默认。`replaced` 是被启动选项替换的级别，`/model` 里把这些
    级别的模型写成这一次的替换，不写成 profile 的默认。
    """

    profile: str
    main: Tier | str
    tiers: Mapping[Tier, str]
    replaced: frozenset[Tier] = frozenset()


class RecordModel(TypedDict):
    """记录文件里一个模型的元数据。"""

    name: str
    source: str
    source_type: str
    context: int | None
    efforts: list[str] | None
    price: dict[str, float | None] | None


class SessionRecord(TypedDict):
    """记录文件：供状态栏适配器读取。`main` 与 `models` 的键都是网关里的 id。"""

    main: str
    fast: bool
    renderer: str | None
    extras: str
    models: dict[str, RecordModel]


# -----------------------------------------------------------------------------
# 四个级别的选择


def _option_ref(config: Config, ref: str, option: str) -> str:
    """校验启动选项给出的模型引用：写法与来源都要对，否则是用法错误。"""
    try:
        source, _upstream = parse_ref(ref)
    except ConfigError as error:
        raise UsageError(f"{option} 的取值：{error.message}", error.fix) from None
    if source not in config.sources:
        known = "、".join(config.sources) or "（没有）"
        raise UsageError(
            f"{option} 给出的引用 {ref!r} 指向配置里没有的来源 {source!r}",
            f"已有的来源是 {known}",
        )
    return ref


def resolve_selection(
    config: Config,
    *,
    profile: str | None,
    model: str | None,
    overrides: Mapping[Tier, str],
    all_ref: str | None,
) -> Selection:
    """按所选 profile 与启动选项确定这次启动的四个级别与主模型，不访问网络。

    被启动选项替换的级别不按设计 1.2 确定默认；带 `--all` 时不确定任何默认。

    参数
    ----------
    config : Config
        校验之后的配置。
    profile : str | None
        `--profile` 的取值；为 None 时取默认的 profile。
    model : str | None
        `--model` 的取值：级别名或模型引用。
    overrides : Mapping[Tier, str]
        `--fable` 等四个选项给出的替换。
    all_ref : str | None
        `--all` 的取值。

    异常
    ----------
    UsageError
        profile 名不存在，引用的写法不对、指向配置里没有的来源，或者 `--all` 与
        `--model`、`--fable` 等选项同用。
    ConfigError
        所选 profile 有一个需要确定的级别定不出默认。
    """
    if all_ref is not None and (model is not None or overrides):
        raise UsageError(
            "--all 不能与 --model、--fable、--opus、--sonnet、--haiku 同用",
            "只写 --all，或者只写其余的选项",
        )
    name = config.default_profile if profile is None else profile
    if name not in config.profiles:
        raise UsageError(
            f"配置里没有名为 {name!r} 的 profile",
            f"已有的 profile 是 {'、'.join(config.profiles)}",
        )
    if all_ref is not None:
        ref = _option_ref(config, all_ref, "--all")
        return Selection(name, ref, dict.fromkeys(TIERS, ref), frozenset(TIERS))
    replaced: dict[Tier, str] = {
        tier: _option_ref(config, ref, f"--{tier}") for tier, ref in overrides.items()
    }
    main: Tier | str = config.profiles[name].main
    if model is not None:
        main = model if model in TIERS else _option_ref(config, model, "--model")
    defaults = profile_defaults(config, name, skip=tuple(replaced))
    for tier in TIERS:
        if tier in defaults.unresolved:
            raise defaults.unresolved[tier]
    tiers: dict[Tier, str] = {
        tier: replaced[tier] if tier in replaced else defaults.refs[tier]
        for tier in TIERS
    }
    return Selection(name, cast("Tier | str", main), tiers, frozenset(replaced))


def _main_ref(selection: Selection) -> str:
    main = selection.main
    return selection.tiers[cast("Tier", main)] if main in TIERS else main


def _require(found: Lineup, ref: str) -> Model:
    model = found.get(ref)
    if model is None:
        raise LaunchError(f"模型 {ref} 不在清单里", "运行 claudex models 查看清单")
    return model


# -----------------------------------------------------------------------------
# 启动设置与记录文件


def _describe(model: Model, labels: Sequence[str]) -> str:
    text = f"{model.source} · {model.source_type}"
    if labels:
        text += " · " + "、".join(labels)
    return text


def model_tier(config: Config, ref: str) -> Tier | None:
    """模型在 `[models]` 里写明的级别；没有写时为 None。"""
    override = config.models.get(ref)
    return override.tier if override is not None else None


def _labels(config: Config, selection: Selection, ref: str) -> list[str]:
    tier = model_tier(config, ref)
    labels = [f"级别 {tier or '无'}"]
    labels.extend(
        f"这一次的 {t} 级" if t in selection.replaced else f"{t} 级的默认"
        for t in TIERS
        if selection.tiers[t] == ref
    )
    if _main_ref(selection) == ref:
        labels.append("主模型")
    return labels


def _model_settings(config: Config, model: Model) -> dict[str, object]:
    entry: dict[str, object] = {}
    if model.context is not None:
        window = min(int(model.context * config.compact_factor), MAX_COMPACT_WINDOW)
        if window >= MIN_COMPACT_WINDOW:
            entry["autoCompactWindow"] = window
    if model.efforts:
        entry["maxEffortLevel"] = effort.highest(model.efforts)
    return entry


def _picker(config: Config, selection: Selection, found: Lineup) -> dict[str, object]:
    """`/model` 的各行（设计 1.5）。

    次序：主模型；四个级别这一次所用的模型；所选 profile 的其余成员，按 fable、
    opus、sonnet、haiku、无级别分组；其余模型按来源。只列清单里的模型。
    """
    profile = config.profiles[selection.profile]
    members = [m.ref for m in found.models if is_member(config, profile, m.ref)]
    groups: tuple[Tier | None, ...] = (*TIERS, None)
    order: list[str] = [_main_ref(selection)]
    order.extend(selection.tiers[tier] for tier in TIERS)
    for group in groups:
        order.extend(ref for ref in members if model_tier(config, ref) == group)
    order.extend(model.ref for model in found.models)
    rows: list[dict[str, object]] = []
    seen: set[str] = set()
    for ref in order:
        if ref in seen:
            continue
        seen.add(ref)
        model = _require(found, ref)
        row: dict[str, object] = {
            "model": model.gateway_id,
            "label": model.name,
            "description": _describe(model, _labels(config, selection, ref)),
        }
        if model.behaves_as is not None:
            row["behavesAs"] = model.behaves_as
        rows.append(row)
    return {"replaceBuiltInOptions": True, "options": rows}


def _strip_fast_header(headers: str) -> str:
    lines = [
        line
        for line in headers.splitlines()
        if line.split(":", 1)[0].strip().lower() != FAST_HEADER.lower()
    ]
    return "\n".join(lines)


def statusline_command() -> str:
    """状态栏适配器的命令：安装 claudex 的解释器加 `-P -m claudex.statusline`。

    Claude Code 运行这条命令时的当前目录没有核实，推断是会话的工作目录；`-P` 使
    当前目录不进入 `sys.path`，不论当前目录是哪里，其中名为 `claudex` 的包都不会
    顶替安装的适配器被执行。
    """
    return f"{shlex.quote(sys.executable)} -P -m claudex.statusline"


def client_key_helper() -> Path:
    """`claudex-client-key` 的完整路径：与运行 claudex 的解释器在同一个目录里。"""
    return Path(sys.executable).parent / "claudex-client-key"


def _without_session_file(settings: Mapping[str, object]) -> dict[str, object]:
    """去掉 `env.CLAUDEX_SESSION_FILE` 之后的启动设置（副本）。"""
    result = copy.deepcopy(dict(settings))
    env = result.get("env")
    if isinstance(env, dict):
        cast("dict[str, object]", env).pop(SESSION_FILE_ENV, None)
    return result


def _digest(settings: Mapping[str, object], record: SessionRecord) -> str:
    """两份文件共用的摘要：去掉记录文件路径的启动设置与记录文件，合起来按键排序。"""
    content = {"settings": _without_session_file(settings), "record": record}
    text = json.dumps(content, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:DIGEST_LENGTH]


def settings_path_for(record_path: Path) -> Path:
    """由记录文件的路径得到同一次启动的启动设置的路径。

    异常
    ----------
    LaunchError
        文件名不是 `<摘要>.record.json` 的形式。
    """
    name = record_path.name
    if not name.endswith(RECORD_SUFFIX):
        raise LaunchError(f"{record_path} 不是 claudex 的记录文件")
    return record_path.with_name(name.removesuffix(RECORD_SUFFIX) + SETTINGS_SUFFIX)


def build_record(
    selection: Selection,
    lineup: Lineup,
    *,
    fast: bool,
    renderer: str | None,
    extras: str,
) -> SessionRecord:
    """生成记录文件的内容：主模型、Fast、渲染器、`extras` 与每个模型的元数据。"""
    models: dict[str, RecordModel] = {}
    for model in lineup.models:
        price = model.price
        models[model.gateway_id] = {
            "name": model.name,
            "source": model.source,
            "source_type": model.source_type,
            "context": model.context,
            "efforts": None if model.efforts is None else list(model.efforts),
            "price": None
            if price is None
            else {
                "input": price.input,
                "output": price.output,
                "cache_read": price.cache_read,
                "cache_write": price.cache_write,
            },
        }
    return {
        "main": _require(lineup, _main_ref(selection)).gateway_id,
        "fast": fast,
        "renderer": renderer,
        "extras": extras,
        "models": models,
    }


def build_settings(
    config: Config,
    selection: Selection,
    lineup: Lineup,
    *,
    fast: bool,
    renderer: str | None,
    extra: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """生成启动设置（设计 §6.3）。

    以 `claude.extra.json` 为基底，claudex 生成的键覆盖同名的键；`env` 与
    `modelSettings` 按条目覆盖，基底里其余的条目保留。不写 `availableModels` 与
    `modelOverrides`。`env.CLAUDEX_SESSION_FILE` 由 `write_session` 在写出时填入。
    `renderer` 只进入记录文件，这里不用。`extra` 是启动开头读到的
    `claude.extra.json`；为 None 时在这里读取。
    """
    del renderer
    base = load_claude_extra() if extra is None else extra
    settings = copy.deepcopy(dict(base))
    base_env = settings.get("env")
    env: dict[str, object] = (
        dict(cast("dict[str, object]", base_env)) if isinstance(base_env, dict) else {}
    )
    env["ANTHROPIC_BASE_URL"] = f"http://127.0.0.1:{config.port}"
    for tier in TIERS:
        model = _require(lineup, selection.tiers[tier])
        prefix = f"ANTHROPIC_DEFAULT_{tier.upper()}_MODEL"
        env[prefix] = model.gateway_id
        env[f"{prefix}_NAME"] = model.name
        env[f"{prefix}_DESCRIPTION"] = _describe(model, [])
    main = selection.main
    main_value = main if main in TIERS else _require(lineup, main).gateway_id
    settings["model"] = main_value
    env["ANTHROPIC_DEFAULT_MODEL"] = main_value
    env["CLAUDEX_MAIN_CLAUDE_DIR"] = str(view.main_claude_dir().resolve())
    env["CLAUDEX_MAIN_CLAUDE_JSON"] = str(view.main_claude_json().resolve())
    if fast:
        inherited = env.get(CUSTOM_HEADERS_ENV)
        if not isinstance(inherited, str):
            inherited = _strip_fast_header(os.environ.get(CUSTOM_HEADERS_ENV, ""))
        lines = [line for line in (inherited, FAST_HEADER_LINE) if line]
        env[CUSTOM_HEADERS_ENV] = "\n".join(lines)
    settings["env"] = env
    settings["modelPicker"] = _picker(config, selection, lineup)
    base_model_settings = settings.get("modelSettings")
    model_settings: dict[str, object] = (
        dict(cast("dict[str, object]", base_model_settings))
        if isinstance(base_model_settings, dict)
        else {}
    )
    for model in lineup.models:
        entry = _model_settings(config, model)
        if entry:
            model_settings[model.gateway_id] = entry
    settings["modelSettings"] = model_settings
    settings["apiKeyHelper"] = shlex.quote(str(client_key_helper()))
    settings["statusLine"] = {"type": "command", "command": statusline_command()}
    return settings


def _write_private(path: Path, content: object) -> None:
    """内容不变时只刷新修改时间，否则以临时文件加改名写入，权限 0600。"""
    text = json.dumps(content, indent=2, ensure_ascii=False) + "\n"
    if path.is_file() and path.read_text(encoding="utf-8") == text:
        os.utime(path)
        return
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, SESSION_FILE_MODE
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), SESSION_FILE_MODE)
            stream.write(text)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _remove_stale(directory: Path, keep: Sequence[Path]) -> None:
    """删去七天没有刷新的启动设置、记录文件与费用结算文件，按各自的修改时间。

    只认 `<摘要>.settings.json`、`<摘要>.record.json` 与 `cost-<摘要>.json`，
    0.1 留下的文件由诊断处理。
    """
    cutoff = time.time() - SESSION_MAX_AGE
    for item in directory.iterdir():
        if item in keep or not _SESSION_NAME.fullmatch(item.name):
            continue
        if item.stat().st_mtime < cutoff:
            item.unlink(missing_ok=True)


def write_session(
    settings: dict[str, object], record: SessionRecord
) -> tuple[Path, Path]:
    """写出启动设置与记录文件，返回两者的路径。

    两份文件都在状态目录的 `sessions/` 下，共用一个摘要命名：
    `<摘要>.settings.json` 与 `<摘要>.record.json`。摘要取去掉
    `env.CLAUDEX_SESSION_FILE` 的启动设置与记录文件的合并内容，所以内容相同时复用并
    刷新修改时间，任何一边不同时两条路径都变。写出的启动设置里
    `env.CLAUDEX_SESSION_FILE` 是记录文件的路径；`settings` 本身不被改动。同时删去
    七天没有刷新的同类文件。
    """
    directory = paths.ensure_private_dir(paths.sessions_dir())
    digest = _digest(settings, record)
    record_path = directory / f"{digest}{RECORD_SUFFIX}"
    settings_path = settings_path_for(record_path)
    written = _without_session_file(settings)
    env = written.get("env")
    env_map: dict[str, object] = (
        cast("dict[str, object]", env) if isinstance(env, dict) else {}
    )
    env_map[SESSION_FILE_ENV] = str(record_path)
    written["env"] = env_map
    _remove_stale(directory, (settings_path, record_path))
    _write_private(record_path, record)
    _write_private(settings_path, written)
    return settings_path, record_path


def load_record(path: Path) -> SessionRecord:
    """读取记录文件。

    异常
    ----------
    LaunchError
        文件读不到、不是 JSON，或者缺少必需的字段。
    """
    try:
        loaded: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        loaded = None
    if (
        not isinstance(loaded, dict)
        or not isinstance(loaded.get("main"), str)
        or not isinstance(loaded.get("models"), dict)
        or not isinstance(loaded.get("fast"), bool)
        or not isinstance(loaded.get("extras"), str)
    ):
        raise LaunchError(f"记录文件 {path} 读不到或者格式不对", "重新启动一次 claudex")
    return cast("SessionRecord", loaded)


def resolve_renderer(config: Config) -> str | None:
    """底层渲染器的命令。

    先取配置，再取主设置里 `statusLine.command` 的值，读不到时为 None。
    """
    if config.renderer is not None:
        return config.renderer
    try:
        settings = view.main_settings()
    except LaunchError:
        return None
    status_line = settings.get("statusLine")
    if isinstance(status_line, dict):
        command = cast("dict[str, object]", status_line).get("command")
        if isinstance(command, str) and command:
            return command
    return None


# -----------------------------------------------------------------------------
# 启动的校验


def claude_binary() -> Path:
    """`claude` 的位置：`CLAUDEX_CLAUDE_BIN`，否则 `PATH` 上的第一个。

    异常
    ----------
    LaunchError
        两处都找不到。
    """
    configured = os.environ.get(CLAUDE_BIN_ENV)
    if configured:
        return Path(configured)
    found = shutil.which("claude")
    if found is None:
        raise LaunchError(
            "claude 不在 PATH 上", "安装 Claude Code，或者把 claude 所在的目录加进 PATH"
        )
    return Path(found)


def _check_client_key_helper() -> None:
    """`apiKeyHelper` 指向的程序要在并且可执行，否则会话里每个请求都取不到 key。"""
    helper = client_key_helper()
    if not helper.is_file() or not os.access(helper, os.X_OK):
        raise LaunchError(
            f"{helper} 不在或者不可执行，会话取不到访问网关的 key",
            "以安装 claudex 时生成的命令运行 claudex，不要用别的解释器运行它的模块；"
            "仍然如此时重新安装 claudex",
        )


def _check_data_dirs() -> None:
    for directory in (paths.data_dir(), paths.auth_dir()):
        if not directory.is_dir():
            raise LaunchError(f"数据目录 {directory} 不存在", "运行 claudex init")


def _used_refs(selection: Selection) -> list[str]:
    refs = [selection.tiers[tier] for tier in TIERS]
    main = _main_ref(selection)
    return [*refs, main] if main not in refs else refs


def _check_keys(config: Config, selection: Selection) -> None:
    for ref in _used_refs(selection):
        source = config.sources[parse_ref(ref)[0]]
        if source.type in GENERIC_TYPES and keys.read_source_key(source.name) is None:
            raise LaunchError(
                f"这次启动用到的来源 {source.name!r} 缺少 key 文件",
                f"运行 claudex key set {source.name}，从标准输入给出它的 key",
            )


def _missing(selection: Selection, found: Lineup) -> list[tuple[str, str]]:
    """不在清单里的四个级别与主模型：(说明, 引用)。"""
    result = [
        (f"{tier} 级", selection.tiers[tier])
        for tier in TIERS
        if found.get(selection.tiers[tier]) is None
    ]
    main = selection.main
    if main not in TIERS and found.get(main) is None:
        result.append(("--model 给出的主模型", main))
    return result


def _lineup_for(
    config: Config, client: GatewayClient, selection: Selection, *, wait: bool
) -> Lineup:
    found = lineup.build_lineup(config, client)
    deadline = time.monotonic() + LINEUP_WAIT
    while wait and _missing(selection, found) and time.monotonic() < deadline:
        time.sleep(LINEUP_POLL)
        found = lineup.build_lineup(config, client)
    missing = _missing(selection, found)
    if missing:
        label, ref = missing[0]
        close = difflib.get_close_matches(ref, [m.ref for m in found.models], n=3)
        similar = "、".join(close) if close else "没有相近的"
        option = "--model" if label.startswith("--model") else f"--{label.split()[0]}"
        raise LaunchError(
            f"{label}引用的模型 {ref} 不在清单里；清单里相近的模型：{similar}",
            f"改正配置，或者临时替换：claudex {option} <模型引用>；"
            "运行 claudex models 查看清单",
        )
    return found


def _session_env(view_path: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in CLEARED_ENV}
    headers = env.get(CUSTOM_HEADERS_ENV)
    if headers is not None:
        stripped = _strip_fast_header(headers)
        if stripped:
            env[CUSTOM_HEADERS_ENV] = stripped
        else:
            del env[CUSTOM_HEADERS_ENV]
    env["CLAUDE_CONFIG_DIR"] = str(view_path)
    return env


def _report_view(report: view.SyncReport) -> None:
    if report.stranded:
        names = "、".join(item.name for item in report.stranded)
        note(
            f"claudex：视图目录里有没能并进您的 Claude 配置的条目：{names}；"
            "运行 claudex doctor 查看处理的办法"
        )
    if report.reset:
        note(
            "claudex：claudex 一侧的设置与上一次的底稿没能比较，已照您的用户设置重写；"
            "运行 claudex doctor 查看详情"
        )
    if report.dropped:
        keys_text = "、".join(".".join(path) for path in report.dropped)
        note(
            f"claudex：claudex 一侧的设置改动因与您的用户设置冲突而丢弃：{keys_text}；"
            "运行 claudex doctor 查看详情"
        )


def launch(
    config: Config,
    selection: Selection,
    *,
    fast: bool,
    claude_args: Sequence[str],
    gateway_extra: Mapping[str, object] | None = None,
    claude_extra: Mapping[str, object] | None = None,
) -> NoReturn:
    """完成启动的其余各步，最后以 `exec` 换成 `claude`。

    `gateway_extra` 与 `claude_extra` 是启动开头校验过的两份片段（`cli` 在
    `load_config` 之后立即读取，设计 §6.1 第 2 步）；为 None 时在用到的地方读取。

    异常
    ----------
    ClaudexError 的各个派生类
        设计 §6.2 列出的每一种中止。
    """
    claude = claude_binary()
    _check_client_key_helper()
    _check_data_dirs()
    _check_keys(config, selection)
    metadata = lineup.static_metadata(config)
    running = process.ensure_running(config, metadata, extra=gateway_extra)
    client = GatewayClient(
        config.port, keys.read_client_key(), keys.read_management_key()
    )
    found = _lineup_for(config, client, selection, wait=running.rewritten)
    main_model = _require(found, _main_ref(selection))
    if fast and main_model.source_type != "codex":
        note(
            f"claudex：--fast 只对 Codex 来源生效；主模型 {main_model.ref} 在 "
            f"{main_model.source_type} 类来源上"
        )
    report = view.sync()
    _report_view(report)
    renderer = resolve_renderer(config)
    settings = build_settings(
        config, selection, found, fast=fast, renderer=renderer, extra=claude_extra
    )
    record = build_record(
        selection, found, fast=fast, renderer=renderer, extras=config.extras
    )
    settings_path, _record_file = write_session(settings, record)
    env = _session_env(view.view_dir())
    sys.stdout.flush()
    sys.stderr.flush()
    os.execve(
        claude, [str(claude), "--settings", str(settings_path), *claude_args], env
    )
