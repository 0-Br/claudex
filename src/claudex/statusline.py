"""状态栏适配器：`python -P -m claudex.statusline`（设计 §10.1、§10.2）。

适配器读 Claude Code 交给状态栏的 JSON，做两件事。其一，把几个标准字段改成网关
会话的口径，交给使用者自己的渲染器：显示名、按单价结算的费用、换算之后的推理档位、
`rate_limits` 与 `prompt_cache` 里按 Claude 时限推算的三个键；其余字段原样保留，交给
渲染器的 JSON 里没有以 claudex 命名的字段。其二，把 claudex 特有的五项内容（来源、
档位、额度、Fast、费用的口径）显示出来：`extras` 取 `line` 时在渲染器的输出之后另起
一行，取 `slots` 时填进通用的 `slots` 对象交给渲染器。没有渲染器，或者渲染器失败、
超时、没有输出时，以内置的一行代替，特有的内容按 `line` 的办法另起一行。

费用按响应结算：以会话的标识与这次响应的用量判定是不是新的一次响应，结算状态放在
状态目录的 `sessions/` 下。每次运行刷新记录文件、启动设置与结算文件的修改时间；额度
缓存比 60 秒更旧时在后台拉起一次 `claudex quota --refresh`。
"""

import contextlib
import copy
import hashlib
import json
import os
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from claudex import effort, launch, paths, quota
from claudex.config import SUBSCRIPTION_TYPES
from claudex.effort import LEVELS, EffortLevel
from claudex.launch import RecordModel, SessionRecord
from claudex.output import ClaudexError
from claudex.quota import QuotaSnapshot, QuotaWindow

RENDERER_TIMEOUT = 3.0
FIVE_HOUR = 18_000
SEVEN_DAY = 604_800
# 窗口的时长与 5 小时、7 天相差不到十分之一才写进对应的位置
SPAN_TOLERANCE = 0.1
STATE_FILE_MODE = 0o600
# Claude Code 给百万上下文的模型 id 加的后缀
ONE_MILLION_SUFFIX = "[1m]"
_PLACES = (("five_hour", FIVE_HOUR), ("seven_day", SEVEN_DAY))


@dataclass(frozen=True)
class Extra:
    """claudex 特有的内容：来源、档位、额度、Fast 与费用的口径。"""

    source: str
    source_type: str
    effort_asked: EffortLevel | None
    effort_actual: EffortLevel | None
    effort_assured: bool
    windows: tuple[QuotaWindow, ...]
    balance: float | None
    fast: bool
    cost_estimated: bool


# -----------------------------------------------------------------------------
# 小工具


def _dict(value: object) -> dict[str, object]:
    return cast("dict[str, object]", value) if isinstance(value, dict) else {}


def _model_id(payload: dict[str, object]) -> str:
    """输入里的模型 id，去掉末尾的 `[1m]`。

    记录文件以网关里的 id 为键；Claude Code 解析模型时可能自己给 id 加上
    `[1m]`，不去掉就查不到记录。
    """
    model_id = _dict(payload.get("model")).get("id")
    if not isinstance(model_id, str):
        return ""
    return model_id.removesuffix(ONE_MILLION_SUFFIX)


def _record_model(
    payload: dict[str, object], record: SessionRecord
) -> RecordModel | None:
    return record["models"].get(_model_id(payload))


def _efforts(model: RecordModel | None) -> tuple[EffortLevel, ...] | None:
    """模型受支持的档位集合；None 表示没有保证。

    订阅来源上的空集合同样算没有保证：订阅来源的模型不在网关配置里，没有规则
    去掉档位，Claude Code 发出的档位可能到达上游；网关会不会按模型定义夹紧没有
    核实。
    """
    if model is None or model["efforts"] is None:
        return None
    if not model["efforts"] and model["source_type"] in SUBSCRIPTION_TYPES:
        return None
    return tuple(level for level in LEVELS if level in model["efforts"])


def _asked(payload: dict[str, object]) -> EffortLevel | None:
    level = _dict(payload.get("effort")).get("level")
    return cast("EffortLevel", level) if level in LEVELS else None


def _percent(fraction: float) -> str:
    return f"{fraction * 100:.0f}%"


def _marker(window: QuotaWindow) -> str:
    return f"{window.label} {_percent(window.used_fraction)}"


def _place(
    windows: Sequence[QuotaWindow],
) -> tuple[dict[str, QuotaWindow], list[QuotaWindow]]:
    """把窗口分到 `five_hour`、`seven_day` 两个位置，返回放进去的与其余的。

    时长与某个位置相差不到十分之一的窗口归那个位置；一个位置有几个时取已用比例
    最高的一个，其余的与时长不相符、时长未知的窗口都归“其余”，保持原来的次序。
    """
    chosen: dict[str, QuotaWindow] = {}
    for window in windows:
        for name, span in _PLACES:
            if window.span_seconds is None:
                continue
            if abs(window.span_seconds - span) < span * SPAN_TOLERANCE:
                current = chosen.get(name)
                if current is None or window.used_fraction > current.used_fraction:
                    chosen[name] = window
    placed = set(map(id, chosen.values()))
    others = [w for w in windows if id(w) not in placed]
    return chosen, others


def _source_text(info: Extra) -> str:
    return f"{info.source}（{info.source_type}）"


def _effort_text(info: Extra) -> str | None:
    """档位一项：所选与实际不同时写“所选→实际”，没有保证时末尾加问号。"""
    if info.effort_actual is None:
        return None
    differs = info.effort_asked is not None and info.effort_asked != info.effort_actual
    if not differs and info.effort_assured:
        return None
    text = (
        f"{info.effort_asked}→{info.effort_actual}" if differs else info.effort_actual
    )
    return text if info.effort_assured else f"{text}?"


# -----------------------------------------------------------------------------
# 公开的几个函数


def rewrite(
    payload: dict[str, object],
    record: SessionRecord,
    cost: float | None,
    *,
    limits: tuple[QuotaWindow, ...] = (),
) -> dict[str, object]:
    """改写交给渲染器的 JSON 里设计 §10.1 列出的几处，其余原样；`payload` 不变。

    参数
    ----------
    payload : dict[str, object]
        Claude Code 给状态栏的输入。
    record : SessionRecord
        这次启动的记录文件。
    cost : float | None
        结算出的费用；会话里还没有计得出费用的响应时为 None，这时去掉费用字段。
    limits : tuple[QuotaWindow, ...]
        要写进 `rate_limits` 的窗口；为空时去掉 `rate_limits`。
    """
    result = copy.deepcopy(payload)
    model = _record_model(payload, record)
    if model is not None and isinstance(result.get("model"), dict):
        _dict(result["model"])["display_name"] = model["name"]
    cost_map = result.get("cost")
    if isinstance(cost_map, dict):
        if cost is None:
            _dict(cost_map).pop("total_cost_usd", None)
        else:
            _dict(cost_map)["total_cost_usd"] = cost
    efforts = _efforts(model)
    asked = _asked(payload)
    if efforts == ():
        result.pop("effort", None)
    elif efforts is not None and asked is not None:
        _dict(result["effort"])["level"] = effort.resolve(asked, efforts)
    result.pop("rate_limits", None)
    chosen, _others = _place(limits)
    if chosen:
        rate_limits: dict[str, object] = {}
        for name, _span in _PLACES:
            window = chosen.get(name)
            if window is None:
                continue
            entry: dict[str, object] = {"used_percentage": window.used_fraction * 100}
            if window.resets_at is not None:
                entry["resets_at"] = window.resets_at
            rate_limits[name] = entry
        result["rate_limits"] = rate_limits
    prompt_cache = result.get("prompt_cache")
    if isinstance(prompt_cache, dict):
        for key in ("warm", "ttl", "expires_at"):
            _dict(prompt_cache).pop(key, None)
    return result


def extra(
    payload: dict[str, object],
    record: SessionRecord,
    quota: QuotaSnapshot | None,
    *,
    cost_estimated: bool,
) -> Extra:
    """算出 claudex 特有的内容。

    实际的档位没有保证，指档位集合取不到（订阅来源上的空集合也算，见 `_efforts`），
    或者来源是订阅来源而所选的档位不受支持又不高于最高档（要靠网关自己的夹紧）。
    """
    model = _record_model(payload, record)
    source = model["source"] if model is not None else "未知"
    source_type = model["source_type"] if model is not None else "未知"
    efforts = _efforts(model)
    asked = _asked(payload)
    actual = None if asked is None else effort.resolve(asked, efforts)
    assured = efforts is not None
    if efforts and asked is not None and source_type in SUBSCRIPTION_TYPES:
        top = effort.highest(efforts)
        above_top = top is not None and LEVELS.index(asked) > LEVELS.index(top)
        if asked not in efforts and not above_top:
            assured = False
    windows: tuple[QuotaWindow, ...] = ()
    balance = None
    if quota is not None and model is not None:
        if source_type in SUBSCRIPTION_TYPES:
            windows = _windows_for(quota, source, _model_id(payload))
        balance = _balance_for(quota, source)
    return Extra(
        source=source,
        source_type=source_type,
        effort_asked=asked,
        effort_actual=actual,
        effort_assured=assured,
        windows=windows,
        balance=balance,
        fast=record["fast"] and source_type == "codex",
        cost_estimated=cost_estimated,
    )


def _windows_for(
    snapshot: QuotaSnapshot, source: str, gateway_id: str
) -> tuple[QuotaWindow, ...]:
    return quota.windows_for(snapshot, source, gateway_id)


def _balance_for(snapshot: QuotaSnapshot, source: str) -> float | None:
    return quota.balance_for(snapshot, source)


def format_extra(info: Extra) -> str:
    """附加行：以 `claudex` 起头，依次写出各项，没有内容的项不写。"""
    parts = [_source_text(info)]
    effort_text = _effort_text(info)
    if effort_text is not None:
        parts.append(effort_text)
    parts.extend(_marker(w) for w in info.windows)
    if info.balance is not None:
        parts.append(f"余额 ${info.balance:.2f}")
    if info.fast:
        parts.append("Fast")
    if info.cost_estimated:
        parts.append("费用为估算")
    return "claudex " + " · ".join(parts)


def to_slots(info: Extra) -> dict[str, object]:
    """照设计 §10.1 的表填 `slots` 的四个键，没有内容的键不写。"""
    slots: dict[str, object] = {}
    after_model = [t for t in (_effort_text(info), "Fast" if info.fast else None) if t]
    if after_model:
        slots["after_model"] = after_model
    chosen, others = _place(info.windows)
    after_limits: list[str] = []
    if chosen:
        slots["limits_label"] = _source_text(info)
    else:
        after_limits.append(_source_text(info))
    after_limits.extend(_marker(w) for w in others)
    if info.balance is not None:
        after_limits.append(f"余额 ${info.balance:.2f}")
    if after_limits:
        slots["after_limits"] = after_limits
    if info.cost_estimated:
        slots["cost_prefix"] = "≈"
    return slots


# -----------------------------------------------------------------------------
# 费用的结算


def _state_file(session_id: str) -> Path:
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:16]
    return paths.sessions_dir() / f"{launch.COST_PREFIX}{digest}.json"


def _response_cost(model: RecordModel | None, usage: dict[str, object]) -> float | None:
    """一次响应的费用；模型没有单价时为 None。缓存的单价缺失时按输入的单价计。"""
    if model is None or model["price"] is None:
        return None
    price = model["price"]
    unit_in = price["input"] or 0.0
    units = {
        "input_tokens": unit_in,
        "output_tokens": price["output"] or 0.0,
        "cache_read_input_tokens": price["cache_read"]
        if price["cache_read"] is not None
        else unit_in,
        "cache_creation_input_tokens": price["cache_write"]
        if price["cache_write"] is not None
        else unit_in,
    }
    total = 0.0
    for key, unit in units.items():
        count = usage.get(key)
        if isinstance(count, int | float) and not isinstance(count, bool):
            total += count * unit
    return total


def settle(
    payload: dict[str, object], record: SessionRecord
) -> tuple[float | None, bool]:
    """结算主对话的费用，返回到目前为止的费用与费用里有没有按标价折算的部分。

    模型 id 与这次响应的用量（`context_window.current_usage`）与上一次结算的不同，
    才算新的一次响应；会话里还没有一次计得出费用的响应时费用为 None。指纹不含
    `total_input_tokens` 与 `total_output_tokens` 两个累计：它们是否包括 subagent
    的用量、会话接回之后是否重新起算都没有读数，累计数单独变化时若算作新的响应，
    同一次响应会被重复结算。
    """
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return None, False
    path = _state_file(session_id)
    state: dict[str, object] = {}
    with contextlib.suppress(OSError, json.JSONDecodeError):
        state = _dict(json.loads(path.read_text(encoding="utf-8")))
    total = state.get("total")
    total_value = float(total) if isinstance(total, int | float) else None
    estimated = state.get("estimated") is True
    window = _dict(payload.get("context_window"))
    usage = window.get("current_usage")
    if isinstance(usage, dict):
        fingerprint = json.dumps([_model_id(payload), usage], sort_keys=True)
        if fingerprint != state.get("last"):
            model = _record_model(payload, record)
            cost = _response_cost(model, _dict(usage))
            if cost is not None:
                total_value = (total_value or 0.0) + cost
                estimated = estimated or (
                    model is not None and model["source_type"] != "openrouter"
                )
            _write_state(
                path,
                {"last": fingerprint, "total": total_value, "estimated": estimated},
            )
    # 每次结算都刷新修改时间，使会话还在用的结算文件不被七天的清理删去
    with contextlib.suppress(OSError):
        os.utime(path)
    return total_value, estimated


def _write_state(path: Path, content: dict[str, object]) -> None:
    directory = paths.ensure_private_dir(path.parent)
    temporary = directory / f".{path.name}.{os.getpid()}.tmp"
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, STATE_FILE_MODE
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(content, stream)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


# -----------------------------------------------------------------------------
# 运行


def _spawn_refresh() -> None:
    """在后台拉起一次额度的刷新，不等待它。

    `-P` 使当前目录（适配器继承来的，没有核实是哪里）不进入 `sys.path`，理由同
    `launch.statusline_command`。
    """
    subprocess.Popen(
        [sys.executable, "-P", "-m", "claudex.cli", "quota", "--refresh"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _maybe_refresh(record: SessionRecord, snapshot: QuotaSnapshot | None) -> None:
    """额度缓存比 60 秒更旧时拉起一次刷新；60 秒之内至多拉起一次。"""
    types = {model["source_type"] for model in record["models"].values()}
    if not types & set(quota.QUOTA_TYPES):
        return
    now = time.time()
    if snapshot is not None and now - snapshot.written_at <= quota.CACHE_MAX_AGE:
        return
    marker = paths.quota_lock_file()
    with contextlib.suppress(OSError):
        if now - marker.stat().st_mtime < quota.CACHE_MAX_AGE:
            return
    paths.ensure_private_dir(marker.parent)
    marker.touch()
    os.utime(marker)
    _spawn_refresh()


def _builtin_line(payload: dict[str, object]) -> str:
    parts = [str(_dict(payload.get("model")).get("display_name") or "claudex")]
    level = _dict(payload.get("effort")).get("level")
    if isinstance(level, str):
        parts.append(level)
    cost = _dict(payload.get("cost")).get("total_cost_usd")
    if isinstance(cost, int | float) and not isinstance(cost, bool):
        parts.append(f"${cost:.2f}")
    return " · ".join(parts)


def _run_renderer(command: str, text: str) -> tuple[str | None, str | None]:
    """运行渲染器，返回输出或者失败的原因。"""
    try:
        result = subprocess.run(
            ["/bin/sh", "-c", command],
            input=text,
            capture_output=True,
            text=True,
            timeout=RENDERER_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None, f"渲染器在 {RENDERER_TIMEOUT:g} 秒之内没有结束"
    except OSError as error:
        return None, f"渲染器运行不了：{error}"
    if result.returncode != 0:
        return None, f"渲染器以退出码 {result.returncode} 结束"
    if not result.stdout.strip():
        return None, "渲染器没有输出"
    return result.stdout, None


def _touch(record_path: Path) -> None:
    with contextlib.suppress(OSError):
        os.utime(record_path)
    with contextlib.suppress(OSError, ClaudexError):
        os.utime(launch.settings_path_for(record_path))


def main() -> int:
    """状态栏适配器的入口：读标准输入，写状态栏的内容。"""
    try:
        loaded: object = json.loads(sys.stdin.read())
    except json.JSONDecodeError:
        loaded = {}
    payload = _dict(loaded)
    record_file = os.environ.get(launch.SESSION_FILE_ENV)
    try:
        if not record_file:
            raise ClaudexError("没有 CLAUDEX_SESSION_FILE")
        record = launch.load_record(Path(record_file))
    except ClaudexError as error:
        sys.stderr.write(f"claudex：状态栏读不到记录文件（{error.message}）\n")
        sys.stdout.write(_builtin_line(payload))
        return 0
    record_path = Path(record_file)
    _touch(record_path)
    cost, estimated = settle(payload, record)
    snapshot = quota.load_cache()
    _maybe_refresh(record, snapshot)
    info = extra(payload, record, snapshot, cost_estimated=estimated)
    slots_mode = record["extras"] == "slots"
    rendered_input = rewrite(
        payload, record, cost, limits=info.windows if slots_mode else ()
    )
    if slots_mode:
        slots = to_slots(info)
        if slots:
            rendered_input["slots"] = slots
    renderer = record["renderer"]
    output: str | None = None
    if renderer:
        output, reason = _run_renderer(renderer, json.dumps(rendered_input))
        if reason is not None:
            sys.stderr.write(f"claudex：{reason}，以内置的一行代替\n")
    if output is None:
        sys.stdout.write(f"{_builtin_line(rendered_input)}\n{format_extra(info)}")
    elif slots_mode:
        sys.stdout.write(output)
    else:
        sys.stdout.write(f"{output.rstrip(chr(10))}\n{format_extra(info)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
