"""启动：四个级别的选择、启动设置与记录文件的生成、启动的校验与 `exec claude`。

调用方已经校验命令行与配置，并读出会话保存的主模型候选。启动先准备网关，等待
必需模型登记并核实其来源；来源和 profile 归属都已经确认的保存才能写入记录。此后
确定本次主模型，同步视图目录，写出启动设置与记录文件，整理环境变量，最后执行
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
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, NoReturn, TypedDict, cast

from claudex import effort, keys, lineup, paths, profiles, view
from claudex.config import (
    GENERIC_TYPES,
    SUBSCRIPTION_TYPES,
    TIERS,
    Config,
    Tier,
    load_claude_extra,
    parse_ref,
)
from claudex.gateway import process
from claudex.gateway.client import GatewayClient
from claudex.gateway.render import FAST_HEADER
from claudex.lineup import Lineup, Model
from claudex.output import ConfigError, KeyFileError, LaunchError, UsageError, note

type MainFrom = Literal["--model", "--all", "main", "remembered"]

# 订阅 id 不在网关模型定义的缓存里时，提示里写的原因（设计 1.5）

CLAUDE_BIN_ENV = "CLAUDEX_CLAUDE_BIN"
SESSION_FILE_ENV = "CLAUDEX_SESSION_FILE"
SESSION_STARTED_ENV = "CLAUDEX_SESSION_STARTED_AT"
# 启动之前从继承来的环境里清掉的变量
CLEARED_ENV = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_MODEL",
    "ANTHROPIC_BASE_URL",
    SESSION_FILE_ENV,
)
CUSTOM_HEADERS_ENV = "ANTHROPIC_CUSTOM_HEADERS"
FAST_HEADER_LINE = f"{FAST_HEADER}: fast"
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
    """这次启动的 profile、四个级别与主模型，都是模型引用。

    带 `--all` 时 `profile` 仍是所选或默认的 profile，但四个级别与主模型不取它的。
    `replaced` 是被启动选项替换的级别，`/model` 里把这些级别的模型写成这一次的
    替换，不写成 profile 的级别。`main_from` 是主模型的出处：`--model`、`--all`、
    profile 的 `main` 或者 profile 记住的主模型。`remembered` 是还没有与清单核对的
    记住的主模型：核对之后换上，或者丢下而留在 `main`（设计 1.5）。
    """

    profile: str
    main: str
    tiers: Mapping[Tier, str]
    replaced: frozenset[Tier] = frozenset()
    main_from: MainFrom = "main"
    remembered: str | None = None


class RecordModel(TypedDict):
    """记录文件里一个模型的元数据。"""

    name: str
    source: str
    source_type: str
    # 输入上限（`Model.context`），与 `claudex models --json` 的 `input_limit` 同名
    input_limit: int | None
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
        known = "、".join(config.sources)
        raise UsageError(
            f"{option} 给出的引用 {ref!r} 指向配置里没有的来源 {source!r}",
            f"已有的来源是 {known}" if known else "配置里没有任何来源",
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

    四个级别取 profile 的四个键，被启动选项替换的级别取选项的值；主模型取
    `--model`（级别名取这一次那个位置上的模型），没有时取 profile 的 `main`；带
    `--all` 时五者都取 `--all` 的值（设计 1.3）。启动选项给出的模型不受 `menu` 限制。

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
        profile 名不存在，引用的写法不正确、指向配置里没有的来源，或者 `--all` 与
        `--model`、`--fable` 等选项同用。
    """
    if all_ref is not None and (model is not None or overrides):
        raise UsageError(
            "--all 不能与 --model、--fable、--opus、--sonnet、--haiku 同时使用",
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
        return Selection(
            name, ref, dict.fromkeys(TIERS, ref), frozenset(TIERS), main_from="--all"
        )
    replaced: dict[Tier, str] = {
        tier: _option_ref(config, ref, f"--{tier}") for tier, ref in overrides.items()
    }
    chosen = config.profiles[name]
    tiers: dict[Tier, str] = {
        tier: replaced.get(tier, chosen.tiers[tier]) for tier in TIERS
    }
    if model is None:
        return Selection(name, chosen.main, tiers, frozenset(replaced))
    if model in TIERS:
        main = tiers[cast("Tier", model)]
    else:
        main = _option_ref(config, model, "--model")
    return Selection(name, main, tiers, frozenset(replaced), main_from="--model")


def use_remembered(config: Config, selection: Selection) -> Selection:
    """主模型取 profile 的 `main` 时，记下这个 profile 记住的主模型作为候选。

    配置里的 `main` 与记录里的不同时，在视图目录的锁之内删去记录；记住的模型已经
    不在 profile 的五个位置与 `menu` 里，或者所在的通用来源缺少可用的 key 时，这一次
    从 `main` 开始，记录保留；记录文件读不出时同样从 `main` 开始，不中止。这几种
    情形各提示一行。是否在清单里留到 `settle_remembered` 核对（设计 1.5）。
    """
    if selection.main_from != "main":
        return selection
    name = selection.profile
    profile = config.profiles[name]
    try:
        record = profiles.read().get(name)
    except profiles.RecordsError as error:
        note(
            f"claudex：{error.message}；{error.fix}；本次从 main（{profile.main}）开始"
        )
        return selection
    if record is not None and record.main != profile.main:
        # 在锁内再读一次，仍不一致才删：另一个启动可能刚在锁内记下了有效的记录
        with view.pending_save():
            try:
                record = profiles.read().get(name)
            except profiles.RecordsError as error:
                note(
                    f"claudex：{error.message}；{error.fix}；"
                    f"本次从 main（{profile.main}）开始"
                )
                return selection
            stale = record is not None and record.main != profile.main
            if stale:
                profiles.forget(name)
        if stale and record is not None:
            note(
                f"claudex：profile {name} 的 main 已改为 {profile.main}，已删除"
                f" profile {name} 记住的主模型 {record.model}；本次从 main 开始"
            )
            return selection
    if record is None:
        return selection
    start = f"本次从 main（{profile.main}）开始；记录保留"
    channels = lineup.cached_definition_ids()
    source_name, _upstream = parse_ref(record.model)
    membership_pending = source_name in profile.menu and profiles.missing_from_cache(
        config, record.model, channels
    )
    if not membership_pending and not profiles.contains(
        config, profile, record.model, channels
    ):
        note(
            f"claudex：profile {name} 记住的主模型 {record.model} "
            f"已不在该 profile 的五个位置与 menu 中，{start}"
        )
        return selection
    source = config.sources[source_name]
    if source.type in GENERIC_TYPES:
        try:
            usable = keys.read_source_key(source.name) is not None
        except KeyFileError:
            usable = False
        if not usable:
            note(
                f"claudex：profile {name} 记住的主模型 {record.model} 所在的来源 "
                f"{source.name} 没有可用的 key，{start}"
            )
            return selection
    return replace(selection, remembered=record.model)


def settle_remembered(selection: Selection, found: Lineup) -> Selection:
    """按清单核对记住的主模型：在清单里就换上；不可用或者不在清单里就丢下并提示
    一行，记录保留。

    不可用要由清单判定（设计 1.1 第 7 条），所以在这里核对，`use_remembered` 运行时
    还没有清单。
    """
    ref = selection.remembered
    if ref is None:
        return selection
    item = found.unusable.get(ref)
    if item is not None:
        note(
            f"claudex：profile {selection.profile} 记住的主模型 {ref} 不可用："
            f"{lineup.unusable_text(item)}；本次从 main（{selection.main}）开始；"
            "记录保留"
        )
        return replace(selection, remembered=None)
    if found.get(ref) is None:
        note(
            f"claudex：profile {selection.profile} 记住的主模型 {ref} 当前不在清单里；"
            f"本次从 main（{selection.main}）开始；记录保留"
        )
        return replace(selection, remembered=None)
    return replace(selection, main=ref, main_from="remembered", remembered=None)


def absorb_from_view(config: Config, *, found: Lineup | None = None) -> str | None:
    """在锁内读取保存值；只有带在线证据时才写入 profile。"""
    with view.pending_save(create_lock=False) as pending:
        if found is not None:
            absorb_saved_model(config, pending.model, found=found)
        return pending.model


def late_absorber(
    config: Config,
    already: str | None,
    *,
    found: Lineup,
) -> Callable[[str | None], None]:
    """在视图重写前核对迟到的保存，只以本次已经取得的在线清单为据。"""

    def absorb(saved: str | None) -> None:
        absorb_saved_model(config, saved, found=found, quiet=saved == already)

    return absorb


def saved_owner(
    config: Config, saved: str, channels: profiles.ChannelIds
) -> tuple[list[str], list[tuple[str, str]]]:
    """会话保存的网关 id 换成的模型引用，以及含有它们的 (profile, 引用)。

    恰好一对时这个保存归属到那个 profile；归属的规则见设计 1.5。
    """
    refs = profiles.refs_for(config, saved, channels)
    owners = [
        (name, ref) for ref in refs for name in profiles.holders(config, ref, channels)
    ]
    return refs, owners


def _proven_saved_owner(
    config: Config,
    saved: str,
    found: Lineup,
) -> tuple[tuple[str, str] | None, str]:
    """只有来源已核实唯一且恰属一个 profile 时才返回可记录的归属。"""
    if saved in TIERS:
        return None, f"级别名 {saved} 不对应具体的模型"
    proof = (found.source_proofs or {}).get(saved)
    if proof is None:
        return None, "未取得运行中的模型注册证据"
    if len(proof.owners) != 1 or proof.unknown is not None:
        return None, proof.problem("") or "无法核实模型来源"
    (source,) = proof.owners
    channels = {**lineup.cached_definition_ids(), **found.defined}
    _, owners = saved_owner(config, saved, channels)
    eligible = [
        (name, ref)
        for name, ref in owners
        if parse_ref(ref)[0] == source
        and (found.get(ref) is not None or ref in found.unusable)
    ]
    if len(eligible) == 1:
        return eligible[0], ""
    if not eligible:
        return None, "不对应任何 profile 中可保存的模型"
    names = "、".join(name for name, _ in eligible)
    return None, f"profile {names} 都包含这个模型"


def absorb_saved_model(
    config: Config,
    saved: str | None,
    *,
    found: Lineup,
    quiet: bool = False,
) -> tuple[str, str] | None:
    """按本轮在线证据记录已保存的主模型；调用方须持有视图目录的锁。"""
    if saved is None:
        return None
    owner, reason = _proven_saved_owner(config, saved, found)
    if owner is not None:
        name, ref = owner
        try:
            profiles.remember(name, ref, config.profiles[name].main)
        except profiles.RecordsError as error:
            reason = f"{error.message}；{error.fix}"
        else:
            return owner
    if not quiet:
        note(
            f"claudex：会话中保存的主模型 {saved} 未记录：{reason}；"
            "如需从这个模型开始，使用 --model，或者修改 profile 的 main"
        )
    return None


def _tentative_saved_ref(
    config: Config, selection: Selection, saved: str | None
) -> str | None:
    """在没有注册证明时只产生一个供本次等待使用的候选，不记入 profile。"""
    if saved is None or selection.main_from != "main" or saved in TIERS:
        return None
    possible = {
        source.type: frozenset({saved})
        for source in config.sources.values()
        if source.type not in GENERIC_TYPES
    }
    _, owners = saved_owner(config, saved, possible)
    return next((ref for name, ref in owners if name == selection.profile), None)


def _require(found: Lineup, ref: str) -> Model:
    model = found.get(ref)
    if model is None:
        raise LaunchError(f"模型 {ref} 不在清单里", "运行 claudex models 查看清单")
    return model


# -----------------------------------------------------------------------------
# 启动设置与记录文件


def _describe(model: Model, labels: Sequence[str]) -> str:
    """`/model` 与级别变量的说明：来源名、担任的角色、有分数时的智能指数。

    只写来源名，不写来源类型（设计 0.5 1.6 第 1 条）。
    """
    text = model.source
    if labels:
        text += " · " + "、".join(labels)
    if model.intelligence is not None:
        text += f" · AA {model.intelligence}"
    return text


def _labels(selection: Selection, ref: str) -> list[str]:
    labels = ["主模型"] if selection.main == ref else []
    labels.extend(
        f"本次的 {t} 级别" if t in selection.replaced else f"{t} 级别"
        for t in TIERS
        if selection.tiers[t] == ref
    )
    return labels


def _model_settings(model: Model) -> dict[str, object]:
    """一个模型在 `modelSettings` 里的条目：只写最高的推理档位，不写压缩窗口。"""
    entry: dict[str, object] = {}
    if model.efforts:
        entry["maxEffortLevel"] = effort.highest(model.efforts)
    return entry


def _picker(config: Config, selection: Selection, found: Lineup) -> dict[str, object]:
    """`/model` 的各行（设计 1.4）。

    次序：主模型；四个级别这一次所用的模型；所选 profile 的 `menu` 各项按书写的
    次序，来源展开成它在清单里的模型、按清单的次序。同一个模型只列一次；`menu`
    里此刻不在清单的模型不列出。
    """
    order: list[str] = [selection.main]
    order.extend(selection.tiers[tier] for tier in TIERS)
    for item in config.profiles[selection.profile].menu:
        if "/" in item:
            order.append(item)
        else:
            order.extend(m.ref for m in found.models if m.source == item)
    rows: list[dict[str, object]] = []
    seen: set[str] = set()
    for ref in order:
        if ref in seen:
            continue
        seen.add(ref)
        model = found.get(ref)
        if model is None:
            continue
        row: dict[str, object] = {
            "model": model.gateway_id,
            "label": model.name,
            "description": _describe(model, _labels(selection, ref)),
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
            "input_limit": model.context,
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
        "main": _require(lineup, selection.main).gateway_id,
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

    以 `claude.extra.json` 为基底，claudex 生成的键覆盖同名的键。`env` 按变量合并，
    `modelSettings` 只覆盖各模型实际生成的键，保留同条目的其余字段。
    不写 `availableModels` 与 `modelOverrides`。`env.CLAUDEX_SESSION_FILE` 由
    `write_session` 在写出时填入。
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
    env.pop(SESSION_STARTED_ENV, None)
    env["ANTHROPIC_BASE_URL"] = f"http://127.0.0.1:{config.port}"
    for tier in TIERS:
        model = _require(lineup, selection.tiers[tier])
        prefix = f"ANTHROPIC_DEFAULT_{tier.upper()}_MODEL"
        env[prefix] = model.gateway_id
        env[f"{prefix}_NAME"] = model.name
        env[f"{prefix}_DESCRIPTION"] = _describe(model, [])
    main_id = _require(lineup, selection.main).gateway_id
    settings["model"] = main_id
    env["ANTHROPIC_DEFAULT_MODEL"] = main_id
    env["CLAUDEX_MAIN_CLAUDE_DIR"] = str(view.main_claude_dir().resolve())
    env["CLAUDEX_MAIN_CLAUDE_JSON"] = str(view.main_claude_json().resolve())
    extra_headers = env.get(CUSTOM_HEADERS_ENV)
    if isinstance(extra_headers, str) or fast:
        headers = (
            extra_headers
            if isinstance(extra_headers, str)
            else os.environ.get(CUSTOM_HEADERS_ENV, "")
        )
        stripped = _strip_fast_header(headers)
        lines = [line for line in (stripped, FAST_HEADER_LINE if fast else "") if line]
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
        entry = _model_settings(model)
        if entry:
            previous = model_settings.get(model.gateway_id)
            fields = (
                cast("dict[str, object]", previous)
                if isinstance(previous, dict)
                else {}
            )
            model_settings[model.gateway_id] = {**fields, **entry}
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
        raise LaunchError(f"记录文件 {path} 无法读取或格式不正确", "重新启动 claudex")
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
        环境变量指向的文件不可执行，或者未指定且 PATH 上没有 claude。
    """
    configured = os.environ.get(CLAUDE_BIN_ENV)
    if configured:
        path = Path(configured)
        if not path.is_file() or not os.access(path, os.X_OK):
            raise LaunchError(
                f"{CLAUDE_BIN_ENV} 指向的客户端 {path} 不存在或者不可执行",
                f"将 {CLAUDE_BIN_ENV} 指向可执行的 claude，或者取消设置以使用 PATH",
            )
        return path
    found = shutil.which("claude")
    if found is None:
        raise LaunchError(
            "claude 不在 PATH 上",
            "安装 Claude Code，或者将 claude 所在的目录加入 PATH",
        )
    return Path(found)


def _check_client_key_helper() -> None:
    """`apiKeyHelper` 指向的程序要在并且可执行，否则会话里每个请求都取不到 key。"""
    helper = client_key_helper()
    if not helper.is_file() or not os.access(helper, os.X_OK):
        raise LaunchError(
            f"{helper} 不存在或者不可执行，会话无法取得访问网关的 key",
            "使用安装时生成的 claudex 命令启动，不要以其他解释器运行 claudex 的模块；"
            "如仍失败，重新安装 claudex",
        )


def _check_data_dirs() -> None:
    for directory in (paths.data_dir(), paths.auth_dir()):
        if not directory.is_dir():
            raise LaunchError(f"数据目录 {directory} 不存在", "运行 claudex init")


def _slots(selection: Selection) -> list[tuple[str, str, str]]:
    """这一次用到的主模型与四个级别：(出处, 临时替换用的选项, 模型引用)。"""
    name = selection.profile
    origins: dict[MainFrom, str] = {
        "--model": "--model 给出的主模型",
        "--all": "--all 给出的主模型",
        "main": f"profile {name} 的 main 键",
        "remembered": f"profile {name} 记住的主模型",
    }
    result = [(origins[selection.main_from], "--model", selection.main)]
    for tier in TIERS:
        if tier in selection.replaced:
            option = "--all" if selection.main_from == "--all" else f"--{tier}"
            label = f"{option} 给出的 {tier} 级别"
        else:
            label = f"profile {name} 的 {tier} 键"
        result.append((label, f"--{tier}", selection.tiers[tier]))
    return result


def _check_keys(config: Config, selection: Selection, *, include_main: bool) -> None:
    """这一次用到的模型所在的通用来源都要有 key；`include_main` 为假时不查主模型。"""
    for index, (label, _option, ref) in enumerate(_slots(selection)):
        if index == 0 and not include_main:
            continue
        source = config.sources[parse_ref(ref)[0]]
        if source.type in GENERIC_TYPES and keys.read_source_key(source.name) is None:
            raise LaunchError(
                f"{label} {ref} 所在的来源 {source.name!r} 缺少 key 文件",
                f"运行 claudex key set {source.name}，从标准输入提供这个来源的 key",
            )


def _missing(selection: Selection, found: Lineup) -> list[tuple[str, str, str]]:
    """不在清单里、也不是不可用的主模型与四个级别：(出处, 临时替换用的选项, 引用)。"""
    return [
        slot
        for slot in _slots(selection)
        if found.get(slot[2]) is None and slot[2] not in found.unusable
    ]


def _check_usable(selection: Selection, found: Lineup) -> None:
    """这一次用到的主模型与四个级别都要可用，否则中止（设计 1.1 第 7 条）。

    异常
    ----------
    LaunchError
        有一个位置上的模型不可用：写明位置、模型、输入上限的读数与出处、解决的办法。
    """
    for label, option, ref in _slots(selection):
        item = found.unusable.get(ref)
        if item is not None:
            raise LaunchError(
                f"{label} {ref} 不可用：{lineup.unusable_text(item)}",
                f"{lineup.unusable_fix(ref)}；或者改用另一个模型，临时替换："
                f"claudex {option} <模型引用>；运行 claudex models 查看清单",
            )


def _assess_launch(
    config: Config, selection: Selection, found: Lineup
) -> lineup.WaitDecision:
    """优先等待必需位置；候选未定时不因后备主模型不可用而提前中止。"""
    tiers = tuple(selection.tiers.values())
    candidate = selection.remembered
    relevant = (*tiers, selection.main) if candidate is None else tiers
    required = lineup.assess_registration(config, found, relevant)
    pending = required.pending
    channels = required.incomplete_channels
    if candidate is not None:
        primary = lineup.assess_registration(config, found, (selection.main,))
        saved = lineup.assess_registration(config, found, (candidate,))
        channels |= primary.incomplete_channels | saved.incomplete_channels
        if not pending and found.get(candidate) is None and primary.pending:
            # 只有可恢复的后备位置能触发等待，不为菜单候选单独延长等待。
            source = config.sources[parse_ref(selection.main)[0]]
            try:
                pending = (
                    source.type not in GENERIC_TYPES
                    or keys.read_source_key(source.name) is not None
                )
            except KeyFileError:
                pending = False
    if any(
        (item := found.unusable.get(ref)) is not None
        and (item.reason == "insufficient" or item.model.source_type in GENERIC_TYPES)
        for ref in relevant
    ):
        pending = False
    return lineup.WaitDecision(pending, channels)


def _check_lineup(selection: Selection, found: Lineup) -> None:
    """在最后一轮清单核对本次使用的全部模型。"""
    _check_usable(selection, found)
    missing = _missing(selection, found)
    if missing:
        label, option, ref = missing[0]
        close = difflib.get_close_matches(ref, [m.ref for m in found.models], n=3)
        similar = (
            f"清单里相近的模型：{'、'.join(close)}" if close else "清单里没有相近的模型"
        )
        raise LaunchError(
            f"{label} {ref} 不在清单里；{similar}",
            f"改正配置，或者临时替换：claudex {option} <模型引用>；"
            "运行 claudex models 查看清单",
        )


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
    env[SESSION_STARTED_ENV] = str(time.time())
    return env


def _report_view(report: view.SyncReport) -> None:
    if report.stranded:
        names = "、".join(item.name for item in report.stranded)
        note(
            f"claudex：视图目录里有未能并入您的 Claude 配置的条目：{names}；"
            "运行 claudex doctor 查看处理办法"
        )
    if report.reset:
        note(
            "claudex：claudex 一侧的设置未能与上次的底稿比较，"
            "已按您的用户设置重新生成；运行 claudex doctor 查看详情"
        )
    if report.dropped:
        keys_text = "、".join(".".join(path) for path in report.dropped)
        note(
            f"claudex：claudex 一侧的设置改动与您的用户设置冲突，已丢弃：{keys_text}；"
            "运行 claudex doctor 查看详情"
        )


_MAIN_ORIGINS: dict[MainFrom, str] = {
    "--model": "取自启动选项",
    "--all": "取自启动选项",
    "remembered": "取自上次保存",
    "main": "取自 main",
}
DEFAULT_EFFORT_TEXT = "默认"


def _effort_text(saved: str | None, model: Model) -> str:
    """显示保存值与换算结果，分别说明通用与订阅来源的空档位。"""
    if model.efforts == () and model.source_type in SUBSCRIPTION_TYPES:
        limitation = "订阅来源无法保证省略档位"
        return limitation if saved is None else f"{saved}（{limitation}）"
    if saved is None:
        return "不发送档位" if model.efforts == () else DEFAULT_EFFORT_TEXT
    if saved not in effort.LEVELS:
        return saved
    actual = effort.resolve(cast("effort.EffortLevel", saved), model.efforts)
    if actual is None:
        return f"{saved}→不发送档位"
    return saved if actual == saved else f"{saved}→{actual}"


def _announce(selection: Selection, main_model: Model, *, fast: bool) -> None:
    """启动时的一行：profile、主模型及其来由、为这个主模型保存过的推理强度，
    带 `--fast` 时另写已请求 Codex Fast。

    视图同步后读取按网关 id 保存的档位，没有保存时说明使用默认值。
    档位集合为空时按来源说明是否发送档位。其他模型的保存值经 `effort.resolve`
    换算后不同时写成“保存值→实际值”。
    """
    level = _effort_text(view.saved_effort(main_model.gateway_id), main_model)
    effort_part = (
        "推理强度为默认值" if level == DEFAULT_EFFORT_TEXT else f"推理强度 {level}"
    )
    fast_part = "，已请求 Codex Fast" if fast else ""
    note(
        f"claudex：本次启动使用 profile {selection.profile}，"
        f"主模型 {selection.main}（{_MAIN_ORIGINS[selection.main_from]}），"
        f"{effort_part}{fast_part}"
    )


def launch(
    config: Config,
    selection: Selection,
    *,
    fast: bool,
    claude_args: Sequence[str],
    gateway_extra: Mapping[str, object] | None = None,
    claude_extra: Mapping[str, object] | None = None,
    saved_at_start: str | None = None,
) -> NoReturn:
    """完成启动的其余各步，最后以 `exec` 换成 `claude`。

    `gateway_extra` 与 `claude_extra` 是启动开头校验过的两份片段（`cli` 在
    `load_config` 之后立即读取，设计 §6.1 第 2 步）；为 None 时在用到的地方读取。
    `saved_at_start` 是启动开头 `absorb_from_view` 读出的保存，同步之前再读一次时
    与它相同的不再处理。

    异常
    ----------
    ClaudexError 的各个派生类
        设计 §6.2 列出的每一种中止。
    """
    claude = claude_binary()
    _check_client_key_helper()
    _check_data_dirs()
    # 会话保存值只是候选，确认运行中的来源之前不写入 profile。
    tentative = _tentative_saved_ref(config, selection, saved_at_start)
    assess_selection = replace(selection, remembered=tentative or selection.remembered)
    _check_keys(config, selection, include_main=assess_selection.remembered is None)
    with lineup.catalog_scope():
        metadata = lineup.static_metadata(config)
        running = process.ensure_running(config, metadata, extra=gateway_extra)
        deadline = process.lineup_deadline(
            running.pid,
            started=running.started,
            rewritten=running.rewritten,
        )
        client = GatewayClient(
            config.port, keys.read_client_key(), keys.read_management_key()
        )
        with lineup.cold_route_scope(
            lambda: process.cold_route_proof(config, running.pid)
        ):
            found = lineup.wait_for_lineup(
                config,
                client,
                deadline=deadline,
                assess=lambda current: _assess_launch(
                    config, assess_selection, current
                ),
            )
    if saved_at_start is not None:
        with view.pending_save(create_lock=False) as pending:
            if pending.model == saved_at_start:
                owner = absorb_saved_model(config, saved_at_start, found=found)
                if (
                    owner is not None
                    and owner[0] == selection.profile
                    and selection.main_from == "main"
                ):
                    selection = replace(selection, remembered=owner[1])
    selection = settle_remembered(selection, found)
    _check_keys(config, selection, include_main=True)
    if found.source_proofs is None:
        raise LaunchError("无法核实模型来源：没有已写入的网关配置")
    for label, _option, ref in _slots(selection):
        if problem := found.source_problem(config, ref):
            raise LaunchError(
                f"{label} {ref}：{problem}", "运行 claudex doctor 核对网关注册"
            )
    _check_lineup(selection, found)
    main_model = _require(found, selection.main)
    if fast and main_model.source_type != "codex":
        note(
            f"claudex：--fast 只向 Codex 来源请求 Fast；主模型 {main_model.ref} 属于 "
            f"{main_model.source_type} 类来源"
        )
    report = view.sync(
        before_rewrite=late_absorber(config, saved_at_start, found=found)
    )
    _report_view(report)
    _announce(selection, main_model, fast=fast)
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
