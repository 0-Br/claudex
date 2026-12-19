"""订阅额度与余额的读取与缓存（设计 §10.3）。

Codex 来源的用量窗口与 credits、Antigravity 来源按桶的额度，经网关的管理接口以已存
的凭据代发请求取得；网关在凭据清单里按模型记下的额度信号一并读出。`openrouter` 类
来源的账户余额直连 OpenRouter 取得。

结果写入状态目录的额度缓存，每个来源带最近一次成功读取的时刻；某个来源失败时
保留上一次成功的数据，并记下失败的类别与时刻。缓存与输出里没有账户标识与 key。
同一时刻只有一个刷新：刷新在一把不等待的锁之下进行，拿不到锁时直接返回现有的缓存。

上游的地址、请求与应答的键取自真实应答的读数：Codex 的 `rate_limit` 两个窗口与
`credits` 对象（读其中的 `balance`，数或数字字符串都认）；Antigravity 的
`groups[].buckets[]`，组带 `displayName`，桶的键是 `bucketId`、`displayName`、
`remainingFraction`、`resetTime`（ISO）与 `window`（`5h` 或 `weekly`），桶里没有
模型 id。逐模型信号里的重置时刻没有读数作依据，取不到时不显示。重置时刻已经过去
的窗口不交给状态栏。
"""

import contextlib
import fcntl
import http.client
import json
import os
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from typing import Literal, cast

from claudex import keys, paths
from claudex.config import Config, Source
from claudex.gateway.client import GatewayClient
from claudex.output import ClaudexError, GatewayError

# 网关凭据清单里一项的状态，见 `credential_state`
type CredentialState = Literal["usable", "cooling", "disabled", "sign_in", "error"]

CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
# 同一个接口的几个域名，依次尝试
ANTIGRAVITY_QUOTA_URLS: tuple[str, ...] = (
    "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary",
    "https://daily-cloudcode-pa.sandbox.googleapis.com/v1internal:retrieveUserQuotaSummary",
    "https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary",
)
ANTIGRAVITY_USER_AGENT = (
    "antigravity/cli/1.0.13 (aidev_client; os_type=linux; arch=x86_64)"
)
OPENROUTER_CREDITS_URL = "https://openrouter.ai/api/v1/credits"
QUOTA_TYPES = ("codex", "antigravity", "openrouter")
REQUEST_TIMEOUT = 15.0
# 缓存比这更旧时，状态栏在后台启动一次刷新
CACHE_MAX_AGE = 60
CACHE_FILE_MODE = 0o600
HTTP_OK = 200
HTTP_TOO_MANY = 429
_NAMED_WINDOWS = {"hourly": 3600, "daily": 86_400, "weekly": 604_800}
# 取不到窗口长度时的标签（设计 0.5 1.7）
PRIMARY_LABEL = "主窗口"
SECONDARY_LABEL = "次窗口"
BUCKET_LABEL = "额度"
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86_400}


@dataclass(frozen=True)
class QuotaWindow:
    """一个用量窗口。

    `used_fraction` 在 0 到 1 之间；`resets_at` 是 epoch 秒，`span_seconds` 是窗口的
    时长，后两项取不到时为 None。`recorded_at` 是这份读数记下的时刻：逐模型的额度
    信号取信号的观测时刻，其余窗口为 None，记下的时刻取来源的 `read_at`。
    """

    label: str
    used_fraction: float
    resets_at: int | None
    span_seconds: int | None
    recorded_at: int | None = None

    def expired(self, now: float) -> bool:
        """重置时刻已经过去；取不到重置时刻时不算过期。"""
        return self.resets_at is not None and self.resets_at <= now


@dataclass(frozen=True)
class Bucket:
    """Antigravity 的一个额度桶：窗口与所属组的名字。

    组按模型家族划分，同一组里的模型共用组里的桶；桶里不列出模型。窗口的名字是
    “组名 时长”，例如“<组名> 5h”。
    """

    window: QuotaWindow
    group: str


@dataclass(frozen=True)
class SourceQuota:
    """一个来源的额度读数。

    `read_at` 是最近一次成功读取的时刻；`failure` 与 `failed_at` 是最近一次失败的
    类别与时刻，最近一次成功之后没有失败时为 None。`windows` 是 Codex 的用量窗口，
    `credits` 是 Codex 的 credits，`model_signals` 是网关从响应头记下的逐模型额度
    信号（文本模型也有，不只图像模型），`buckets` 是 Antigravity 的桶，`balance` 是
    OpenRouter 的余额（美元）。
    """

    source: str
    source_type: str
    read_at: int | None = None
    failure: str | None = None
    failed_at: int | None = None
    windows: tuple[QuotaWindow, ...] = ()
    credits: float | None = None
    model_signals: tuple[tuple[str, tuple[QuotaWindow, ...]], ...] = ()
    buckets: tuple[Bucket, ...] = ()
    balance: float | None = None


@dataclass(frozen=True)
class QuotaSnapshot:
    """全部来源的额度读数与缓存写出的时刻。"""

    items: Mapping[str, SourceQuota] = field(default_factory=dict)
    written_at: int = 0


class _SourceError(Exception):
    """一个来源读取失败；`kind` 是失败的类别。"""

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


# -----------------------------------------------------------------------------
# 解析


def _number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        with contextlib.suppress(ValueError):
            return float(value)
    return None


def _span_label(span: int | None, fallback: str) -> str:
    if span is None:
        return fallback
    if span % 86_400 == 0:
        return f"{span // 86_400}d"
    if span % 3600 == 0:
        return f"{span // 3600}h"
    return f"{span // 60}m"


def _parse_span(raw: object) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int | float):
        return int(raw) if raw > 0 else None
    if not isinstance(raw, str):
        return None
    text = raw.strip().lower()
    if text in _NAMED_WINDOWS:
        return _NAMED_WINDOWS[text]
    if text[:-1].isdigit() and text[-1:] in _UNITS:
        return int(text[:-1]) * _UNITS[text[-1]]
    return int(text) if text.isdigit() else None


def _parse_time(raw: object) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int | float):
        return int(raw)
    if isinstance(raw, str) and raw:
        with contextlib.suppress(ValueError):
            return int(datetime.fromisoformat(raw).timestamp())
    return None


def _first(mapping: Mapping[str, object], *names: str) -> object:
    return next((mapping[name] for name in names if name in mapping), None)


def _json_object(text: str) -> dict[str, object]:
    try:
        loaded: object = json.loads(text)
    except json.JSONDecodeError:
        raise _SourceError("response_invalid") from None
    if not isinstance(loaded, dict):
        raise _SourceError("response_invalid")
    return cast("dict[str, object]", loaded)


def _codex_windows(body: Mapping[str, object]) -> tuple[QuotaWindow, ...]:
    rate_limit = body.get("rate_limit")
    if not isinstance(rate_limit, dict):
        raise _SourceError("response_invalid")
    windows: list[QuotaWindow] = []
    for name, fallback in (
        ("primary_window", PRIMARY_LABEL),
        ("secondary_window", SECONDARY_LABEL),
    ):
        raw = cast("dict[str, object]", rate_limit).get(name)
        if not isinstance(raw, dict):
            continue
        window = cast("dict[str, object]", raw)
        used = _number(window.get("used_percent"))
        if used is None:
            raise _SourceError("response_invalid")
        span = _parse_span(window.get("limit_window_seconds"))
        windows.append(
            QuotaWindow(
                label=_span_label(span, fallback),
                used_fraction=max(0.0, min(1.0, used / 100)),
                resets_at=_parse_time(window.get("reset_at")),
                span_seconds=span,
            )
        )
    if not windows:
        raise _SourceError("response_invalid")
    return tuple(windows)


def _codex_credits(body: Mapping[str, object]) -> float | None:
    raw = body.get("credits")
    if isinstance(raw, dict):
        return _number(cast("dict[str, object]", raw).get("balance"))
    return None


def _model_signals(
    entry: Mapping[str, object],
) -> tuple[tuple[str, tuple[QuotaWindow, ...]], ...]:
    """凭据清单里网关按模型记下的额度信号（键是上游的响应头名）。

    每个窗口的 `recorded_at` 是信号的观测时刻。
    """
    model_quotas = entry.get("model_quotas")
    if not isinstance(model_quotas, dict):
        return ()
    result: list[tuple[str, tuple[QuotaWindow, ...]]] = []
    for model_id, raw in cast("dict[str, object]", model_quotas).items():
        record = cast("dict[str, object]", raw) if isinstance(raw, dict) else {}
        signals = record.get("signals")
        if not isinstance(signals, dict):
            continue
        signal_map = cast("dict[str, object]", signals)
        observed = _parse_time(record.get("observed_at"))
        windows: list[QuotaWindow] = []
        for part, fallback in (
            ("Primary", PRIMARY_LABEL),
            ("Secondary", SECONDARY_LABEL),
        ):
            used = _number(signal_map.get(f"X-Codex-{part}-Used-Percent"))
            if used is None:
                continue
            minutes = _number(signal_map.get(f"X-Codex-{part}-Window-Minutes"))
            span = int(minutes * 60) if minutes else None
            after = _number(signal_map.get(f"X-Codex-{part}-Reset-After-Seconds"))
            resets = int(observed + after) if observed is not None and after else None
            windows.append(
                QuotaWindow(
                    _span_label(span, fallback),
                    used / 100,
                    resets,
                    span,
                    recorded_at=observed,
                )
            )
        if windows:
            result.append((str(model_id), tuple(windows)))
    return tuple(result)


def _ag_buckets(body: Mapping[str, object]) -> tuple[Bucket, ...]:
    groups = body.get("groups")
    if not isinstance(groups, list):
        raise _SourceError("response_invalid")
    buckets: list[Bucket] = []
    for group in cast("list[object]", groups):
        if not isinstance(group, dict):
            continue
        group_map = cast("dict[str, object]", group)
        group_name = group_map.get("displayName")
        raw_buckets = group_map.get("buckets")
        for raw in cast(
            "list[object]", raw_buckets if isinstance(raw_buckets, list) else []
        ):
            if not isinstance(raw, dict):
                continue
            bucket = cast("dict[str, object]", raw)
            remaining = _number(bucket.get("remainingFraction"))
            if remaining is None:
                continue
            span = _parse_span(bucket.get("window"))
            bucket_name = _first(bucket, "displayName", "bucketId")
            group_label = str(group_name or bucket_name or BUCKET_LABEL)
            span_label = _span_label(span, str(bucket_name or BUCKET_LABEL))
            label = (
                group_label
                if span_label == group_label
                else f"{group_label} {span_label}"
            )
            buckets.append(
                Bucket(
                    QuotaWindow(
                        label=label,
                        used_fraction=max(0.0, min(1.0, 1 - remaining)),
                        resets_at=_parse_time(bucket.get("resetTime")),
                        span_seconds=span,
                    ),
                    group_label,
                )
            )
    if not buckets:
        raise _SourceError("response_invalid")
    return tuple(buckets)


# -----------------------------------------------------------------------------
# 读取


def credential_state(entry: Mapping[str, object]) -> CredentialState:
    """网关凭据清单里一项的状态，供选取凭据与诊断共用（设计 0.5 1.4）。

    字段的含义照网关 v8 的 `buildAuthFileEntryLocked`（读数见项目档案“CLIProxyAPI
    v8：claudex 用到的配置与接口”）：`disabled` 为真或者 `status` 为 `disabled`
    是停用；`requires_sign_in` 为真是需要重新登录；`cooldowns` 非空或者
    `quota_blocked` 为真是冷却中；不在以上三类而 `status` 为 `error` 是错误状态
    （例如访问令牌过期、未授权）；其余是可用。冷却中的凭据照常可用，只是暂时
    有限制；错误状态的不可用。
    """
    if entry.get("disabled") is True or entry.get("status") == "disabled":
        return "disabled"
    if entry.get("requires_sign_in") is True:
        return "sign_in"
    cooldowns = entry.get("cooldowns")
    if (isinstance(cooldowns, list) and cooldowns) or entry.get(
        "quota_blocked"
    ) is True:
        return "cooling"
    if entry.get("status") == "error":
        return "error"
    return "usable"


def credential_usable(entry: Mapping[str, object]) -> bool:
    """凭据能不能拿来发请求：停用、需要重新登录与错误状态的不能，冷却中的能。"""
    return credential_state(entry) in ("usable", "cooling")


def _credential(files: list[dict[str, object]], provider: str) -> dict[str, object]:
    for entry in files:
        if entry.get("provider") == provider and credential_usable(entry):
            return entry
    raise _SourceError("credential_missing")


def _call(
    client: GatewayClient,
    entry: Mapping[str, object],
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: str | None = None,
) -> str:
    auth_index = entry.get("auth_index")
    if not isinstance(auth_index, str):
        raise _SourceError("credential_incomplete")
    try:
        status, text = client.api_call(auth_index, method, url, headers, body)
    except GatewayError:
        raise _SourceError("management_error") from None
    if status == HTTP_TOO_MANY:
        raise _SourceError("credential_cooldown")
    if status != HTTP_OK:
        raise _SourceError("upstream_error")
    return text


def _read_codex(
    client: GatewayClient, entry: Mapping[str, object], read: SourceQuota
) -> SourceQuota:
    account = entry.get("account")
    headers = {
        "Authorization": "Bearer $TOKEN$",
        "Accept": "application/json",
        "User-Agent": "CodexCLI",
    }
    if isinstance(account, str) and account:
        headers["ChatGPT-Account-Id"] = account
    body = _json_object(_call(client, entry, "GET", CODEX_USAGE_URL, headers))
    return replace(
        read,
        windows=_codex_windows(body),
        credits=_codex_credits(body),
        model_signals=_model_signals(entry),
    )


def _read_antigravity(
    client: GatewayClient, entry: Mapping[str, object], read: SourceQuota
) -> SourceQuota:
    project = entry.get("project_id")
    if not isinstance(project, str) or not project:
        raise _SourceError("credential_incomplete")
    headers = {
        "Authorization": "Bearer $TOKEN$",
        "Content-Type": "application/json",
        "User-Agent": ANTIGRAVITY_USER_AGENT,
    }
    last = _SourceError("upstream_error")
    for url in ANTIGRAVITY_QUOTA_URLS:
        try:
            text = _call(
                client, entry, "POST", url, headers, json.dumps({"project": project})
            )
            return replace(read, buckets=_ag_buckets(_json_object(text)))
        except _SourceError as failure:
            if failure.kind == "management_error":
                raise
            last = failure
    raise last


def _read_openrouter(source: Source, read: SourceQuota) -> SourceQuota:
    try:
        key = keys.read_source_key(source.name)
    except ClaudexError:
        raise _SourceError("key_invalid") from None
    if key is None:
        raise _SourceError("key_missing")
    request = urllib.request.Request(
        OPENROUTER_CREDITS_URL, headers={"Authorization": f"Bearer {key}"}
    )
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
            payload: object = json.loads(response.read())
    except urllib.error.HTTPError as error:
        error.close()
        kind = (
            "credential_cooldown" if error.code == HTTP_TOO_MANY else "upstream_error"
        )
        raise _SourceError(kind) from None
    except (urllib.error.URLError, OSError, http.client.IncompleteRead):
        raise _SourceError("upstream_error") from None
    except json.JSONDecodeError:
        raise _SourceError("response_invalid") from None
    data = (
        cast("dict[str, object]", payload).get("data")
        if isinstance(payload, dict)
        else None
    )
    source_map = cast("dict[str, object]", data) if isinstance(data, dict) else {}
    total = _number(source_map.get("total_credits"))
    used = _number(source_map.get("total_usage"))
    if total is None or used is None:
        raise _SourceError("response_invalid")
    return replace(read, balance=total - used)


def _client(config: Config) -> GatewayClient | None:
    try:
        client = GatewayClient(
            config.port, keys.read_client_key(), keys.read_management_key()
        )
    except ClaudexError:
        return None
    return client if client.healthy() else None


# -----------------------------------------------------------------------------
# 缓存


def _window_from(raw: object) -> QuotaWindow:
    item = cast("dict[str, object]", raw)
    return QuotaWindow(
        label=str(item["label"]),
        used_fraction=float(cast("float", item["used_fraction"])),
        resets_at=cast("int | None", item.get("resets_at")),
        span_seconds=cast("int | None", item.get("span_seconds")),
        recorded_at=cast("int | None", item.get("recorded_at")),
    )


def _item_from(raw: dict[str, object]) -> SourceQuota:
    windows = tuple(
        _window_from(w) for w in cast("list[object]", raw.get("windows") or [])
    )
    model_signals = tuple(
        (
            str(cast("list[object]", pair)[0]),
            tuple(
                _window_from(w)
                for w in cast("list[object]", cast("list[object]", pair)[1])
            ),
        )
        for pair in cast("list[object]", raw.get("model_signals") or [])
    )
    buckets = tuple(
        Bucket(
            _window_from(cast("dict[str, object]", b)["window"]),
            str(cast("dict[str, object]", b)["group"]),
        )
        for b in cast("list[object]", raw.get("buckets") or [])
    )
    return SourceQuota(
        source=str(raw["source"]),
        source_type=str(raw["source_type"]),
        read_at=cast("int | None", raw.get("read_at")),
        failure=cast("str | None", raw.get("failure")),
        failed_at=cast("int | None", raw.get("failed_at")),
        windows=windows,
        credits=cast("float | None", raw.get("credits")),
        model_signals=model_signals,
        buckets=buckets,
        balance=cast("float | None", raw.get("balance")),
    )


def load_cache() -> QuotaSnapshot | None:
    """读取额度缓存；不存在或者内容损坏时为 None。"""
    try:
        loaded: object = json.loads(
            paths.quota_cache_file().read_text(encoding="utf-8")
        )
        data = cast("dict[str, object]", loaded)
        items = {
            name: _item_from(cast("dict[str, object]", raw))
            for name, raw in cast("dict[str, object]", data["sources"]).items()
        }
        return QuotaSnapshot(items, int(cast("int", data["written_at"])))
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return None


def _write_cache(snapshot: QuotaSnapshot) -> None:
    directory = paths.ensure_private_dir(paths.state_dir())
    target = paths.quota_cache_file()
    temporary = directory / f".{target.name}.{os.getpid()}.tmp"
    content = {
        "written_at": snapshot.written_at,
        "sources": {name: asdict(item) for name, item in snapshot.items.items()},
    }
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, CACHE_FILE_MODE
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(content, stream, ensure_ascii=False)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


# -----------------------------------------------------------------------------
# 刷新与查找


def _refresh_source(
    source: Source,
    client: GatewayClient | None,
    files: list[dict[str, object]] | None,
    now: int,
) -> SourceQuota:
    """读取一个来源；成功时是一份新的读数，失败时抛 `_SourceError`。"""
    read = SourceQuota(source.name, source.type, read_at=now)
    if source.type == "openrouter":
        return _read_openrouter(source, read)
    if client is None or files is None:
        raise _SourceError("management_error")
    entry = _credential(files, source.type)
    if source.type == "codex":
        return _read_codex(client, entry, read)
    return _read_antigravity(client, entry, read)


def refresh(config: Config) -> QuotaSnapshot:
    """读取配置里每个有额度的来源，写入缓存并返回。

    另一个刷新正在进行时不等待，返回现有的缓存（没有缓存时是空的读数）。
    """
    paths.ensure_private_dir(paths.state_dir())
    with paths.quota_lock_file().open("a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return load_cache() or QuotaSnapshot()
        previous = load_cache() or QuotaSnapshot()
        client = None
        files: list[dict[str, object]] | None = None
        sources = [s for s in config.sources.values() if s.type in QUOTA_TYPES]
        if any(s.type != "openrouter" for s in sources):
            client = _client(config)
            if client is not None:
                try:
                    files = client.credentials()
                except GatewayError:
                    files = None
        now = int(time.time())
        items: dict[str, SourceQuota] = {}
        for source in sources:
            old = previous.items.get(source.name)
            base = (
                old
                if old is not None and old.source_type == source.type
                else SourceQuota(source.name, source.type)
            )
            try:
                items[source.name] = _refresh_source(source, client, files, now)
            except _SourceError as failure:
                items[source.name] = replace(base, failure=failure.kind, failed_at=now)
        snapshot = QuotaSnapshot(items, now)
        _write_cache(snapshot)
        return snapshot


def windows_for(
    snapshot: QuotaSnapshot,
    source: str,
    gateway_id: str,  # noqa: ARG001  各来源的取法共用一个签名；Codex 的窗口是账户级的，Antigravity 的桶不列模型
    *,
    now: float | None = None,
) -> tuple[QuotaWindow, ...]:
    """当前模型可以显示的额度窗口，不含重置时刻已经过去的（设计 0.5 1.7）。

    Codex 来源返回它的各个用量窗口；Antigravity 来源返回全部桶（桶里不列出模型，
    `gateway_id` 不起作用），窗口的名字带组名；其余来源为空。逐模型的额度信号不
    交给状态栏。`now` 缺省取当前时刻。
    """
    item = snapshot.items.get(source)
    if item is None:
        return ()
    moment = time.time() if now is None else now
    if item.source_type == "codex":
        windows = item.windows
    elif item.source_type == "antigravity":
        windows = tuple(b.window for b in item.buckets)
    else:
        return ()
    return tuple(w for w in windows if not w.expired(moment))


def balance_for(snapshot: QuotaSnapshot, source: str) -> float | None:
    """`openrouter` 类来源的余额；没有读数时为 None。"""
    item = snapshot.items.get(source)
    if item is None or item.source_type != "openrouter":
        return None
    return item.balance
