"""`claudex.statusline`：状态栏适配器（设计 §10.1、§10.2）。

输入照 Claude Code 状态栏的字段表构造；渲染器是临时目录里的一条 shell 命令，把收到
的 JSON 记下来再打印一行。后台的额度刷新换成记录调用的替身。
"""

import copy
import fcntl
import io
import json
import os
import threading
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import cast

import pytest

from claudex import launch, paths, quota, statusline
from claudex.launch import SessionRecord
from claudex.quota import Bucket, QuotaSnapshot, QuotaWindow, SourceQuota
from claudex.statusline import Extra

NOW = int(time.time())


def _payload(
    model_id: str = "model-a", level: str | None = "high"
) -> dict[str, object]:
    payload: dict[str, object] = {
        "session_id": "session-1",
        "transcript_path": "/nonexistent/transcript.jsonl",
        "cwd": "/work",
        "version": "9.9.9",
        "model": {"id": model_id, "display_name": "Original Name"},
        "workspace": {"current_dir": "/work", "project_dir": "/work", "added_dirs": []},
        "output_style": {"name": "default"},
        "cost": {
            "total_cost_usd": 1.23,
            "total_duration_ms": 1000,
            "total_api_duration_ms": 500,
            "total_lines_added": 1,
            "total_lines_removed": 0,
        },
        "context_window": {
            "total_input_tokens": 1000,
            "total_output_tokens": 200,
            "context_window_size": 200000,
            "used_percentage": 1,
            "remaining_percentage": 99,
            "current_usage": {
                "input_tokens": 1000,
                "output_tokens": 200,
                "cache_creation_input_tokens": 100,
                "cache_read_input_tokens": 400,
            },
        },
        "exceeds_200k_tokens": False,
        "fast_mode": False,
        "thinking": {"enabled": True},
        "rate_limits": {
            "five_hour": {"used_percentage": 50, "resets_at": NOW + 100},
            "seven_day": {"used_percentage": 20, "resets_at": NOW + 1000},
        },
        "prompt_cache": {
            "warm": True,
            "caching_observed": True,
            "ttl": "5m",
            "expires_at": NOW + 300,
            "requests": 3,
            "misses": 1,
            "hit_ratio": 0.66,
            "miss_causes": {"cold_start": 1},
        },
    }
    if level is not None:
        payload["effort"] = {"level": level}
    return payload


def _record(
    *, extras: str = "line", renderer: str | None = None, fast: bool = False
) -> SessionRecord:
    price = {
        "input": 0.000001,
        "output": 0.000002,
        "cache_read": 0.0000001,
        "cache_write": None,
    }
    return {
        "main": "model-a",
        "fast": fast,
        "renderer": renderer,
        "extras": extras,
        "models": {
            "model-a": {
                "name": "Model A",
                "source": "sub",
                "source_type": "codex",
                "input_limit": 400000,
                "efforts": ["low", "high"],
                "price": None,
            },
            "or/vendor-model-c": {
                "name": "Vendor C",
                "source": "or",
                "source_type": "openrouter",
                "input_limit": 200000,
                "efforts": ["low", "high"],
                "price": price,
            },
            "oa/model-h": {
                "name": "Model H",
                "source": "oa",
                "source_type": "openai",
                "input_limit": None,
                "efforts": None,
                "price": price,
            },
            "plan/model-e": {
                "name": "Model E",
                "source": "plan",
                "source_type": "anthropic",
                "input_limit": None,
                "efforts": [],
                "price": None,
            },
        },
    }


def _window(
    label: str, fraction: float, span: int | None, resets: int | None = None
) -> QuotaWindow:
    return QuotaWindow(label, fraction, resets, span)


def _snapshot(*windows: QuotaWindow, balance: float | None = None) -> QuotaSnapshot:
    return QuotaSnapshot(
        {
            "sub": SourceQuota("sub", "codex", read_at=NOW, windows=windows),
            "or": SourceQuota("or", "openrouter", read_at=NOW, balance=balance),
        },
        NOW,
    )


# --------------------------------------------------------------------------
# rewrite：标准字段只改设计列出的几处


def _differences(before: object, after: object, path: str = "") -> set[str]:
    if isinstance(before, dict) and isinstance(after, dict):
        keys = set(before) | set(after)
        out: set[str] = set()
        for key in keys:
            out |= _differences(
                before.get(key, "<absent>"), after.get(key, "<absent>"), f"{path}.{key}"
            )
        return out
    return set() if before == after else {path}


def test_rewrite_changes_only_listed_fields() -> None:
    payload = _payload("or/vendor-model-c", level="medium")
    original = copy.deepcopy(payload)
    result = statusline.rewrite(payload, _record(), 0.5)
    assert payload == original
    assert _differences(original, result) == {
        ".model.display_name",
        ".cost.total_cost_usd",
        ".effort.level",
        ".rate_limits",
        ".prompt_cache.warm",
        ".prompt_cache.ttl",
        ".prompt_cache.expires_at",
    }
    assert "claudex" not in result
    assert _get(result, "prompt_cache", "hit_ratio") == 0.66
    assert _get(result, "model", "display_name") == "Vendor C"
    assert _get(result, "cost", "total_cost_usd") == 0.5


def _get(document: object, *keys: str) -> object:
    """沿键路径取值，途中不是映射时断言失败。"""
    current = document
    for key in keys:
        assert isinstance(current, dict)
        current = cast("dict[str, object]", current)[key]
    return current


def test_rewrite_without_cost_drops_field() -> None:
    result = statusline.rewrite(_payload(), _record(), None)
    cost = result["cost"]
    assert isinstance(cost, dict)
    assert "total_cost_usd" not in cost
    assert cost["total_duration_ms"] == 1000


@pytest.mark.parametrize(
    ("model_id", "asked", "level", "actual", "assured"),
    [
        # 通用来源上换算之后不同：由网关的改写规则保证
        ("or/vendor-model-c", "medium", "low", "low", True),
        # 订阅来源上换算之后不同：要靠网关自己的夹紧，没有保证
        ("model-a", "medium", "low", "low", False),
        # 相同
        ("model-a", "high", "high", "high", True),
        # 取不到档位集合：保持原值，没有保证
        ("oa/model-h", "xhigh", "xhigh", "xhigh", False),
    ],
)
def test_effort_cases(
    model_id: str, asked: str, level: str, actual: str, assured: bool
) -> None:
    payload = _payload(model_id, level=asked)
    result = statusline.rewrite(payload, _record(), None)
    assert result["effort"] == {"level": level}
    info = statusline.extra(payload, _record(), None, cost_estimated=False)
    assert (info.effort_asked, info.effort_actual, info.effort_assured) == (
        asked,
        actual,
        assured,
    )


def test_effort_above_highest_on_subscription_is_assured() -> None:
    payload = _payload("model-a", level="max")
    info = statusline.extra(payload, _record(), None, cost_estimated=False)
    assert (info.effort_actual, info.effort_assured) == ("high", True)


def test_effort_removed_when_unsupported() -> None:
    payload = _payload("plan/model-e", level="high")
    assert "effort" not in statusline.rewrite(payload, _record(), None)
    info = statusline.extra(payload, _record(), None, cost_estimated=False)
    assert info.effort_actual is None
    assert statusline.format_extra(info) == "claudex plan"


def test_effort_kept_without_assurance_on_subscription_without_efforts() -> None:
    # 订阅来源的模型不在网关配置里，efforts = [] 拦不住档位：照原值显示并加问号
    record = _record()
    record["models"]["model-z"] = {
        "name": "Model Z",
        "source": "sub",
        "source_type": "codex",
        "input_limit": None,
        "efforts": [],
        "price": None,
    }
    payload = _payload("model-z", level="high")
    assert statusline.rewrite(payload, record, None)["effort"] == {"level": "high"}
    info = statusline.extra(payload, record, None, cost_estimated=False)
    assert (info.effort_actual, info.effort_assured) == ("high", False)
    assert statusline.format_extra(info) == "claudex sub · high?"


def test_model_id_with_one_million_suffix() -> None:
    # Claude Code 可能给 id 加上 [1m]；查记录之前去掉
    payload = _payload("or/vendor-model-c[1m]", level="high")
    result = statusline.rewrite(payload, _record(), None)
    assert _get(result, "model", "display_name") == "Vendor C"
    info = statusline.extra(payload, _record(), None, cost_estimated=False)
    assert info.source == "or"


# --------------------------------------------------------------------------
# Extra 的三组字段


def test_extra_quota_fields() -> None:
    snapshot = _snapshot(_window("5h", 0.5, 18000), balance=3.0)
    sub = statusline.extra(
        _payload("model-a"), _record(), snapshot, cost_estimated=False
    )
    assert sub.windows == (_window("5h", 0.5, 18000),)
    assert sub.balance is None
    orouter = statusline.extra(
        _payload("or/vendor-model-c"), _record(), snapshot, cost_estimated=False
    )
    assert (orouter.windows, orouter.balance) == ((), 3.0)
    generic = statusline.extra(
        _payload("oa/model-h"), _record(), snapshot, cost_estimated=False
    )
    assert (generic.windows, generic.balance) == ((), None)
    none = statusline.extra(_payload("model-a"), _record(), None, cost_estimated=False)
    assert (none.windows, none.balance) == ((), None)


def test_extra_fast_field() -> None:
    record = _record(fast=True)
    assert statusline.extra(
        _payload("model-a"), record, None, cost_estimated=False
    ).fast
    assert not statusline.extra(
        _payload("oa/model-h"), record, None, cost_estimated=False
    ).fast
    assert not statusline.extra(
        _payload("model-a"), _record(), None, cost_estimated=False
    ).fast


def test_extra_cost_field() -> None:
    assert statusline.extra(
        _payload(), _record(), None, cost_estimated=True
    ).cost_estimated
    assert not statusline.extra(
        _payload(), _record(), None, cost_estimated=False
    ).cost_estimated


def test_format_extra_line() -> None:
    plain = statusline.extra(
        _payload("model-a", level="high"), _record(), None, cost_estimated=False
    )
    assert statusline.format_extra(plain) == "claudex sub"
    rich = Extra(
        source="sub",
        source_type="codex",
        effort_asked="medium",
        effort_actual="low",
        effort_assured=False,
        windows=(_window("5h", 0.5, 18000),),
        balance=None,
        fast=True,
        cost_estimated=True,
    )
    text = statusline.format_extra(rich)
    assert text.startswith("claudex ")
    for part in ("sub", "medium→low?", "5h 50%", "Fast", "费用为估算"):
        assert part in text
    assert "\n" not in text


# --------------------------------------------------------------------------
# 槽位


_BASE_EXTRA = Extra(
    source="sub",
    source_type="codex",
    effort_asked="high",
    effort_actual="high",
    effort_assured=True,
    windows=(),
    balance=None,
    fast=False,
    cost_estimated=False,
)


def _extra(**overrides: object) -> Extra:
    return replace(_BASE_EXTRA, **overrides)


def test_slots_minimal() -> None:
    assert statusline.to_slots(_extra()) == {"after_limits": ["sub"]}


@pytest.mark.parametrize(
    ("overrides", "marker"),
    [
        ({"effort_asked": "medium", "effort_actual": "low"}, "medium→low"),
        ({"effort_assured": False}, "high?"),
        (
            {"effort_asked": "medium", "effort_actual": "low", "effort_assured": False},
            "medium→low?",
        ),
    ],
)
def test_slots_effort_marker(overrides: dict[str, object], marker: str) -> None:
    slots = statusline.to_slots(_extra(**overrides))
    assert slots["after_model"] == [marker]


def test_slots_fast_and_cost_prefix() -> None:
    slots = statusline.to_slots(_extra(fast=True, cost_estimated=True))
    assert slots["after_model"] == ["Fast 已请求"]
    assert slots["cost_prefix"] == "≈"


def test_slots_windows_and_balance() -> None:
    windows = (
        _window("5h", 0.5, 18000, NOW + 100),
        _window("7d", 0.2, 604800),
        _window("5h-b", 0.1, 17000),
        _window("1d", 0.3, 86400),
        _window("x", 0.4, None),
    )
    slots = statusline.to_slots(_extra(windows=windows))
    assert slots["limits_label"] == "sub"
    assert slots["after_limits"] == ["5h-b 10%", "1d 30%", "x 40%"]
    balance = statusline.to_slots(
        _extra(source="or", source_type="openrouter", balance=12.5)
    )
    assert balance["after_limits"] == ["or", "余额 $12.50"]


def test_slots_no_window_fits() -> None:
    slots = statusline.to_slots(_extra(windows=(_window("1d", 0.3, 86400),)))
    assert "limits_label" not in slots
    assert slots["after_limits"] == ["sub", "1d 30%"]


def test_rewrite_rate_limits_from_windows() -> None:
    windows = (
        _window("5h", 0.5, 18000, NOW + 100),
        _window("5h-b", 0.1, 17000),
        _window("7d", 0.2, 600000),
        _window("1d", 0.3, 86400),
    )
    result = statusline.rewrite(_payload(), _record(), None, limits=windows)
    assert result["rate_limits"] == {
        "five_hour": {"used_percentage": 50.0, "resets_at": NOW + 100},
        "seven_day": {"used_percentage": 20.0},
    }


def test_antigravity_groups_share_positions() -> None:
    record = _record()
    record["models"]["model-g"] = {
        "name": "Model G",
        "source": "ag",
        "source_type": "antigravity",
        "input_limit": None,
        "efforts": ["low", "high"],
        "price": None,
    }
    buckets = (
        Bucket(_window("Family A 7d", 0.1, 604800), "Family A"),
        Bucket(_window("Family A 5h", 0.25, 18000), "Family A"),
        Bucket(_window("Family B 7d", 0.4, 604800), "Family B"),
        Bucket(_window("Family B 5h", 0.8, 18000), "Family B"),
    )
    snapshot = QuotaSnapshot(
        {"ag": SourceQuota("ag", "antigravity", read_at=NOW, buckets=buckets)}, NOW
    )
    payload = _payload("model-g", level="high")
    info = statusline.extra(payload, record, snapshot, cost_estimated=False)
    assert [w.label for w in info.windows] == [b.window.label for b in buckets]
    result = statusline.rewrite(payload, record, None, limits=info.windows)
    assert result["rate_limits"] == {
        "five_hour": {"used_percentage": 80.0},
        "seven_day": {"used_percentage": 40.0},
    }
    slots = statusline.to_slots(info)
    assert slots["limits_label"] == "ag"
    assert slots["after_limits"] == ["Family A 7d 10%", "Family A 5h 25%"]
    line = statusline.format_extra(info)
    for label in (
        "Family A 7d 10%",
        "Family A 5h 25%",
        "Family B 7d 40%",
        "Family B 5h 80%",
    ):
        assert label in line


def test_expired_windows_not_shown() -> None:
    """重置时刻已经过去的窗口：改写的 rate_limits 与附加行都不含它。"""
    snapshot = _snapshot(
        _window("5h", 0.5, 18000, int(time.time()) - 60),
        _window("7d", 0.2, 604800, int(time.time()) + 3600),
    )
    payload = _payload()
    info = statusline.extra(payload, _record(), snapshot, cost_estimated=False)
    assert [w.label for w in info.windows] == ["7d"]
    result = statusline.rewrite(payload, _record(), None, limits=info.windows)
    assert set(cast("dict[str, object]", result["rate_limits"])) == {"seven_day"}
    assert "5h" not in statusline.format_extra(info)


def test_rewrite_rate_limits_none_fit() -> None:
    result = statusline.rewrite(
        _payload(), _record(), None, limits=(_window("1d", 0.3, 86400),)
    )
    assert "rate_limits" not in result


# --------------------------------------------------------------------------
# main：渲染器、两种 extras、内置的一行、刷新与费用


@dataclass
class Session:
    """一个用例的环境：渲染器记下输入的文件，后台刷新被启动的次数。"""

    renderer_input: Path
    spawned: list[str] = field(default_factory=list)


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    """把后台的额度刷新换成记录调用的替身。"""
    result = Session(tmp_path / "renderer-input.json")
    monkeypatch.setattr(
        statusline, "_spawn_refresh", lambda: result.spawned.append("x")
    )
    return result


def _write_session(
    record: SessionRecord, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path]:
    settings_path, record_path = launch.write_session({"env": {}}, record)
    monkeypatch.setenv("CLAUDEX_SESSION_FILE", str(record_path))
    return settings_path, record_path


def _run(
    payload: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> tuple[str, str]:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert statusline.main() == 0
    captured = capsys.readouterr()
    return captured.out, captured.err


def _renderer(session: Session, text: str = "RENDERED") -> str:
    return f"cat > {session.renderer_input}; printf '{text}'"


def test_line_mode_output(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_session(_record(renderer=_renderer(session)), monkeypatch)
    out, _err = _run(_payload(), monkeypatch, capsys)
    assert out == "RENDERED\nclaudex sub"
    given = json.loads(session.renderer_input.read_text(encoding="utf-8"))
    assert "rate_limits" not in given
    assert "slots" not in given
    assert "claudex" not in given


def test_slots_mode_output(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_session(_record(renderer=_renderer(session), extras="slots"), monkeypatch)
    snapshot = _snapshot(
        _window("5h", 0.5, 18000, NOW + 100), _window("7d", 0.2, 604800)
    )
    monkeypatch.setattr(quota, "load_cache", lambda: snapshot)
    out, _err = _run(_payload(), monkeypatch, capsys)
    assert out == "RENDERED"
    given = json.loads(session.renderer_input.read_text(encoding="utf-8"))
    assert given["rate_limits"] == {
        "five_hour": {"used_percentage": 50.0, "resets_at": NOW + 100},
        "seven_day": {"used_percentage": 20.0},
    }
    assert given["slots"]["limits_label"] == "sub"
    assert "claudex" not in given


def test_slots_mode_non_subscription_has_no_rate_limits(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_session(_record(renderer=_renderer(session), extras="slots"), monkeypatch)
    monkeypatch.setattr(
        quota, "load_cache", lambda: _snapshot(_window("5h", 0.5, 18000))
    )
    _run(_payload("oa/model-h"), monkeypatch, capsys)
    given = json.loads(session.renderer_input.read_text(encoding="utf-8"))
    assert "rate_limits" not in given
    assert given["slots"]["after_limits"] == ["oa"]


@pytest.mark.parametrize("extras", ["line", "slots"])
@pytest.mark.parametrize("case", ["fail", "timeout", "empty", "none"])
def test_fallback_line(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extras: str,
    case: str,
) -> None:
    renderers = {"fail": "exit 3", "timeout": "sleep 5", "empty": "true", "none": None}
    monkeypatch.setattr(statusline, "RENDERER_TIMEOUT", 0.3)
    _write_session(_record(renderer=renderers[case], extras=extras), monkeypatch)
    out, err = _run(_payload(), monkeypatch, capsys)
    first, second = out.split("\n")
    assert "Model A" in first
    assert second == "claudex sub"
    if case != "none":
        assert "渲染器" in err


def test_refresh_spawned_when_cache_old(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_session(_record(), monkeypatch)
    old = QuotaSnapshot({}, NOW - 120)
    monkeypatch.setattr(quota, "load_cache", lambda: old)
    _run(_payload(), monkeypatch, capsys)
    assert session.spawned == ["x"]
    _run(_payload(), monkeypatch, capsys)
    assert session.spawned == ["x"]
    del session


def test_spawn_refresh_ignores_current_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawned: list[list[str]] = []

    def fake_popen(argv: list[str], **_options: object) -> None:
        spawned.append(argv)

    monkeypatch.setattr(statusline.subprocess, "Popen", fake_popen)
    statusline._spawn_refresh()
    (argv,) = spawned
    # -P：不把当前目录放入 sys.path，项目里同名的包不会顶替安装的 claudex
    assert argv[1:4] == ["-P", "-m", "claudex.cli"]


def test_no_refresh_when_cache_fresh(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_session(_record(), monkeypatch)
    monkeypatch.setattr(quota, "load_cache", lambda: QuotaSnapshot({}, NOW))
    # 缓存写出后恰好 60 秒仍然有效，不能让之前的用例耗时改变这个条件。
    monkeypatch.setattr(statusline.time, "time", lambda: NOW + 60)
    _run(_payload(), monkeypatch, capsys)
    assert session.spawned == []
    del session


def test_mtimes_refreshed(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings_path, record_path = _write_session(_record(), monkeypatch)
    old = time.time() - 3 * 86400
    for path in (settings_path, record_path):
        os.utime(path, (old, old))
    _run(_payload(), monkeypatch, capsys)
    for path in (settings_path, record_path):
        assert path.stat().st_mtime > old + 86400
    del session


MODEL_REF = "or/vendor-model-c"
BODY_USAGE = {
    "input_tokens": 1000,
    "output_tokens": 200,
    "cache_creation_input_tokens": 100,
    "cache_read_input_tokens": 400,
}


def _meter_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[dict[str, object], Path]:
    payload = _payload(MODEL_REF)
    path = tmp_path / "session-1.jsonl"
    payload["transcript_path"] = str(path)
    monkeypatch.setenv("CLAUDEX_SESSION_STARTED_AT", "1700000000")
    return payload, path


def _request_row(
    ref: str,
    *,
    model: str = MODEL_REF,
    timestamp: str = "2024-01-02T00:00:00Z",
    source: str = "repl_main_thread",
) -> dict[str, object]:
    return {
        "type": "api-request",
        "sessionId": "session-1",
        "id": ref,
        "querySource": source,
        "timestamp": timestamp,
        "params": {"model": model},
    }


def _response_row(
    ref: str,
    *,
    model: str = MODEL_REF,
    index: int = 0,
    reason: str | None = "end_turn",
    usage: Mapping[str, object] | None = None,
) -> dict[str, object]:
    return {
        "type": "assistant",
        "sessionId": "session-1",
        "requestRef": ref,
        "timestamp": "2024-01-02T00:00:01Z",
        "apiBlockIndex": index,
        "message": {
            "id": "shared-message-id",
            "model": model,
            "stop_reason": reason,
            "content": [{"type": "text", "text": "body-marker"}],
            "usage": BODY_USAGE if usage is None else usage,
        },
    }


def _append_rows(path: Path, *rows: dict[str, object]) -> None:
    with path.open("a", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row) + "\n")


def _priced_record() -> SessionRecord:
    record = _record()
    record["models"][MODEL_REF]["price"] = {"input": 0.000008, "output": 0.0}
    return record


def _block(ref: str, message_id: str, index: int = 0) -> dict[str, object]:
    counts = {
        "input_tokens": 10000,
        "output_tokens": 1,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    }
    row = _response_row(ref, index=index, usage=counts)
    cast("dict[str, object]", row["message"])["id"] = message_id
    if not ref:
        del row["requestRef"]
    return row


@pytest.mark.parametrize("first_has_ref", [True, False])
def test_competing_requests_resolve_only_continuous_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_has_ref: bool
) -> None:
    payload, path = _meter_payload(tmp_path, monkeypatch)
    record = _priced_record()
    _append_rows(
        path,
        _request_row("one"),
        _request_row("two"),
        _block("one" if first_has_ref else "", "m"),
    )
    first = statusline.settle(payload, record)
    assert first == ((pytest.approx(0.08), False) if first_has_ref else (None, True))
    _append_rows(path, _block("" if first_has_ref else "one", "m", 1))
    assert statusline.settle(payload, record) == (pytest.approx(0.08), False)
    _append_rows(path, _block("two", "n"))
    assert statusline.settle(payload, record) == (pytest.approx(0.16), False)
    # 替换转录使游标失效，一次扫描必须给出相同结果。
    copy_path = tmp_path / "replacement"
    copy_path.write_bytes(path.read_bytes())
    copy_path.replace(path)
    assert statusline.settle(payload, record) == (pytest.approx(0.16), False)


def test_later_request_between_blocks_does_not_claim_continuation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload, path = _meter_payload(tmp_path, monkeypatch)
    _append_rows(path, _request_row("a"), _block("a", "m"), _request_row("b"))
    assert statusline.settle(payload, _priced_record()) == (pytest.approx(0.08), False)
    _append_rows(path, _block("", "m", 1))
    assert statusline.settle(payload, _priced_record()) == (pytest.approx(0.08), False)
    _append_rows(path, _block("b", "n"))
    assert statusline.settle(payload, _priced_record()) == (pytest.approx(0.16), False)


def test_repeated_first_block_does_not_prove_a_second_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload, path = _meter_payload(tmp_path, monkeypatch)
    _append_rows(
        path, _request_row("a"), _request_row("b"), _block("a", "m"), _block("", "m")
    )
    assert statusline.settle(payload, _priced_record()) == (pytest.approx(0.08), True)
    _append_rows(path, _block("b", "n"))
    assert statusline.settle(payload, _priced_record()) == (pytest.approx(0.16), True)


def test_ambiguous_usage_stays_partial_across_unrelated_responses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload, path = _meter_payload(tmp_path, monkeypatch)
    _append_rows(
        path,
        _request_row("a"),
        _request_row("b"),
        _block("", "m"),
        _block("a", "m", 2),
        _block("b", "n"),
    )
    assert statusline.settle(payload, _priced_record()) == (pytest.approx(0.16), True)


def test_unidentified_new_message_keeps_confirmed_charge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload, path = _meter_payload(tmp_path, monkeypatch)
    _append_rows(path, _request_row("a"), _block("a", "first"), _block("", "other"))
    assert statusline.settle(payload, _priced_record()) == (pytest.approx(0.08), True)


def test_unrelated_request_allows_late_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload, path = _meter_payload(tmp_path, monkeypatch)
    _append_rows(
        path,
        _request_row("a"),
        _request_row("b"),
        _block("", "m"),
        _request_row("x", model="other"),
    )
    assert statusline.settle(payload, _priced_record()) == (None, True)
    _append_rows(path, _block("a", "m", 1), _block("b", "n"))
    assert statusline.settle(payload, _priced_record()) == (pytest.approx(0.16), False)


@pytest.mark.parametrize("reference", ["", "one"])
def test_only_proven_conflict_retracts_charge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reference: str
) -> None:
    payload, path = _meter_payload(tmp_path, monkeypatch)
    _append_rows(
        path, _request_row("one"), _block("", "first"), _block(reference, "other", 1)
    )
    amount = None if reference else pytest.approx(0.08)
    assert statusline.settle(payload, _priced_record()) == (amount, True)


@pytest.mark.parametrize("message_id", [True, False])
def test_exact_request_id_and_same_length_last_row_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, message_id: bool
) -> None:
    payload, path = _meter_payload(tmp_path, monkeypatch)
    row = _block("", "m")
    if not message_id:
        del cast("dict[str, object]", row["message"])["id"]
    row["requestId"] = "one"
    _append_rows(
        path, _request_row("one"), _request_row("two", source="agent:helper"), row
    )
    assert statusline.settle(payload, _priced_record()) == (pytest.approx(0.08), False)
    info = path.stat()
    path.write_bytes(
        path.read_bytes().replace(b'"requestId": "one"', b'"requestId": "two"')
    )
    assert (path.stat().st_ino, path.stat().st_size) == (info.st_ino, info.st_size)
    assert statusline.settle(payload, _priced_record()) == (None, False)


def test_meter_does_not_import_unverified_groups_on_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload, path = _meter_payload(tmp_path, monkeypatch)
    _append_rows(path, _request_row("old"), _block("old", "m"))
    assert statusline.settle(payload, _priced_record()) == (pytest.approx(0.08), False)
    cache = statusline._state_file("session-1")
    state = json.loads(cache.read_bytes())
    state["version"] = 1
    state["groups"] = {"ref:old": ["old-signature", 0.24, False]}
    cache.write_text(json.dumps(state))
    monkeypatch.setenv("CLAUDEX_SESSION_STARTED_AT", "1735689600")
    assert statusline.settle(payload, _record()) == (None, True)
    now = "2026-01-02T00:00:00Z"
    _append_rows(
        path,
        _request_row("current", timestamp=now),
        {**_block("current", "n"), "timestamp": now},
    )
    assert statusline.settle(payload, _record()) == (pytest.approx(0.010002), True)


def test_meter_only_anchors_last_consumed_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload, path = _meter_payload(tmp_path, monkeypatch)
    anchors: list[object] = []
    original = statusline._anchor

    def observe(row: dict[str, object] | None) -> str:
        anchors.append(row.get("uuid") if row else None)
        return original(row)

    monkeypatch.setattr(statusline, "_anchor", observe)
    _append_rows(
        path,
        _request_row("one"),
        _block("one", "m"),
        {"type": "user", "uuid": "last", "sessionId": "other"},
    )
    with path.open("ab") as stream:
        stream.write(b'{"type":')
    assert statusline.settle(payload, _priced_record()) == (pytest.approx(0.08), False)
    assert anchors == ["last"]
    statusline.settle(payload, _priced_record())
    assert anchors == ["last", "last"]


def test_settle_counts_equal_requests_and_retracts_conflicting_group(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload, path = _meter_payload(tmp_path, monkeypatch)
    record = _record()
    _append_rows(path, _request_row("one"), _response_row("one"))
    amount, partial = statusline.settle(payload, record)
    assert amount == pytest.approx(0.00144)
    assert partial
    _append_rows(
        path,
        {
            "type": "user",
            "sessionId": "session-1",
            "message": {"content": [{"type": "tool_result"}]},
        },
        _response_row("one", index=1),
        _request_row("two"),
        _response_row("two"),
    )
    assert statusline.settle(payload, record) == (pytest.approx(0.00288), True)
    _append_rows(
        path, _response_row("one", index=2, usage={**BODY_USAGE, "output_tokens": 999})
    )
    assert statusline.settle(payload, record) == (pytest.approx(0.00144), True)
    (state,) = paths.sessions_dir().glob("cost-*.json")
    assert "body-marker" not in state.read_text(encoding="utf-8")


def test_settle_skips_pre_estimates_and_auxiliary_but_keeps_max_tokens(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload, path = _meter_payload(tmp_path, monkeypatch)
    _append_rows(
        path,
        _request_row("cut"),
        _response_row(
            "cut",
            usage={
                "input_tokens": 60000,
                "output_tokens": 0,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
            },
        ),
        _request_row("helper", source="agent:helper"),
        _response_row("helper"),
        _request_row("cancelled"),
        _response_row("cancelled", reason=None),
        _request_row("error"),
        {**_response_row("error"), "isApiErrorMessage": True},
        _request_row("limit"),
        _response_row("limit", reason="max_tokens"),
    )
    assert statusline.settle(payload, _record()) == (pytest.approx(0.00144), True)


@pytest.mark.parametrize(
    ("usage_rows", "expected"),
    [
        ([(1000, 500000, 100, 800), (2000, 510000, 200, 900)], 0.499),
        ([(1000, 9000, 0, 100), (1000, 9000, 0, 100), (1000, 10000, 0, 120)], 0.048),
    ],
)
def test_meter_totals_match_verified_samples(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    usage_rows: list[tuple[int, int, int, int]],
    expected: float,
) -> None:
    payload, path = _meter_payload(tmp_path, monkeypatch)
    payload["model"] = {"id": "model-a"}
    record = _record()
    record["models"][MODEL_REF]["price"] = {
        "input": 0.000008,
        "cache_read": 0.0000004,
        "cache_write": 0.00001,
        "output": 0.00004,
    }
    for index, (input_tokens, read, write, output) in enumerate(usage_rows):
        ref = f"req-{index}"
        counts = {
            "input_tokens": input_tokens,
            "output_tokens": output,
            "cache_read_input_tokens": read,
            "cache_creation_input_tokens": write,
        }
        blocks = (4, 4, 2)[index]
        _append_rows(
            path,
            _request_row(ref),
            *(_response_row(ref, index=i, usage=counts) for i in range(blocks)),
        )
    assert statusline.settle(payload, record) == (pytest.approx(expected), False)


def test_meter_does_not_reprice_prior_or_native_history_on_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload, path = _meter_payload(tmp_path, monkeypatch)
    record = _record()
    before = "2023-01-01T00:00:00Z"
    legacy = statusline._state_file("session-1")
    paths.ensure_private_dir(legacy.parent)
    legacy.write_text(
        json.dumps({"last": "old-snapshot", "total": 700.0, "estimated": True}),
        encoding="utf-8",
    )
    _append_rows(
        path,
        _request_row("native", timestamp=before),
        {**_response_row("native"), "timestamp": before},
        _request_row("proved"),
        _response_row("proved"),
    )
    assert statusline.settle(payload, record) == (pytest.approx(0.00144), True)
    monkeypatch.setenv("CLAUDEX_SESSION_STARTED_AT", "1735689600")
    changed = _record()
    changed["models"][MODEL_REF]["price"] = {
        "input": 0.00001,
        "output": 0.00002,
        "cache_read": 0.000001,
        "cache_write": 0.0,
    }
    assert statusline.settle(payload, changed) == (pytest.approx(0.00144), True)
    now = "2026-01-02T00:00:00Z"
    _append_rows(
        path,
        _request_row("current", timestamp=now),
        {**_response_row("current"), "timestamp": now},
    )
    assert statusline.settle(payload, changed) == (pytest.approx(0.01584), True)


def test_meter_leaves_incomplete_tail_and_recognizes_replaced_transcript(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload, path = _meter_payload(tmp_path, monkeypatch)
    record = _record()
    _append_rows(path, _request_row("one"))
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(_response_row("one")))
    assert statusline.settle(payload, record) == (None, False)
    with path.open("a", encoding="utf-8") as stream:
        stream.write("\n")
    assert statusline.settle(payload, record) == (pytest.approx(0.00144), True)
    replacement = tmp_path / "replacement.jsonl"
    _append_rows(
        replacement, _request_row("two", source="agent:helper"), _response_row("two")
    )
    replacement.replace(path)
    assert statusline.settle(payload, record) == (None, False)


@pytest.mark.parametrize("input_price", [0.0, None])
def test_meter_distinguishes_zero_price_from_no_price(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    input_price: float | None,
) -> None:
    payload, path = _meter_payload(tmp_path, monkeypatch)
    record = _record()
    record["models"][MODEL_REF]["price"] = {"input": input_price}
    counts = {
        "input_tokens": 10000,
        "output_tokens": 0,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    }
    row = _response_row("one", usage=counts)
    message = cast("dict[str, object]", row["message"])
    message["content"] = []
    _append_rows(path, _request_row("one"), row)
    assert statusline.settle(payload, record) == (input_price, input_price is None)


def test_concurrent_statusline_refreshes_keep_one_total(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload, path = _meter_payload(tmp_path, monkeypatch)
    record = _record()
    _append_rows(path, _request_row("one"), _response_row("one"))
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(statusline.settle, payload, record) for _ in range(2)]
        for job in jobs:
            assert job.result(timeout=5) == (pytest.approx(0.00144), True)
    assert statusline.settle(payload, record) == (pytest.approx(0.00144), True)


def test_concurrent_refresh_reads_previous_commit_before_advancing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload, path = _meter_payload(tmp_path, monkeypatch)
    _append_rows(path, _request_row("a"), _block("a", "m"))
    writing = threading.Event()
    blocked = threading.Event()
    flock = fcntl.flock
    write = statusline._write_state
    offsets: list[object] = []

    def pause_commit(file: Path, content: dict[str, object]) -> None:
        offsets.append(content["offset"])
        if len(offsets) == 1:
            writing.set()
            assert blocked.wait(5)
        write(file, content)

    def observe_lock(fd: int, operation: int) -> None:
        if writing.is_set():
            with pytest.raises(BlockingIOError):
                flock(fd, operation | fcntl.LOCK_NB)
            blocked.set()
        flock(fd, operation)

    monkeypatch.setattr(statusline, "_write_state", pause_commit)
    monkeypatch.setattr(fcntl, "flock", observe_lock)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(statusline.settle, payload, _priced_record())
        assert writing.wait(5)
        end = path.stat().st_size
        _append_rows(path, _request_row("b"), _block("b", "n"))
        second = pool.submit(statusline.settle, payload, _record())
        assert first.result(timeout=5) == (pytest.approx(0.08), False)
        # 第二次使用不同的单价。第一笔若被重新计价，合计便会改变。
        assert second.result(timeout=5) == (pytest.approx(0.090002), False)
    assert offsets == [end, path.stat().st_size]
    assert (
        json.loads(statusline._state_file("session-1").read_bytes())["offset"]
        == path.stat().st_size
    )


def test_reused_message_id_after_new_uncontested_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload, path = _meter_payload(tmp_path, monkeypatch)
    _append_rows(
        path, _request_row("a"), _block("", "m"), _request_row("b"), _block("", "m")
    )
    assert statusline.settle(payload, _priced_record()) == (pytest.approx(0.16), False)


def test_blank_tail_replaced_with_invalid_row_changes_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload, path = _meter_payload(tmp_path, monkeypatch)
    _append_rows(path, _request_row("a"), _block("a", "m"))
    with path.open("ab") as stream:
        stream.write(b"  \n")
    assert statusline.settle(payload, _priced_record()) == (pytest.approx(0.08), False)
    with path.open("r+b") as stream:
        stream.seek(-3, os.SEEK_END)
        stream.write(b"xx\n")
    assert statusline.settle(payload, _priced_record()) == (pytest.approx(0.08), True)


def test_legacy_message_ids_are_scoped_to_the_call_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload, path = _meter_payload(tmp_path, monkeypatch)
    older_shape = _response_row("unused")
    del older_shape["requestRef"]
    _append_rows(
        path,
        _request_row("one"),
        older_shape,
        older_shape,
        {
            "type": "user",
            "sessionId": "session-1",
            "message": {"content": [{"type": "tool_result"}]},
        },
        _request_row("two"),
        older_shape,
    )
    assert statusline.settle(payload, _record()) == (pytest.approx(0.00288), True)


@pytest.mark.parametrize("first_has_ref", [False, True])
def test_settle_merges_mixed_reference_blocks_across_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first_has_ref: bool,
) -> None:
    payload, path = _meter_payload(tmp_path, monkeypatch)
    record = _record()
    counts = {
        "input_tokens": 10000,
        "output_tokens": 1,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    }
    record["models"][MODEL_REF]["price"] = {"input": 0.000008, "output": 0.0}
    first = _response_row("one", index=0, usage=counts)
    second = _response_row("one", index=1, usage=counts)
    del (second if first_has_ref else first)["requestRef"]
    _append_rows(path, _request_row("one"), first)
    assert statusline.settle(payload, record) == (pytest.approx(0.08), False)
    _append_rows(path, second)
    assert statusline.settle(payload, record) == (pytest.approx(0.08), False)


@pytest.mark.parametrize("missing", ["id", "model"])
def test_unidentified_completed_history_marks_known_total_partial(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    missing: str,
) -> None:
    payload, path = _meter_payload(tmp_path, monkeypatch)
    record = _record()
    price = record["models"][MODEL_REF]["price"]
    assert price is not None
    price["cache_write"] = 0.0
    old = _response_row("historical")
    old["timestamp"] = "2023-01-01T00:00:00Z"
    del old["requestRef"]
    message = cast("dict[str, object]", old["message"])
    del message[missing]
    _append_rows(path, old, _request_row("one"), _response_row("one"))
    assert statusline.settle(payload, record) == (pytest.approx(0.00144), True)
    assert statusline.settle(payload, record) == (pytest.approx(0.00144), True)


@pytest.mark.parametrize("cache_price", [None, 0.0])
def test_meter_bills_unpriced_cache_example_without_inventing_missing_usage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cache_price: float | None,
) -> None:
    payload, path = _meter_payload(tmp_path, monkeypatch)
    record = _record()
    record["models"][MODEL_REF]["price"] = {
        "input": 0.000008,
        "cache_read": cache_price,
    }
    counts = {
        "input_tokens": 10000,
        "output_tokens": 0,
        "cache_read_input_tokens": 490000,
        "cache_creation_input_tokens": 0,
    }
    _append_rows(path, _request_row("one"), _response_row("one", usage=counts))
    assert statusline.settle(payload, record) == (
        pytest.approx(0.08),
        cache_price is None,
    )
    assert statusline.settle(payload, record) == (
        pytest.approx(0.08),
        cache_price is None,
    )
    del counts["output_tokens"]
    _append_rows(
        path,
        _request_row("missing-usage"),
        _response_row("missing-usage", usage=counts),
    )
    assert statusline.settle(payload, record) == (pytest.approx(0.08), True)


def test_cancellation_without_usage_does_not_mark_total_partial(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload, path = _meter_payload(tmp_path, monkeypatch)
    record = _record()
    price = record["models"][MODEL_REF]["price"]
    assert price is not None
    price["cache_write"] = 0.0
    _append_rows(
        path,
        _request_row("done"),
        _response_row("done"),
        _request_row("cancelled"),
        _response_row("cancelled", reason=None, usage={}),
    )
    assert statusline.settle(payload, record) == (pytest.approx(0.00144), False)


def test_old_source_type_does_not_supply_current_quota() -> None:
    window = _window("b", 0.5, 18000)
    snapshot = QuotaSnapshot(
        {
            "sub": SourceQuota(
                "sub", "antigravity", read_at=NOW, buckets=(Bucket(window, "b"),)
            ),
            "or": SourceQuota("or", "openrouter", read_at=NOW, balance=2.0),
        },
        NOW,
    )
    assert not statusline.extra(
        _payload(), _record(), snapshot, cost_estimated=False
    ).windows
    assert (
        statusline.extra(
            _payload(MODEL_REF), _record(), snapshot, cost_estimated=False
        ).balance
        == 2.0
    )


def test_cost_settlement(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_session(_record(renderer=_renderer(session)), monkeypatch)
    payload, path = _meter_payload(session.renderer_input.parent, monkeypatch)
    _append_rows(path, _request_row("one"), _response_row("one"))
    out, _err = _run(payload, monkeypatch, capsys)
    first = json.loads(session.renderer_input.read_text(encoding="utf-8"))
    expected = 0.001 + 0.0004 + 0.00004
    assert first["cost"]["total_cost_usd"] == pytest.approx(expected)
    assert "费用为估算（部分）" in out
    _run(payload, monkeypatch, capsys)
    again = json.loads(session.renderer_input.read_text(encoding="utf-8"))
    assert again["cost"]["total_cost_usd"] == pytest.approx(expected)
    _append_rows(path, _request_row("two"), _response_row("two"))
    _run(payload, monkeypatch, capsys)
    later = json.loads(session.renderer_input.read_text(encoding="utf-8"))
    assert later["cost"]["total_cost_usd"] == pytest.approx(2 * expected)


@pytest.mark.parametrize("renderer", [False, True])
def test_partial_settlement_visible_in_builtin_and_slots(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    renderer: bool,
) -> None:
    _write_session(
        _record(extras="slots", renderer=_renderer(session) if renderer else None),
        monkeypatch,
    )
    payload, path = _meter_payload(session.renderer_input.parent, monkeypatch)
    _append_rows(path, _request_row("one"), _response_row("one"))
    out, _err = _run(payload, monkeypatch, capsys)
    if renderer:
        rendered = json.loads(session.renderer_input.read_text(encoding="utf-8"))
        assert rendered["slots"]["cost_prefix"] == "≈（部分）"
        assert rendered["cost"]["total_cost_usd"] == pytest.approx(0.00144)
    else:
        assert "≈$0.00（部分）" in out
        assert out.count("部分") == 1


def test_signal_error_does_not_mark_account_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(statusline.time, "time", lambda: NOW)
    snapshot = _snapshot(_window("7d", 0.25, 604800))
    paths.ensure_private_dir(paths.state_dir())
    quota._write_cache(snapshot)
    path = paths.quota_cache_file()
    data = json.loads(path.read_text())
    sub = data["sources"]["sub"]
    sub.pop("model_signal_errors", None)
    path.write_text(json.dumps(data))
    assert quota.load_cache() == snapshot
    sub["model_signal_errors"] = ["model-a"]
    path.write_text(json.dumps(data))
    updated = quota.load_cache()
    assert updated is not None
    assert updated.items["sub"].model_signal_errors == ("model-a",)
    info = statusline.extra(_payload(), _record(), updated, cost_estimated=False)
    assert info.windows == snapshot.items["sub"].windows
    assert info.windows
    assert "额度旧值" not in statusline.format_extra(info)
    assert "额度旧值" not in str(statusline.to_slots(info))


def test_failed_quota_marks_previous_success_in_both_modes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(statusline.time, "time", lambda: NOW)
    recent = NOW - 3600
    snapshot = QuotaSnapshot(
        {
            "sub": SourceQuota(
                "sub",
                "codex",
                read_at=recent,
                failed_at=NOW,
                failure="upstream_error",
                windows=(
                    _window("5h", 0.5, 18000, NOW + 1),
                    _window("7d", 0.9, 604800, NOW - 1),
                ),
            )
        },
        NOW,
    )
    info = statusline.extra(_payload(), _record(), snapshot, cost_estimated=False)
    expected = (
        f"额度旧值（读取于 {time.strftime('%m-%d %H:%M', time.localtime(recent))}）"
    )
    assert expected in statusline.format_extra(info)
    after_limits = statusline.to_slots(info)["after_limits"]
    assert isinstance(after_limits, list)
    assert expected in after_limits
    assert [window.label for window in info.windows] == ["5h"]


def test_cost_absent_until_priced_response(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_session(_record(renderer=_renderer(session)), monkeypatch)
    payload = _payload("model-a")
    _run(payload, monkeypatch, capsys)
    given = json.loads(session.renderer_input.read_text(encoding="utf-8"))
    assert "total_cost_usd" not in given["cost"]


def test_cost_always_estimated(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """费用一律按目录条目的单价折算，openrouter 类来源同样标为估算（设计 1.6）。"""
    _write_session(_record(renderer=_renderer(session)), monkeypatch)
    payload, path = _meter_payload(session.renderer_input.parent, monkeypatch)
    _append_rows(
        path,
        _request_row("no-price", model="model-a"),
        _response_row("no-price", model="model-a"),
    )
    unpriced, _err = _run(payload, monkeypatch, capsys)
    assert "费用为估算" not in unpriced
    _append_rows(path, _request_row("priced"), _response_row("priced"))
    priced, _err = _run(payload, monkeypatch, capsys)
    assert "费用为估算（部分）" in priced
    later = {**payload, "model": {"id": "model-a"}}
    after, _err = _run(later, monkeypatch, capsys)
    assert "费用为估算（部分）" in after


def test_without_record_still_prints(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("CLAUDEX_SESSION_FILE", raising=False)
    out, err = _run(_payload(), monkeypatch, capsys)
    assert "Original Name" in out
    assert "$1.23" not in out
    assert err
    del session


def test_settlement_state_mtime_refreshed(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_session(_record(), monkeypatch)
    payload, path = _meter_payload(session.renderer_input.parent, monkeypatch)
    _append_rows(path, _request_row("one"), _response_row("one"))
    _run(payload, monkeypatch, capsys)
    (state,) = [p for p in paths.sessions_dir().iterdir() if p.name.startswith("cost-")]
    old = time.time() - 3 * 86400
    os.utime(state, (old, old))
    # 同一次响应再运行一次：不计费，但结算文件的修改时间照样刷新
    _run(payload, monkeypatch, capsys)
    assert state.stat().st_mtime > old + 86400
    del session


def test_settlement_state_location(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_session(_record(), monkeypatch)
    payload, path = _meter_payload(session.renderer_input.parent, monkeypatch)
    _append_rows(path, _request_row("one"), _response_row("one"))
    _run(payload, monkeypatch, capsys)
    states = [p for p in paths.sessions_dir().iterdir() if p.name.startswith("cost-")]
    assert len(states) == 1
    assert states[0].stat().st_mode & 0o777 == 0o600
    del session
