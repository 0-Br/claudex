"""`claudex.statusline`：状态栏适配器（设计 §10.1、§10.2）。

输入照 Claude Code 状态栏的字段表构造；渲染器是临时目录里的一条 shell 命令，把收到
的 JSON 记下来再打印一行。后台的额度刷新换成记录调用的替身。
"""

import copy
import io
import json
import os
import time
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
    assert slots["after_model"] == ["Fast"]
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


def test_cost_settlement(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_session(_record(renderer=_renderer(session)), monkeypatch)
    payload = _payload("or/vendor-model-c")
    _run(payload, monkeypatch, capsys)
    first = json.loads(session.renderer_input.read_text(encoding="utf-8"))
    # 1000×1e-6 + 200×2e-6 + 400×1e-7 + 100×1e-6（缓存写没有单价时按输入单价）
    expected = 0.001 + 0.0004 + 0.00004 + 0.0001
    assert first["cost"]["total_cost_usd"] == pytest.approx(expected)
    _run(payload, monkeypatch, capsys)
    again = json.loads(session.renderer_input.read_text(encoding="utf-8"))
    assert again["cost"]["total_cost_usd"] == pytest.approx(expected)
    later = copy.deepcopy(payload)
    window = _get(later, "context_window")
    assert isinstance(window, dict)
    cast("dict[str, object]", window)["total_input_tokens"] = 3000
    # 累计数变了而这次响应的用量没变（累计可能含 subagent 的用量，没有核实）：不再结算
    _run(later, monkeypatch, capsys)
    third = json.loads(session.renderer_input.read_text(encoding="utf-8"))
    assert third["cost"]["total_cost_usd"] == pytest.approx(expected)
    # 下一次主对话响应的用量不同：加上这一次的费用
    following = copy.deepcopy(later)
    usage = _get(following, "context_window", "current_usage")
    assert isinstance(usage, dict)
    cast("dict[str, object]", usage)["input_tokens"] = 2000
    _run(following, monkeypatch, capsys)
    fourth = json.loads(session.renderer_input.read_text(encoding="utf-8"))
    second_response = 0.002 + 0.0004 + 0.00004 + 0.0001
    assert fourth["cost"]["total_cost_usd"] == pytest.approx(expected + second_response)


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
    # 还没有一次计得出费用的响应：没有费用，也不标估算
    unpriced, _err = _run(_payload("model-a"), monkeypatch, capsys)
    assert "费用为估算" not in unpriced
    priced, _err = _run(_payload("or/vendor-model-c"), monkeypatch, capsys)
    assert "费用为估算" in priced
    # 此后整个会话都标为估算
    later, _err = _run(_payload("model-a", level="high"), monkeypatch, capsys)
    assert "费用为估算" in later


def test_without_record_still_prints(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("CLAUDEX_SESSION_FILE", raising=False)
    out, err = _run(_payload(), monkeypatch, capsys)
    assert "Original Name" in out
    assert err
    del session


def test_settlement_state_mtime_refreshed(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_session(_record(), monkeypatch)
    payload = _payload("or/vendor-model-c")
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
    _run(_payload("or/vendor-model-c"), monkeypatch, capsys)
    states = [p for p in paths.sessions_dir().iterdir() if p.name.startswith("cost-")]
    assert len(states) == 1
    assert states[0].stat().st_mode & 0o777 == 0o600
    del session
