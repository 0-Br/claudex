"""`claudex.quota`：订阅额度与余额的读取、缓存与按模型的查找（设计 §10.3）。

订阅来源的额度经假网关的 api-call 取得（应答照真实网关的形状），OpenRouter 的余额
由进程内的假服务给出。上游的地址都是虚构的。
"""

import fcntl
import json
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from claudex import cli, config, paths, quota
from claudex.config import Config
from claudex.gateway import process
from conftest import CLIENT_KEY, MANAGEMENT_KEY, FakeGateway, free_port
from fake_gateway import credential
from fake_services import FakeServices

type WriteConfig = Callable[[str], Path]
type WriteKeys = Callable[..., dict[str, str]]

CODEX_URL = "https://example.invalid/codex/usage"
AG_URL = "https://example.invalid/antigravity/quota"
ACCOUNT = "account-placeholder@example.invalid"
NOW = int(time.time())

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

[tiers]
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


def test_codex_image_signals(env: Config) -> None:
    item = quota.refresh(env).items["sub"]
    images = dict(item.images)
    window = images["model-image-a"][0]
    assert window.used_fraction == pytest.approx(0.3)
    assert window.span_seconds == 18000


def test_antigravity_all_buckets_with_group_names(env: Config) -> None:
    snapshot = quota.refresh(env)
    # 桶里没有模型 id：不论当前是哪个模型，都返回这个来源的全部桶
    for gateway_id in ("model-g", "model-anything"):
        windows = quota.windows_for(snapshot, "ag", gateway_id)
        assert [(w.label, w.span_seconds) for w in windows] == [
            ("Family A 7d", 604800),
            ("Family A 5h", 18000),
        ]
    five = quota.windows_for(snapshot, "ag", "model-g")[1]
    assert five.used_fraction == pytest.approx(0.25)
    assert five.resets_at == 1893456000
    assert [b.group for b in snapshot.items["ag"].buckets] == ["Family A", "Family A"]


def test_antigravity_two_groups_four_buckets(
    env: Config, fake_gateway: FakeGateway
) -> None:
    fake_gateway.set_data(_gateway_data(ag_groups=2))
    windows = quota.windows_for(quota.refresh(env), "ag", "model-g")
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
    assert request.headers["authorization"] == "Bearer sk-test-or-placeholder"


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
        "sk-test-or-placeholder",
    ):
        assert secret not in text
    assert paths.quota_cache_file().stat().st_mode & 0o777 == 0o600
    assert cli.main(["quota", "--refresh"]) == 0
    assert cli.main(["quota", "--json"]) == 0
    captured = capsys.readouterr()
    for secret in (ACCOUNT, "project-placeholder", "sk-test-or-placeholder"):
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


def test_rate_limited_is_cooldown(env: Config, fake_gateway: FakeGateway) -> None:
    fake_gateway.set_data(_gateway_data(ag_status=429))
    assert quota.refresh(env).items["ag"].failure == "credential_cooldown"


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
