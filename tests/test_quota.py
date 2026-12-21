"""`claudex.quota`：订阅额度与余额的读取、缓存与按模型的查找（设计 §10.3）。

订阅来源的额度经假网关的 api-call 取得（应答照真实网关的形状），OpenRouter 的余额
由进程内的假服务给出。上游的地址都是虚构的。
"""

import fcntl
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest

from claudex import cli, config, paths, quota
from claudex.config import Config
from claudex.gateway import process
from conftest import CLIENT_KEY, MANAGEMENT_KEY, FakeGateway, free_port
from fake_gateway import cooldown, credential
from fake_services import FakeServices

type WriteConfig = Callable[[str], Path]
type WriteKeys = Callable[..., dict[str, str]]

CODEX_URL = "https://example.invalid/codex/usage"
AG_URL = "https://example.invalid/antigravity/quota"
ACCOUNT = "account-placeholder@example.invalid"
NOW = int(time.time())
AG_OBSERVED_AT = 1893456000 - 1  # 合成的首次重置时刻之前一秒

CONFIG = """
[gateway]
port = {port}

[sources.sub]
type = "codex"

[sources.ag]
type = "antigravity"

[sources.or]
type = "openrouter"
models = ["vendor/model-c"]

[profiles.main]
main = "sub/model-a"
fable = "sub/model-a"
opus = "sub/model-a"
sonnet = "ag/model-g"
haiku = "or/vendor/model-c"
"""


def _codex_body() -> dict[str, object]:
    return {
        "plan_type": "pro",
        "rate_limit": {
            "primary_window": {
                "limit_window_seconds": 18000,
                "used_percent": 12.5,
                "reset_at": NOW + 3600,
            },
            "secondary_window": {
                "limit_window_seconds": 604800,
                "used_percent": 40,
                "reset_at": NOW + 86400,
            },
        },
        # 键照 2026-11-08 的实测；balance 的类型没有读数，这里用字符串，数也认
        "credits": {
            "has_credits": True,
            "unlimited": False,
            "overage_limit_reached": False,
            "balance": "5.5",
            "approx_local_messages": [10, 20],
            "approx_cloud_messages": [3, 6],
        },
    }


def _ag_group(name: str, prefix: str, weekly: float, five: float) -> dict[str, object]:
    """Antigravity 的一组：照真实的应答，组带名字与说明，两个桶，桶里没有模型 id。"""
    return {
        "displayName": name,
        "description": "models in this group share the limits",
        "buckets": [
            {
                "bucketId": f"{prefix}-weekly",
                "displayName": f"{name} weekly",
                "remainingFraction": weekly,
                "resetTime": "2030-01-07T00:00:00Z",
                "window": "weekly",
            },
            {
                "bucketId": f"{prefix}-5h",
                "displayName": f"{name} 5h",
                "remainingFraction": five,
                "resetTime": "2030-01-01T00:00:00Z",
                "window": "5h",
                "description": "smooths out demand",
            },
        ],
    }


def _ag_body(groups: int = 1) -> dict[str, object]:
    """一组两桶，或者两组四桶。"""
    found = [_ag_group("Family A", "a", 0.9, 0.75)]
    if groups == 2:
        found.append(_ag_group("Family B", "b", 0.6, 0.2))
    return {"description": "quota summary", "groups": found}


def _gateway_data(
    *,
    codex_status: int = 200,
    ag_status: int = 200,
    credentials: bool = True,
    ag_groups: int = 1,
) -> dict[str, object]:
    files = [
        credential(
            "codex",
            "1",
            ACCOUNT,
            model_quotas={
                "model-image-a": {
                    "observed_at": NOW,
                    "signals": {
                        "X-Codex-Primary-Used-Percent": "30",
                        "X-Codex-Primary-Window-Minutes": "300",
                    },
                }
            },
        ),
        {
            **credential("antigravity", "2", ACCOUNT),
            "project_id": "project-placeholder",
        },
    ]
    return {
        "credentials": files if credentials else [],
        "api_calls": [
            {
                "auth_index": "1",
                "url": CODEX_URL,
                "status_code": codex_status,
                "body": json.dumps(_codex_body()),
            },
            {
                "auth_index": "2",
                "url": AG_URL,
                "status_code": ag_status,
                "body": json.dumps(_ag_body(ag_groups)),
            },
        ],
    }


@pytest.fixture
def env(
    write_config: WriteConfig,
    write_keys: WriteKeys,
    fake_gateway: FakeGateway,
    fake_services: FakeServices,
    monkeypatch: pytest.MonkeyPatch,
) -> Config:
    """配置、key、正在运行的假网关与假的 OpenRouter 余额接口。"""
    write_config(CONFIG.format(port=free_port()))
    write_keys("or")
    cfg = config.load_config(paths.config_file())
    monkeypatch.setattr(quota, "CODEX_USAGE_URL", CODEX_URL)
    monkeypatch.setattr(quota, "ANTIGRAVITY_QUOTA_URLS", (AG_URL,))
    monkeypatch.setattr(
        quota,
        "OPENROUTER_CREDITS_URL",
        f"{fake_services.openrouter.url}/api/v1/credits",
    )
    fake_services.openrouter.reply(
        "GET", "/api/v1/credits", {"data": {"total_credits": 20, "total_usage": 7.5}}
    )
    fake_gateway.set_data(_gateway_data())
    process.ensure_running(cfg, {})
    return cfg


def _cache_text() -> str:
    return paths.quota_cache_file().read_text(encoding="utf-8")


def test_subscription_request_contract(env: Config, fake_gateway: FakeGateway) -> None:
    quota.refresh(env)
    calls = {
        entry["body"]["url"]: entry["body"]
        for entry in fake_gateway.requests()
        if entry.get("path") == "/v8/management/requests/api-call"
        and isinstance(entry["body"], dict)
    }
    assert calls[CODEX_URL]["method"] == "GET"
    assert calls[AG_URL]["method"] == "POST"
    assert json.loads(calls[AG_URL]["data"]) == {"project": "project-placeholder"}
    for url in (CODEX_URL, AG_URL):
        assert calls[url]["header"]["Authorization"] == "Bearer $TOKEN$"


def test_balance_redirect_does_not_reach_target(
    env: Config, fake_services: FakeServices
) -> None:
    fake_services.openrouter.redirect(
        "/api/v1/credits", fake_services.releases.url + "/target"
    )
    item = quota.refresh(env).items["or"]
    assert item.failure == "upstream_error"
    assert len(fake_services.releases.requests) == 0


def test_codex_windows(env: Config) -> None:
    snapshot = quota.refresh(env)
    item = snapshot.items["sub"]
    assert item.failure is None
    assert item.read_at is not None
    windows = quota.windows_for(snapshot, "sub", "model-a")
    assert [(w.label, w.span_seconds) for w in windows] == [
        ("5h", 18000),
        ("7d", 604800),
    ]
    assert windows[0].used_fraction == pytest.approx(0.125)
    assert windows[0].resets_at == NOW + 3600
    assert item.credits == pytest.approx(5.5)


def test_codex_model_signals(env: Config) -> None:
    """逐模型的额度信号叫 model_signals，窗口记下信号的观测时刻。"""
    item = quota.refresh(env).items["sub"]
    signals = dict(item.model_signals)
    window = signals["model-image-a"][0]
    assert window.used_fraction == pytest.approx(0.3)
    assert window.span_seconds == 18000
    assert window.recorded_at == NOW
    cached = json.loads(_cache_text())["sources"]["sub"]
    assert "model_signals" in cached
    assert "images" not in cached


def test_window_labels_without_span() -> None:
    """取不到窗口长度：写“主窗口”“次窗口”，不露出 primary、secondary。"""
    body: dict[str, object] = {
        "rate_limit": {
            "primary_window": {"used_percent": 10},
            "secondary_window": {"used_percent": 20},
        }
    }
    windows = quota._codex_windows(body)
    assert [w.label for w in windows] == ["主窗口", "次窗口"]
    signals, errors = quota._model_signals(
        {
            "model_quotas": {
                "model-x": {
                    "observed_at": NOW,
                    "signals": {
                        "X-Codex-Primary-Used-Percent": "5",
                        "X-Codex-Secondary-Used-Percent": "6",
                    },
                }
            }
        }
    )
    assert not errors
    assert [w.label for w in signals[0][1]] == ["主窗口", "次窗口"]


def test_antigravity_bucket_without_names() -> None:
    """桶与组都取不到名字时写“额度”，不露出 bucket。"""
    nameless = {"groups": [{"buckets": [{"remainingFraction": 0.5, "window": "5h"}]}]}
    (bucket,) = quota._ag_buckets(nameless)
    assert (bucket.window.label, bucket.group) == ("额度 5h", "额度")
    no_span = {
        "groups": [{"displayName": "Family A", "buckets": [{"remainingFraction": 0.5}]}]
    }
    (bucket,) = quota._ag_buckets(no_span)
    assert bucket.window.label == "Family A 额度"


def _expired_snapshot(now: int) -> quota.QuotaSnapshot:
    windows = (
        quota.QuotaWindow("5h", 0.5, now - 60, 18000),
        quota.QuotaWindow("7d", 0.2, now + 3600, 604800),
    )
    signals = (
        (
            "model-image-a",
            (quota.QuotaWindow("5h", 0.3, now - 30, 18000, recorded_at=now - 7200),),
        ),
    )
    buckets = (
        quota.Bucket(quota.QuotaWindow("Family A 5h", 0.1, now - 1, 18000), "Family A"),
        quota.Bucket(quota.QuotaWindow("Family A 7d", 0.2, None, 604800), "Family A"),
    )
    return quota.QuotaSnapshot(
        {
            "sub": quota.SourceQuota(
                "sub",
                "codex",
                read_at=now - 3600,
                windows=windows,
                model_signals=signals,
            ),
            "ag": quota.SourceQuota("ag", "antigravity", read_at=now, buckets=buckets),
        },
        now,
    )


def test_windows_for_drops_expired() -> None:
    """重置时刻已经过去的窗口不交给状态栏。"""
    snapshot = _expired_snapshot(NOW)
    sub = quota.windows_for(snapshot, "sub", "model-a", now=NOW)
    assert [w.label for w in sub] == ["7d"]
    ag = quota.windows_for(snapshot, "ag", "model-g", now=NOW)
    assert [w.label for w in ag] == ["Family A 7d"]


def test_cli_quota_expired_and_model_signals(
    env: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """quota 里过期的窗口写“已过期（记于 <时刻>）”：逐模型信号取信号的观测时刻，
    其余取来源的读取时刻；逐模型信号称“模型 <id>”。"""
    del env
    now = int(time.time())
    monkeypatch.setattr(quota, "load_cache", lambda: _expired_snapshot(now))
    assert cli.main(["quota"]) == 0
    out = capsys.readouterr().out

    def moment(value: int) -> str:
        return time.strftime("%m-%d %H:%M", time.localtime(value))

    assert f"5h 已过期（记于 {moment(now - 3600)}）" in out
    assert f"模型 model-image-a：5h 已过期（记于 {moment(now - 7200)}）" in out
    assert "7d 已用 20%" in out
    assert "图像" not in out


def test_cli_quota_json_model_signals(
    env: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["quota", "--refresh", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    sub = payload["sources"]["sub"]
    assert "model_signals" in sub
    assert "images" not in sub
    del env


def test_antigravity_all_buckets_with_group_names(env: Config) -> None:
    snapshot = quota.refresh(env)
    now = AG_OBSERVED_AT
    # 桶里没有模型 id：不论当前是哪个模型，都返回这个来源的全部桶
    for gateway_id in ("model-g", "model-anything"):
        windows = quota.windows_for(snapshot, "ag", gateway_id, now=now)
        assert [(w.label, w.span_seconds) for w in windows] == [
            ("Family A 7d", 604800),
            ("Family A 5h", 18000),
        ]
    five = quota.windows_for(snapshot, "ag", "model-g", now=now)[1]
    assert five.used_fraction == pytest.approx(0.25)
    assert five.resets_at == 1893456000
    assert [b.group for b in snapshot.items["ag"].buckets] == ["Family A", "Family A"]


def test_antigravity_two_groups_four_buckets(
    env: Config, fake_gateway: FakeGateway
) -> None:
    fake_gateway.set_data(_gateway_data(ag_groups=2))
    windows = quota.windows_for(quota.refresh(env), "ag", "model-g", now=AG_OBSERVED_AT)
    assert [w.label for w in windows] == [
        "Family A 7d",
        "Family A 5h",
        "Family B 7d",
        "Family B 5h",
    ]
    fives = [w for w in windows if w.span_seconds == 18000]
    assert [w.used_fraction for w in fives] == pytest.approx([0.25, 0.8])


def test_windows_for_unknown_source(env: Config) -> None:
    assert quota.windows_for(quota.refresh(env), "nosuch", "model-g") == ()


def test_openrouter_balance(env: Config, fake_services: FakeServices) -> None:
    snapshot = quota.refresh(env)
    assert quota.balance_for(snapshot, "or") == pytest.approx(12.5)
    assert quota.balance_for(snapshot, "sub") is None
    request = fake_services.openrouter.requests[-1]
    assert request.headers["authorization"] == "Bearer fake-or-key"


def test_openrouter_truncated_response_keeps_balance_without_retry(
    env: Config, fake_services: FakeServices
) -> None:
    original = quota.refresh(env).items["or"]
    fake_services.openrouter.reply_truncated("GET", "/api/v1/credits", b'{"data": {')
    updated = quota.refresh(env).items["or"]
    assert updated.failure == "upstream_error"
    assert updated.balance == original.balance
    assert updated.read_at == original.read_at
    assert updated.failed_at is not None
    request_paths = [r.path for r in fake_services.openrouter.requests]
    assert request_paths == ["/api/v1/credits", "/api/v1/credits"]


def test_quota_recovery_replaces_failed_read_and_advances_read_at(
    env: Config,
    fake_services: FakeServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [NOW]
    monkeypatch.setattr(quota.time, "time", lambda: float(clock[0]))
    previous = quota.refresh(env).items["or"]
    fake_services.openrouter.reply("GET", "/api/v1/credits", {}, status=500)
    clock[0] += 60
    failed = quota.refresh(env).items["or"]
    assert failed.balance == previous.balance
    assert failed.read_at == NOW
    assert failed.failed_at == NOW + 60
    fake_services.openrouter.reply(
        "GET", "/api/v1/credits", {"data": {"total_credits": 20, "total_usage": 8}}
    )
    clock[0] += 60
    recovered = quota.refresh(env).items["or"]
    assert recovered.balance == 12
    assert recovered.read_at == NOW + 120
    assert recovered.failure is None
    assert recovered.failed_at is None


def test_negative_openrouter_balance_is_valid(
    env: Config, fake_services: FakeServices
) -> None:
    fake_services.openrouter.reply(
        "GET", "/api/v1/credits", {"data": {"total_credits": 1, "total_usage": 2}}
    )
    result = quota.refresh(env).items["or"]
    assert result.failure is None
    assert result.balance == -1


@pytest.mark.parametrize(
    ("provider", "value", "valid"),
    [
        ("codex", 0, True),
        ("codex", 100, True),
        ("codex", 101, False),
        ("ag", 0, True),
        ("ag", 1, True),
        ("ag", -0.01, False),
    ],
)
def test_source_proportion_boundaries(
    env: Config, fake_gateway: FakeGateway, provider: str, value: float, valid: bool
) -> None:
    data = _gateway_data()
    calls = cast("list[dict[str, object]]", data["api_calls"])
    if provider == "codex":
        body = {"rate_limit": {"primary_window": {"used_percent": value}}}
        calls[0]["body"] = json.dumps(body)
    else:
        body = {"groups": [{"buckets": [{"remainingFraction": value}]}]}
        calls[1]["body"] = json.dumps(body)
    fake_gateway.set_data(data)
    source_name = "sub" if provider == "codex" else provider
    item = quota.refresh(env).items[source_name]
    if valid:
        assert item.failure is None
        actual = (
            item.windows[0].used_fraction
            if provider == "codex"
            else item.buckets[0].window.used_fraction
        )
        assert actual == (value / 100 if provider == "codex" else 1 - value)
    else:
        assert item.failure == "response_invalid"
        assert item.read_at is None
        assert not item.windows
        assert not item.buckets


def test_cache_and_output_have_no_secrets(
    env: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    quota.refresh(env)
    text = _cache_text()
    for secret in (
        ACCOUNT,
        "project-placeholder",
        CLIENT_KEY,
        MANAGEMENT_KEY,
        "fake-or-key",
    ):
        assert secret not in text
    assert paths.quota_cache_file().stat().st_mode & 0o777 == 0o600
    assert cli.main(["quota", "--refresh"]) == 0
    assert cli.main(["quota", "--json"]) == 0
    captured = capsys.readouterr()
    for secret in (ACCOUNT, "project-placeholder", "fake-or-key"):
        assert secret not in captured.out + captured.err


def test_load_cache_round_trip(env: Config) -> None:
    snapshot = quota.refresh(env)
    loaded = quota.load_cache()
    assert loaded == snapshot


def test_load_cache_missing_or_bad() -> None:
    assert quota.load_cache() is None
    paths.ensure_private_dir(paths.state_dir())
    paths.quota_cache_file().write_text("{bad", encoding="utf-8")
    assert quota.load_cache() is None


def test_failure_keeps_last_good_data(env: Config, fake_gateway: FakeGateway) -> None:
    first = quota.refresh(env)
    fake_gateway.set_data(_gateway_data(codex_status=500))
    second = quota.refresh(env)
    item = second.items["sub"]
    assert item.failure == "upstream_error"
    assert item.failed_at is not None
    assert item.windows == first.items["sub"].windows
    assert item.read_at == first.items["sub"].read_at
    assert second.items["ag"].failure is None


@pytest.mark.parametrize("minutes", ["0", 0])
def test_zero_model_window_does_not_block_weekly_quota(
    env: Config, fake_gateway: FakeGateway, minutes: str | int
) -> None:
    data = _gateway_data()
    calls = cast("list[dict[str, object]]", data["api_calls"])
    calls[0]["body"] = json.dumps(
        {
            "rate_limit": {
                "primary_window": {"limit_window_seconds": 604800, "used_percent": 25},
                "secondary_window": None,
            }
        }
    )
    files = cast("list[dict[str, object]]", data["credentials"])
    files[0]["model_quotas"] = {
        "model-a": {
            "signals": {
                "X-Codex-Primary-Used-Percent": "0",
                "X-Codex-Primary-Window-Minutes": "10080",
                "X-Codex-Secondary-Used-Percent": "0",
                "X-Codex-Secondary-Window-Minutes": minutes,
            }
        }
    }
    fake_gateway.set_data(data)
    item = quota.refresh(env).items["sub"]
    assert item.failure is None
    (account,) = item.windows
    assert account.span_seconds == 604800
    assert account.used_fraction == pytest.approx(0.25)
    (primary,) = dict(item.model_signals)["model-a"]
    assert primary.span_seconds == 604800
    assert primary.used_fraction == pytest.approx(0)
    assert not item.model_signal_errors
    urls = [
        r["body"]["url"]
        for r in fake_gateway.requests()
        if r.get("path") == "/v8/management/requests/api-call"
        and isinstance(r["body"], dict)
    ]
    assert urls.count(CODEX_URL) == 1


@pytest.mark.parametrize("used", [-1, 101, "NaN", "Infinity"])
def test_invalid_model_signal_keeps_fresh_account_and_valid_windows(
    env: Config,
    fake_gateway: FakeGateway,
    used: int | str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(quota.time, "time", lambda: NOW)
    quota.refresh(env)
    data = _gateway_data()
    calls = cast("list[dict[str, object]]", data["api_calls"])
    calls[0]["body"] = json.dumps(
        {
            "rate_limit": {"primary_window": {"used_percent": 35}},
            "credits": {"balance": "4.5"},
        }
    )
    files = cast("list[dict[str, object]]", data["credentials"])
    files[0]["model_quotas"] = {
        "model-image-a": {
            "signals": {
                "X-Codex-Primary-Used-Percent": used,
                "X-Codex-Secondary-Used-Percent": "15",
            }
        },
        "model-b": {"signals": {"X-Codex-Primary-Used-Percent": "45"}},
    }
    fake_gateway.set_data(data)
    monkeypatch.setattr(quota.time, "time", lambda: NOW + 60)
    snapshot = quota.refresh(env)
    current = snapshot.items["sub"]
    assert current.failure is None
    assert current.read_at == NOW + 60
    assert current.credits == pytest.approx(4.5)
    (account,) = current.windows
    assert account.used_fraction == pytest.approx(0.35)
    assert current.model_signal_errors == ("model-image-a",)
    signals = dict(current.model_signals)
    (secondary,) = signals["model-image-a"]
    assert secondary.used_fraction == pytest.approx(0.15)
    assert signals["model-b"][0].used_fraction == pytest.approx(0.45)
    assert quota.load_cache() == snapshot


def test_failed_account_still_updates_model_signals(
    env: Config, fake_gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(quota.time, "time", lambda: NOW)
    old = quota.refresh(env).items["sub"]
    data = _gateway_data(codex_status=500)
    files = cast("list[dict[str, object]]", data["credentials"])
    files[0]["model_quotas"] = {
        "model-b": {"signals": {"X-Codex-Primary-Used-Percent": "55"}},
        "model-c": {
            "observed_at": "invalid",
            "signals": {"X-Codex-Primary-Used-Percent": "20"},
        },
    }
    fake_gateway.set_data(data)
    monkeypatch.setattr(quota.time, "time", lambda: NOW + 60)
    item = quota.refresh(env).items["sub"]
    assert item.failure == "upstream_error"
    assert item.read_at == old.read_at
    assert item.failed_at == NOW + 60
    assert item.windows == old.windows
    assert list(dict(item.model_signals)) == ["model-b"]
    assert item.model_signal_errors == ("model-c",)
    fake_gateway.set_data(_gateway_data())
    recovered = quota.refresh(env).items["sub"]
    assert recovered.failure is None
    assert not recovered.model_signal_errors


def test_model_errors_reported_separately_in_cli(
    env: Config, fake_gateway: FakeGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _gateway_data()
    files = cast("list[dict[str, object]]", data["credentials"])
    files[0]["model_quotas"] = {
        "model-a": {
            "signals": {
                "X-Codex-Primary-Used-Percent": "30",
                "X-Codex-Primary-Window-Minutes": -1,
                "X-Codex-Secondary-Used-Percent": "20",
                "X-Codex-Secondary-Reset-After-Seconds": "invalid-placeholder",
            }
        }
    }
    fake_gateway.set_data(data)
    assert cli.main(["quota", "--refresh"]) == 0
    out = capsys.readouterr().out
    assert any("[!]" in line and "model-a" in line for line in out.splitlines())
    assert "invalid-placeholder" not in out
    assert "invalid-placeholder" not in _cache_text()
    assert cli.main(["quota", "--json"]) == 0
    item = json.loads(capsys.readouterr().out)["sources"]["sub"]
    assert item["failure"] is None
    assert item["model_signal_errors"] == ["model-a"]
    assert item["model_signals"] == []
    assert item["windows"]
    assert quota.load_cache() is not None


@pytest.mark.parametrize(
    "payload",
    [{"sources": [], "written_at": 1}, {"sources": {"sub": []}, "written_at": 1}],
)
def test_invalid_quota_cache_structure_is_unavailable(payload: object) -> None:
    paths.ensure_private_dir(paths.state_dir())
    paths.quota_cache_file().write_text(json.dumps(payload), encoding="utf-8")
    assert quota.load_cache() is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("reset_at", float("nan")),
        ("limit_window_seconds", float("inf")),
        ("limit_window_seconds", 0),
        ("reset_at", 10**100),
    ],
)
def test_invalid_quota_time_fails_only_affected_source(
    env: Config,
    fake_gateway: FakeGateway,
    field: str,
    value: float | int,
) -> None:
    previous = quota.refresh(env)
    data = _gateway_data()
    calls = cast("list[dict[str, object]]", data["api_calls"])
    calls[0]["body"] = json.dumps(
        {"rate_limit": {"primary_window": {"used_percent": 10, field: value}}}
    )
    fake_gateway.set_data(data)
    updated = quota.refresh(env).items
    assert updated["sub"].failure == "response_invalid"
    assert updated["sub"].windows == previous.items["sub"].windows
    assert updated["or"].failure is None
    assert updated["or"].balance == previous.items["or"].balance


@pytest.mark.parametrize(
    ("source", "read_at"), [("other", 1_700_000_000), ("sub", 10**100)]
)
def test_invalid_stored_quota_identity_or_time_is_unavailable(
    source: str, read_at: int
) -> None:
    paths.ensure_private_dir(paths.state_dir())
    paths.quota_cache_file().write_text(
        json.dumps(
            {
                "written_at": NOW,
                "sources": {
                    "sub": {
                        "source": source,
                        "source_type": "codex",
                        "read_at": read_at,
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    assert quota.load_cache() is None


def test_rate_limited_is_cooldown(env: Config, fake_gateway: FakeGateway) -> None:
    fake_gateway.set_data(_gateway_data(ag_status=429))
    assert quota.refresh(env).items["ag"].failure == "credential_cooldown"


@pytest.mark.parametrize(
    "state",
    [
        {"disabled": True, "status": "disabled"},
        {"status": "disabled"},
        {"requires_sign_in": True, "unavailable": True, "status": "error"},
        {"unavailable": True, "status": "error", "status_message": "token expired"},
    ],
)
def test_unusable_credential_not_selected(
    env: Config, fake_gateway: FakeGateway, state: dict[str, Any]
) -> None:
    """停用与需要重新登录的凭据都不被选取；冷却中的照常选取。"""
    data = _gateway_data()
    files = cast("list[dict[str, object]]", data["credentials"])
    files[0] = {**files[0], **state}
    fake_gateway.set_data(data)
    assert quota.refresh(env).items["sub"].failure == "credential_missing"


def test_credential_state_shared_judgement() -> None:
    """诊断与选取共用的判断：停用、需要重新登录、冷却与可用。"""
    base = credential("codex", "1", ACCOUNT)
    assert quota.credential_state(base) == "usable"
    assert quota.credential_state({**base, "disabled": True}) == "disabled"
    assert quota.credential_state({**base, "status": "disabled"}) == "disabled"
    assert quota.credential_state({**base, "requires_sign_in": True}) == "sign_in"
    assert quota.credential_state({**base, "cooldowns": [cooldown()]}) == "cooling"
    assert quota.credential_state({**base, "quota_blocked": True}) == "cooling"
    assert quota.credential_usable({**base, "quota_blocked": True}) is True
    assert quota.credential_usable({**base, "requires_sign_in": True}) is False


def test_credential_error_state() -> None:
    """status 为 error 而不在冷却、也不要重新登录：错误状态，不可用。

    在冷却或者需要重新登录的仍按那两类算。
    """
    base = credential("codex", "1", ACCOUNT)
    errored = {**base, "status": "error", "unavailable": True}
    assert quota.credential_state(errored) == "error"
    assert quota.credential_usable(errored) is False
    assert quota.credential_state({**errored, "cooldowns": None}) == "error"
    assert quota.credential_state({**errored, "cooldowns": [cooldown()]}) == "cooling"
    assert quota.credential_state({**errored, "quota_blocked": True}) == "cooling"
    assert quota.credential_state({**errored, "requires_sign_in": True}) == "sign_in"


def test_missing_credential(env: Config, fake_gateway: FakeGateway) -> None:
    fake_gateway.set_data(_gateway_data(credentials=False))
    snapshot = quota.refresh(env)
    assert snapshot.items["sub"].failure == "credential_missing"
    assert snapshot.items["ag"].failure == "credential_missing"
    assert snapshot.items["or"].failure is None


def test_gateway_not_running(env: Config) -> None:
    process.stop(env)
    snapshot = quota.refresh(env)
    assert snapshot.items["sub"].failure == "management_error"
    assert snapshot.items["or"].failure is None


def test_openrouter_failure(env: Config, fake_services: FakeServices) -> None:
    quota.refresh(env)
    fake_services.openrouter.reply("GET", "/api/v1/credits", {"error": "x"}, status=500)
    item = quota.refresh(env).items["or"]
    assert item.failure == "upstream_error"
    assert item.balance == pytest.approx(12.5)


def test_only_one_refresh_at_a_time(env: Config, fake_services: FakeServices) -> None:
    quota.refresh(env)
    before = len(fake_services.openrouter.requests)
    with paths.quota_lock_file().open("a") as holder:
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
        snapshot = quota.refresh(env)
    assert len(fake_services.openrouter.requests) == before
    assert snapshot == quota.load_cache()


def test_cli_quota_text(env: Config, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["quota", "--refresh"]) == 0
    out = capsys.readouterr().out
    assert "sub" in out
    assert "5h 已用 12%" in out
    assert "余额 $12.50" in out
