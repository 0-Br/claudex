"""状态栏适配器：`python -P -m claudex.statusline`（设计 §10.1、§10.2）。

适配器读 Claude Code 交给状态栏的 JSON，做两件事。其一，把几个标准字段改成网关
会话的口径，交给使用者自己的渲染器：显示名、按单价结算的费用、换算之后的推理档位、
`rate_limits` 与 `prompt_cache` 里按 Claude 时限推算的三个键；其余字段原样保留，交给
渲染器的 JSON 里没有以 claudex 命名的字段。其二，把 claudex 特有的五项内容（来源、
档位、额度、Fast、费用的口径）显示出来：`extras` 取 `line` 时在渲染器的输出之后另起
一行，取 `slots` 时填进通用的 `slots` 对象交给渲染器。没有渲染器，或者渲染器失败、
超时、没有输出时，以内置的一行代替，特有的内容按 `line` 的办法另起一行。

费用只以主对话转录中已完成的响应为依据。状态目录的 `sessions/` 下保留增量游标和
结算所需的元数据，不保存消息、工具正文或凭据。每次运行刷新所用文件的修改时间；
额度缓存超过有效期时后台请求刷新。
"""

import contextlib
import copy
import fcntl
import hashlib
import json
import math
import os
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import BinaryIO, Literal, NamedTuple, cast

from claudex import effort, launch, paths, quota
from claudex.config import SUBSCRIPTION_TYPES
from claudex.effort import LEVELS, EffortLevel
from claudex.launch import RecordModel, SessionRecord
from claudex.output import ClaudexError
from claudex.quota import QuotaSnapshot, QuotaWindow, balance_for, windows_for

RENDERER_TIMEOUT = 3.0
FIVE_HOUR = 18_000
SEVEN_DAY = 604_800
# 窗口的时长与 5 小时、7 天相差不到十分之一才写入对应的位置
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
    cost_partial: bool = False
    quota_old_at: int | None = None
    quota_unavailable: bool = False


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
    """把窗口分到 `five_hour`、`seven_day` 两个位置，返回放入的与其余的。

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
    """来源标签只写来源名，不写来源类型（设计 0.5 1.6 第 1 条）。"""
    return info.source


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
        要写入 `rate_limits` 的窗口；为空时去掉 `rate_limits`。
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
    elif cost is not None:
        result["cost"] = {"total_cost_usd": cost}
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
    cost_partial: bool = False,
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
    quota_old_at = None
    quota_unavailable = False
    item = quota.items.get(source) if quota is not None and model is not None else None
    if (
        quota is not None
        and item is not None
        and item.source == source
        and item.source_type == source_type
    ):
        if source_type in SUBSCRIPTION_TYPES:
            windows = windows_for(quota, source, _model_id(payload))
        balance = balance_for(quota, source)
        if item.failure is not None:
            if item.read_at is not None and (windows or balance is not None):
                quota_old_at = item.read_at
            else:
                windows, balance = (), None
                quota_unavailable = True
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
        cost_partial=cost_partial,
        quota_old_at=quota_old_at,
        quota_unavailable=quota_unavailable,
    )


def _quota_marker(info: Extra) -> str | None:
    """以最近成功读取的时刻标明旧额度。"""
    if info.quota_old_at is not None:
        read_at = time.strftime("%m-%d %H:%M", time.localtime(info.quota_old_at))
        return f"额度旧值（读取于 {read_at}）"
    return "未取得当前额度" if info.quota_unavailable else None


def format_extra(info: Extra) -> str:
    """附加行：以 `claudex` 起头，依次写出各项，没有内容的项不写。"""
    parts = [_source_text(info)]
    effort_text = _effort_text(info)
    if effort_text is not None:
        parts.append(effort_text)
    parts.extend(_marker(w) for w in info.windows)
    if info.balance is not None:
        parts.append(f"余额 ${info.balance:.2f}")
    status = _quota_marker(info)
    if status is not None:
        parts.append(status)
    if info.fast:
        parts.append("Fast 已请求")
    if info.cost_estimated:
        parts.append("费用为估算（部分）" if info.cost_partial else "费用为估算")
    return "claudex " + " · ".join(parts)


def to_slots(info: Extra) -> dict[str, object]:
    """照设计 §10.1 的表填 `slots` 的四个键，没有内容的键不写。"""
    slots: dict[str, object] = {}
    after_model = [
        t for t in (_effort_text(info), "Fast 已请求" if info.fast else None) if t
    ]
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
    status = _quota_marker(info)
    if status is not None:
        after_limits.append(status)
    if after_limits:
        slots["after_limits"] = after_limits
    if info.cost_estimated:
        slots["cost_prefix"] = "≈（部分）" if info.cost_partial else "≈"
    return slots


# -----------------------------------------------------------------------------
# 费用的结算


def _state_file(session_id: str) -> Path:
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:16]
    return paths.sessions_dir() / f"{launch.COST_PREFIX}{digest}.json"


_USAGE_FIELDS = (
    ("input_tokens", "input"),
    ("output_tokens", "output"),
    ("cache_read_input_tokens", "cache_read"),
    ("cache_creation_input_tokens", "cache_write"),
)
_COMPLETED = ("end_turn", "tool_use", "max_tokens")
_MAIN_REQUEST = "repl_main_thread"
_METER_VERSION = 2
type _Request = tuple[str, str, float | None]


class _Signature(NamedTuple):
    """同一请求的完成块必须给出一致的响应与用量。"""

    model: str
    message: str
    reason: str
    counts: tuple[int, ...]


class _Block(NamedTuple):
    """相邻内容块的关联依据；空引用表示尚未解决的歧义。"""

    reference: str
    position: int | None
    signature: _Signature
    new_request: bool = False


type _Charge = tuple[_Signature | Literal["conflict"] | None, float | None, bool]
_CONFLICT: _Charge = ("conflict", None, True)


@dataclass
class _Meter:
    """每个请求至多结算一笔。只保存身份、用量与报价结果，不保存正文。"""

    offset: int = 0
    requests: dict[str, _Request] = field(default_factory=dict)
    groups: dict[str, _Charge] = field(default_factory=dict)
    outstanding: set[str] = field(default_factory=set)
    last: _Block | None = None
    anchor_at: int = 0
    anchor: str = ""
    incomplete_file: bool = False

    def finish_blocks(self) -> None:
        """不再连续的无归属块不能由后来的其他响应补签。"""
        if self.last is not None and not self.last.reference:
            self.incomplete_file = True
        self.last = None


def _timestamp(value: object) -> float | None:
    """只认带时区的转录时刻。"""
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.timestamp() if stamp.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def _session_start() -> float | None:
    """读取 claudex 交给本次客户端进程的启动时刻。"""
    try:
        moment = float(os.environ.get(launch.SESSION_STARTED_ENV, ""))
    except ValueError:
        return None
    return moment if math.isfinite(moment) and moment > 0 else None


def _response_cost(
    model: RecordModel | None, counts: tuple[int, ...]
) -> tuple[float | None, bool]:
    """独立结算四类用量；没有对应单价的实际用量不回填。"""
    prices = model["price"] if model is not None else None
    parts: list[float] = []
    partial = False
    for count, (_, key) in zip(counts, _USAGE_FIELDS, strict=True):
        if not count:
            continue
        price = prices.get(key) if prices is not None else None
        if not isinstance(price, int | float) or isinstance(price, bool):
            partial = True
            continue
        try:
            amount = count * price
        except OverflowError:
            partial = True
            continue
        if price >= 0 and math.isfinite(amount):
            parts.append(amount)
        else:
            partial = True
    return math.fsum(parts) if parts else None, partial


def _usage(message: dict[str, object]) -> tuple[int, ...] | None:
    """只接受含四类非负整数用量的应答；不将缺失字段视为零。"""
    raw = _dict(message.get("usage"))
    counts: list[int] = []
    for key, _ in _USAGE_FIELDS:
        count = raw.get(key)
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            return None
        counts.append(count)
    return tuple(counts)


def _request_row(meter: _Meter, entry: dict[str, object]) -> None:
    """记录候选请求；同一 ID 的请求事实矛盾时撤销已有结算。"""
    key = entry.get("id")
    if not isinstance(key, str) or not key:
        meter.outstanding.clear()
        return
    meter.outstanding.add(key)
    source = entry.get("querySource")
    kind = (
        _MAIN_REQUEST
        if source == _MAIN_REQUEST
        else ("auxiliary" if isinstance(source, str) and source else "")
    )
    model = _dict(entry.get("params")).get("model")
    value = (
        kind,
        model.removesuffix(ONE_MILLION_SUFFIX) if isinstance(model, str) else "",
        _timestamp(entry.get("timestamp")),
    )
    previous = meter.requests.setdefault(key, value)
    if previous != value:
        meter.requests[key] = ("", "", None)
        if key in meter.groups:
            meter.groups[key] = _CONFLICT


def _block_index(entry: dict[str, object]) -> int | None:
    index = entry.get("apiBlockIndex")
    return index if type(index) is int and index >= 0 else None


def _response_identity(
    meter: _Meter,
    entry: dict[str, object],
    model: str,
    message_id: str,
    response_at: float | None,
    continuous: bool,
) -> str:
    """优先用明确引用。不能排除其他请求时不按最后一个请求推定。"""
    reference = entry.get("requestRef")
    if isinstance(reference, str) and reference:
        return reference
    request_id = entry.get("requestId")
    if isinstance(request_id, str) and request_id in meter.requests:
        _, expected, start = meter.requests[request_id]
        if (
            model == expected
            and start is not None
            and response_at is not None
            and start <= response_at
        ):
            return request_id
        return ""
    if not message_id or not model or response_at is None:
        return ""
    last = meter.last
    if last is not None:
        if continuous:
            return last.reference
        if not meter.outstanding and last.signature.model == model:
            return last.reference
        # 复用消息 ID 需要新的请求边界；单独重复序号零也可能只是重复记录。
        if (
            last.signature.model == model
            and last.signature.message == message_id
            and not (last.new_request and _block_index(entry) == 0)
        ):
            return ""
    candidates: list[str] = []
    for key in meter.outstanding:
        _, expected, start = meter.requests[key]
        if expected == model and start is not None and start <= response_at:
            candidates.append(key)
    return candidates[0] if len(candidates) == 1 else ""


def _apply_response(
    meter: _Meter,
    entry: dict[str, object],
    record: SessionRecord,
    since: float | None,
) -> None:
    if any(
        entry.get(key) for key in ("isSidechain", "isSynthetic", "isApiErrorMessage")
    ):
        return
    message = _dict(entry.get("message"))
    raw_model = message.get("model")
    if raw_model == "<synthetic>":
        return
    model_id = (
        raw_model.removesuffix(ONE_MILLION_SUFFIX) if isinstance(raw_model, str) else ""
    )
    raw_id = message.get("id")
    message_id = raw_id if isinstance(raw_id, str) else ""
    response_at = _timestamp(entry.get("timestamp"))
    index = _block_index(entry)
    last = meter.last
    continuous = (
        last is not None
        and last.position is not None
        and index == last.position + 1
        and bool(message_id)
        and last.signature.message == message_id
        and last.signature.model == model_id
    )
    key = _response_identity(
        meter, entry, model_id, message_id, response_at, continuous
    )
    request = meter.requests.get(key)
    if request is not None and request[0] == "auxiliary":
        meter.outstanding.discard(key)
        meter.finish_blocks()
        return
    reason = message.get("stop_reason")
    stop_reason = reason if isinstance(reason, str) else ""
    counts = _usage(message)
    completed = stop_reason in _COMPLETED
    prior = meter.groups.get(key)
    if (
        not completed
        or counts is None
        or not model_id
        or (message.get("content") and not any(counts[1:]))
    ):
        # 有输出块而只收到普通输入时，可能仍是开头的预估。
        if key and (completed or (counts and any(counts))):
            if prior is None:
                meter.groups[key] = (None, None, True)
            elif completed and prior[0] is not None:
                meter.groups[key] = _CONFLICT
        elif completed and counts and any(counts):
            meter.incomplete_file = True
        return
    signature = _Signature(model_id, message_id, stop_reason, counts)
    if not continuous or last is None or signature != last.signature:
        meter.finish_blocks()
    if key or any(counts):
        meter.last = _Block(key, index, signature)
    if not key:
        return
    meter.outstanding.discard(key)
    if prior is not None and prior[0] is not None:
        if prior[0] != signature:
            meter.groups[key] = _CONFLICT
        return
    known = (
        request is not None
        and request[0] == _MAIN_REQUEST
        and request[1] == model_id
        and request[2] is not None
        and since is not None
        and response_at is not None
        and since <= request[2] <= response_at
    )
    amount, partial = _response_cost(
        record["models"].get(model_id) if known else None, counts
    )
    meter.groups[key] = (signature, amount, partial)


def _decode_row(line: bytes) -> dict[str, object] | None:
    """空白行不影响统计，无法解析的非空行表示可能遗漏用量。"""
    try:
        return _dict(json.loads(line)) or None
    except (ValueError, RecursionError):
        return None if line.strip() else {}


def _anchor(entry: dict[str, object] | None) -> str:
    """用末行的标识与计量元数据识别截断后重新写入，不散列正文。"""
    if entry is None:
        return "invalid"
    keys = (
        "type",
        "sessionId",
        "uuid",
        "id",
        "requestRef",
        "requestId",
        "timestamp",
        "querySource",
    )
    values = {key: value for key in keys if isinstance(value := entry.get(key), str)}
    message = _dict(entry.get("message"))
    detail = [
        value if isinstance(value, str) else None
        for value in (
            message.get("id"),
            message.get("model"),
            message.get("stop_reason"),
            _dict(entry.get("params")).get("model"),
        )
    ]
    counts = _usage(message)
    flags = [
        bool(entry.get(key))
        for key in ("isSidechain", "isSynthetic", "isApiErrorMessage")
    ]
    proof = [
        values,
        detail,
        counts,
        flags,
        bool(message.get("content")),
        _block_index(entry),
    ]
    return hashlib.sha256(
        json.dumps(proof, ensure_ascii=True).encode("ascii")
    ).hexdigest()


def _advance_meter(
    stream: BinaryIO,
    meter: _Meter,
    session_id: str,
    record: SessionRecord,
) -> None:
    """只消费已经写完的 JSONL 行；遇到未完成的尾行时保留旧位置。"""
    previous = meter.offset
    stream.seek(previous)
    since = _session_start()
    entry = None
    while line := stream.readline():
        if not line.endswith(b"\n"):
            break
        entry = _decode_row(line)
        meter.anchor_at = meter.offset
        meter.offset = stream.tell()
        if entry is None:
            meter.incomplete_file = True
            continue
        if entry.get("sessionId") != session_id or entry.get("isSidechain"):
            continue
        kind = entry.get("type")
        if kind == "user":
            meter.finish_blocks()
            meter.outstanding.clear()
        elif kind == "api-request":
            # 后续请求可以先于上一次响应的最后几个块写入。
            if meter.last is not None:
                if meter.last.reference:
                    meter.last = meter.last._replace(new_request=True)
                else:
                    meter.finish_blocks()
            _request_row(meter, entry)
        elif kind == "assistant":
            _apply_response(meter, entry, record, since)
    if meter.offset != previous:
        meter.anchor = _anchor(entry)


def _cached_request(raw: object) -> _Request:
    if not isinstance(raw, list):
        raise ValueError("结算请求应为列表")
    source, model, moment = cast("list[object]", raw)
    if not isinstance(source, str) or not isinstance(model, str):
        raise ValueError("结算请求缺少主对话或模型标识")
    if moment is not None and (
        not isinstance(moment, int | float)
        or isinstance(moment, bool)
        or not math.isfinite(moment)
    ):
        raise ValueError("结算请求的时刻无效")
    return source, model, moment


def _cached_signature(raw: object) -> _Signature:
    """从派生缓存恢复用于逐字段比较的响应，不接受缺失或越界的用量。"""
    if not isinstance(raw, list):
        raise ValueError("结算响应的格式无效")
    model, message, reason, counts = cast("list[object]", raw)
    if (
        not isinstance(model, str)
        or not isinstance(message, str)
        or not isinstance(reason, str)
        or reason not in _COMPLETED
        or not isinstance(counts, list)
        or len(counts) != len(_USAGE_FIELDS)
        or any(type(n) is not int or n < 0 for n in counts)
    ):
        raise ValueError("结算响应的身份或用量无效")
    return _Signature(model, message, reason, tuple(counts))


def _cached_block(raw: object) -> _Block | None:
    """只有相邻块可以利用上一轮保留的序号。"""
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ValueError("结算内容块应为列表")
    reference, index, signature, new_request = cast("list[object]", raw)
    if (
        not isinstance(reference, str)
        or not isinstance(new_request, bool)
        or (index is not None and (type(index) is not int or index < 0))
    ):
        raise ValueError("结算内容块的标识或序号无效")
    return _Block(reference, index, _cached_signature(signature), new_request)


def _cached_charge(raw: object) -> _Charge:
    """保留已核实的历史金额，不使用接续后的价目重算。"""
    if not isinstance(raw, list):
        raise ValueError("结算应答应为列表")
    signature, amount, partial = cast("list[object]", raw)
    if not isinstance(partial, bool):
        raise ValueError("结算应答的覆盖标记无效")
    if signature is None or signature == "conflict":
        if amount is not None or not partial:
            raise ValueError("未核实的应答不能带有金额")
        return _CONFLICT if signature else (None, None, True)
    if amount is not None and (
        not isinstance(amount, int | float)
        or isinstance(amount, bool)
        or not math.isfinite(amount)
        or amount < 0
    ):
        raise ValueError("结算金额无效")
    return _cached_signature(signature), amount, partial


def _load_meter(path: Path, stream: BinaryIO, info: os.stat_result) -> _Meter:
    """复用同一份转录的游标；旧快照、截短、替换或损坏时重新核对。"""
    try:
        data = _dict(json.loads(path.read_text(encoding="utf-8")))
        offset = data.get("offset")
        anchor_at = data.get("anchor_at")
        if (
            data.get("version") != _METER_VERSION
            or data.get("file") != [info.st_dev, info.st_ino]
            or not isinstance(offset, int)
            or not isinstance(anchor_at, int)
            or not 0 <= anchor_at <= offset <= info.st_size
        ):
            return _Meter()
        stream.seek(anchor_at)
        if offset and _anchor(_decode_row(stream.read(offset - anchor_at))) != data.get(
            "anchor"
        ):
            return _Meter()
        if not isinstance(data.get("requests"), dict) or not isinstance(
            data.get("groups"), dict
        ):
            return _Meter()
        requests = {
            key: _cached_request(raw) for key, raw in _dict(data["requests"]).items()
        }
        groups = {
            key: _cached_charge(raw) for key, raw in _dict(data["groups"]).items()
        }
        outstanding = data["outstanding"]
        if not isinstance(outstanding, list) or not all(
            isinstance(k, str) and k in requests for k in outstanding
        ):
            return _Meter()
        return _Meter(
            offset=offset,
            requests=requests,
            groups=groups,
            outstanding=set(outstanding),
            last=_cached_block(data["last"]),
            anchor_at=anchor_at,
            anchor=cast("str", data["anchor"]),
            incomplete_file=data.get("incomplete_file") is True,
        )
    except (OSError, OverflowError, ValueError, TypeError, KeyError):
        return _Meter()


def _settle_file(
    path: Path, transcript: Path, session_id: str, record: SessionRecord
) -> tuple[float | None, bool]:
    """在原子更新同一份累计前持有目录锁，避免并发丢失游标或结算。"""
    directory = paths.ensure_private_dir(path.parent)
    lock = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with transcript.open("rb") as stream:
            info = os.fstat(stream.fileno())
            meter = _load_meter(path, stream, info)
            previous = meter.offset
            _advance_meter(stream, meter, session_id, record)
        if meter.offset != previous or meter.offset == 0 or not path.exists():
            _write_state(
                path,
                {
                    "version": _METER_VERSION,
                    "file": [info.st_dev, info.st_ino],
                    "offset": meter.offset,
                    "anchor_at": meter.anchor_at,
                    "anchor": meter.anchor,
                    "requests": meter.requests,
                    "groups": meter.groups,
                    "outstanding": sorted(meter.outstanding),
                    "last": meter.last,
                    "incomplete_file": meter.incomplete_file,
                },
            )
        else:
            os.utime(path)
        parts = [amount for _, amount, _ in meter.groups.values() if amount is not None]
        pending = meter.last is not None and not meter.last.reference
        partial = (
            meter.incomplete_file
            or pending
            or any(flag for _, _, flag in meter.groups.values())
        )
        return math.fsum(parts) if parts else None, partial
    finally:
        os.close(lock)


def settle(
    payload: dict[str, object], record: SessionRecord
) -> tuple[float | None, bool]:
    """按主转录中的完成响应结算，返回可核实金额与是否存在未计部分。"""
    session_id = payload.get("session_id")
    raw_path = payload.get("transcript_path")
    if (
        not isinstance(session_id, str)
        or not session_id
        or not isinstance(raw_path, str)
    ):
        return None, False
    transcript = Path(raw_path)
    if transcript.name != f"{session_id}.jsonl" or not transcript.is_file():
        return None, False
    try:
        return _settle_file(_state_file(session_id), transcript, session_id, record)
    except (OSError, OverflowError, UnicodeError):
        # 转录、缓存或数值无法读取时，仍渲染其余字段，不采用客户端估价。
        return None, False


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
    """在后台启动一次额度的刷新，不等待它。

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
    """额度缓存比 60 秒更旧时启动一次刷新；60 秒之内至多启动一次。"""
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


def _builtin_line(payload: dict[str, object], *, partial: bool = False) -> str:
    parts = [str(_dict(payload.get("model")).get("display_name") or "claudex")]
    level = _dict(payload.get("effort")).get("level")
    if isinstance(level, str):
        parts.append(level)
    cost = _dict(payload.get("cost")).get("total_cost_usd")
    if isinstance(cost, int | float) and not isinstance(cost, bool):
        suffix = "（部分）" if partial else ""
        parts.append(f"≈${cost:.2f}{suffix}")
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
        return None, f"渲染器未在 {RENDERER_TIMEOUT:g} 秒内结束"
    except OSError as error:
        return None, f"无法运行渲染器：{error}"
    if result.returncode != 0:
        return None, f"渲染器以退出码 {result.returncode} 结束"
    if not result.stdout.strip():
        return None, "渲染器无输出"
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
            raise ClaudexError("未设置 CLAUDEX_SESSION_FILE")
        record = launch.load_record(Path(record_file))
    except ClaudexError as error:
        sys.stderr.write(f"claudex：状态栏无法读取记录文件（{error.message}）\n")
        _dict(payload.get("cost")).pop("total_cost_usd", None)
        sys.stdout.write(_builtin_line(payload))
        return 0
    record_path = Path(record_file)
    _touch(record_path)
    cost, partial = settle(payload, record)
    snapshot = quota.load_cache()
    _maybe_refresh(record, snapshot)
    info = extra(
        payload, record, snapshot, cost_estimated=cost is not None, cost_partial=partial
    )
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
        builtin = _builtin_line(rendered_input, partial=partial)
        sys.stdout.write(
            f"{builtin}\n{format_extra(replace(info, cost_estimated=False))}"
        )
    elif slots_mode:
        sys.stdout.write(output)
    else:
        sys.stdout.write(f"{output.rstrip(chr(10))}\n{format_extra(info)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
