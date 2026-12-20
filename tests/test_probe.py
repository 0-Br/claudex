"""`claudex.probe`：对模型能力的探测（设计 §11）。

以假网关的 `POST /v1/messages` 为对端，按 `rejections` 拒绝指定的特性。
"""

import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import cast

import pytest

from claudex import cli, config, lineup, paths, probe
from claudex.config import Config
from claudex.gateway import client as client_module
from claudex.gateway import process
from claudex.gateway.client import GatewayClient
from claudex.output import GatewayError, UsageError
from conftest import FakeGateway, free_port
from fake_gateway import credential, definition

type WriteConfig = Callable[[str], Path]
type WriteKeys = Callable[..., dict[str, str]]

pytestmark = pytest.mark.usefixtures("instant_lineup_clock")

ALL = ("low", "medium", "high", "xhigh", "max")

CONFIG = """
[gateway]
port = {port}

[sources.sub]
type = "codex"

[sources.oa]
type = "openai"
base_url = "https://example.invalid/v1"
models = ["model-h", "model-k"]

[models."oa/model-h"]
efforts = ["low", "high"]
context = 1000000

[models."oa/model-k"]
context = 1000000

[profiles.main]
main = "sub/model-a"
fable = "sub/model-a"
opus = "sub/model-a"
sonnet = "sub/model-a"
haiku = "oa/model-h"
"""


@pytest.fixture
def cfg(
    write_config: WriteConfig, write_keys: WriteKeys, fake_gateway: FakeGateway
) -> Config:
    write_config(CONFIG.format(port=free_port()))
    write_keys("oa")
    fake_gateway.set_data(
        {
            "definitions": {"codex": [definition("model-a")]},
            "rejections": {
                "model-a": ["image", "effort:xhigh", "effort:max"],
                "oa/model-h": ["tools"],
            },
            "messages": {"oa/model-k": {"status": 500, "body": {"error": "boom"}}},
        }
    )
    return config.load_config(paths.config_file())


def _efforts_sent(fake_gateway: FakeGateway, model: str) -> list[str]:
    levels: list[str] = []
    for entry in fake_gateway.requests():
        body = entry.get("body")
        if entry.get("path") != "/v1/messages" or not isinstance(body, dict):
            continue
        if body.get("model") != model:
            continue
        output_config = body.get("output_config")
        if isinstance(output_config, dict):
            levels.append(str(output_config.get("effort")))
    return levels


def test_subscription_model_all_checks(cfg: Config, fake_gateway: FakeGateway) -> None:
    (result,) = probe.probe(cfg, ["sub/model-a"])
    assert result.gateway_id == "model-a"
    assert result.reply is True
    assert result.tools is True
    assert result.image is False
    assert dict(result.efforts) == {
        "low": True,
        "medium": True,
        "high": True,
        "xhigh": False,
        "max": False,
    }
    assert result.efforts_note is None
    assert _efforts_sent(fake_gateway, "model-a") == list(ALL)
    assert result.suggestion == (
        '[models."sub/model-a"]',
        'efforts = ["low", "medium", "high"]',
    )


def test_probe_waits_for_route_before_sending_messages(
    cfg: Config, fake_gateway: FakeGateway
) -> None:
    empty = {"object": "list", "data": []}
    fake_gateway.set_data(
        {
            "startup": {"/v1/models": [empty, empty]},
            "definitions": {"codex": [definition("model-a", context_length=300000)]},
        }
    )
    (result,) = probe.probe(cfg, ["sub/model-a"])
    assert result.reply is True
    logged = fake_gateway.requests()
    requests = [e.get("path") for e in logged]
    assert requests[: requests.index("/v1/messages")].count("/v1/models") == 3
    assert requests.count("/v1/messages") == 8
    immediate = probe.probe(cfg, ["sub/model-a"])
    assert immediate == [result]
    delayed_messages = [e for e in logged if e.get("path") == "/v1/messages"]
    immediate_messages = [
        e
        for e in fake_gateway.requests()[len(logged) :]
        if e.get("path") == "/v1/messages"
    ]
    assert delayed_messages == immediate_messages


@pytest.mark.parametrize("provider", ["codex", "antigravity"])
@pytest.mark.parametrize("backup", ["other", "same", "cooling"])
def test_probe_requires_usable_registration_for_target(
    cfg: Config, fake_gateway: FakeGateway, provider: str, backup: str
) -> None:
    path = paths.config_file()
    text = path.read_text(encoding="utf-8").replace(
        'type = "codex"', f'type = "{provider}"'
    )
    path.write_text(text, encoding="utf-8")
    target = credential(provider, "1", "a@example.invalid", requires_sign_in=True)
    second = credential(
        provider, "2", "b@example.invalid", quota_blocked=backup == "cooling"
    )
    fake_gateway.set_data(
        {
            "definitions": {provider: [definition("model-a"), definition("model-b")]},
            "credentials": [second, target],
            "registrations": {
                str(target["name"]): ["model-a"],
                str(second["name"]): ["model-b" if backup == "other" else "model-a"],
            },
        }
    )
    (result,) = probe.probe(config.load_config(path), ["sub/model-a"])
    if backup == "other":
        assert _messages_for(fake_gateway, "model-a") == 0
        assert not result.reply
        assert "凭据" in (result.error or "")
    else:
        assert result.reply
        assert _messages_for(fake_gateway, "model-a") > 0
    del cfg


def test_sign_in_required_does_not_hide_a_registered_collision(
    cfg: Config, fake_gateway: FakeGateway
) -> None:
    fake_gateway.set_data(
        {
            "definitions": {
                "codex": [definition("model-a")],
                "antigravity": [definition("model-a")],
            },
            "credentials": [
                credential("codex", "1", "a@example.invalid"),
                credential(
                    "antigravity", "2", "b@example.invalid", requires_sign_in=True
                ),
            ],
        }
    )
    (result,) = probe.probe(cfg, ["sub/model-a"])
    assert "冲突" in (result.error or "")
    assert _messages_for(fake_gateway, "model-a") == 0


def test_probe_does_not_send_to_registered_collision_from_unconfigured_source(
    cfg: Config,
    fake_gateway: FakeGateway,
) -> None:
    fake_gateway.set_data(
        {
            "definitions": {
                "codex": [definition("model-a")],
                "antigravity": [definition("model-a")],
            }
        }
    )
    (result,) = probe.probe(cfg, ["sub/model-a"])
    assert not result.reply
    assert result.error is not None
    assert "冲突" in result.error
    assert _messages_for(fake_gateway, "model-a") == 0


@pytest.mark.parametrize("witness_arrives", [False, True])
def test_probe_requires_prefix_witness_when_target_id_is_always_present(
    cfg: Config,
    fake_gateway: FakeGateway,
    witness_arrives: bool,
) -> None:
    sources = {
        "openai-compatibility": [
            {
                "name": "legacy",
                "prefix": "legacy",
                "base-url": "https://example.invalid/v1",
                "keys": [{"api-key": "fake-legacy-key"}],
                "models": [{"name": "model-a"}, {"name": "witness"}],
            }
        ]
    }
    data = {"definitions": {"codex": [definition("model-a")]}}
    fake_gateway.set_data(data)
    process.ensure_running(
        cfg,
        lineup.static_metadata(cfg),
        extra={
            "api-keys": sources,
            "routing": {"force-model-prefix": False},
        },
    )
    paths.gateway_extra_file().write_text(
        json.dumps({"api-keys": sources}), encoding="utf-8"
    )
    old = {
        "data": [
            {"id": model_id}
            for model_id in (
                "model-a",
                "legacy/model-a",
                "legacy/witness",
                "witness",
            )
        ]
    }
    new = {
        "data": [
            {"id": model_id}
            for model_id in (
                "model-a",
                "legacy/model-a",
                "legacy/witness",
            )
        ]
    }
    responses = [old, old, old, new] if witness_arrives else [old] * 130
    fake_gateway.set_data({**data, "startup": {"/v1/models": responses}})
    before = len(fake_gateway.requests())
    (result,) = probe.probe(cfg, ["sub/model-a"])
    requests = [e.get("path") for e in fake_gateway.requests()[before:]]
    if witness_arrives:
        assert result.reply
        assert requests[: requests.index("/v1/messages")].count("/v1/models") == 4
    else:
        assert not result.reply
        assert result.error is not None
        assert "无法核实" in result.error
        assert "/v1/messages" not in requests
        (reused,) = probe.probe(cfg, ["sub/model-a"])
        assert reused == result
        assert _messages_for(fake_gateway, "model-a") == 0


@pytest.mark.parametrize("later", ["oa/model-h", "model-b", None])
def test_probe_waits_for_empty_registration(
    cfg: Config, fake_gateway: FakeGateway, later: str | None
) -> None:
    endpoint = "/v8/management/credentials/models"
    aliases = {"codex": [{"name": "model-a", "alias": "oa/model-h"}]}
    paths.gateway_extra_file().write_text(
        json.dumps({"oauth": {"model-alias": aliases}})
    )
    entry = credential("codex", "1", "fake@example.invalid")
    fake_gateway.set_data(
        {
            "credentials": [entry],
            "startup": {endpoint: [{"models": []}]},
            "registrations": {str(entry["name"]): [later] if later else []},
        }
    )
    (result,) = probe.probe(cfg, ["oa/model-h"])
    requests = [event.get("path") for event in fake_gateway.requests()]
    if later is None:
        assert requests.count(endpoint) > 2
    else:
        assert requests.count(endpoint) == 2
    if later == "model-b":
        assert result.reply, result.error
        before_probe = requests[: requests.index("/v1/messages")]
        assert before_probe.count(endpoint) == 2
    else:
        assert (result.reply, _messages_for(fake_gateway, "oa/model-h")) == (False, 0)
        assert ("冲突" if later else "无法核实") in (result.error or "")


@pytest.mark.parametrize("response", [{"models": []}, {"error": "failed"}])
def test_probe_distinguishes_empty_without_clues_from_failure(
    cfg: Config, fake_gateway: FakeGateway, response: dict[str, object]
) -> None:
    endpoint = "/v8/management/credentials/models"
    fake_gateway.set_data(
        {
            "credentials": [credential("codex", "1", "fake@example.invalid")],
            "startup": {endpoint: [response]},
        }
    )
    (result,) = probe.probe(cfg, ["oa/model-h"])
    count = sum(e.get("path") == endpoint for e in fake_gateway.requests())
    if "models" in response:
        assert count > 1
        assert _efforts_sent(fake_gateway, "oa/model-h") == ["low", "high"]
        assert result.reply, result.error
    else:
        assert (count, result.reply, _messages_for(fake_gateway, "oa/model-h")) == (
            1,
            False,
            0,
        )


@pytest.mark.parametrize("visible", [True, False])
def test_explicit_subscription_candidate_with_empty_registration(
    cfg: Config,
    fake_gateway: FakeGateway,
    monkeypatch: pytest.MonkeyPatch,
    visible: bool,
) -> None:
    path = paths.config_file()
    text = path.read_text().replace(
        'type = "codex"', 'type = "codex"\nmodels = ["model-a", "oa/model-h"]'
    )
    path.write_text(text)
    monkeypatch.setattr(process, "lineup_deadline", lambda *_args, **_kwargs: None)
    entry = credential("codex", "1", "fake@example.invalid")
    fake_gateway.set_data({"credentials": [entry] if visible else []})
    (result,) = probe.probe(config.load_config(path), ["oa/model-h"])
    assert result.reply is not visible
    if visible:
        assert "无法核实" in (result.error or "")
        assert _messages_for(fake_gateway, "oa/model-h") == 0
    del cfg


def test_no_extra_wait_for_other_credential_of_proven_source(
    cfg: Config, fake_gateway: FakeGateway
) -> None:
    endpoint = "/v8/management/credentials/models"
    empty = credential("codex", "2", "empty@example.invalid")
    fake_gateway.set_data(
        {
            "credentials": [credential("codex", "1", "user@example.invalid"), empty],
            "registrations": {str(empty["name"]): []},
            "definitions": {"codex": [definition("model-a")]},
        }
    )
    (result,) = probe.probe(cfg, ["sub/model-a"])
    assert result.reply, result.error
    assert sum(e.get("path") == endpoint for e in fake_gateway.requests()) == 2


def test_probe_checks_prefixed_registration_even_without_configured_subscription(
    cfg: Config,
    fake_gateway: FakeGateway,
) -> None:
    path = paths.config_file()
    text = path.read_text(encoding="utf-8")
    path.write_text(
        text.replace('[sources.sub]\ntype = "codex"\n', "").replace(
            '"sub/model-a"', '"oa/model-h"'
        ),
        encoding="utf-8",
    )
    fake_gateway.set_data({"definitions": {"antigravity": [definition("oa/model-h")]}})
    (result,) = probe.probe(config.load_config(path), ["oa/model-h"])
    assert not result.reply
    assert result.error is not None
    assert "冲突" in result.error
    assert _messages_for(fake_gateway, "oa/model-h") == 0
    del cfg


def test_probe_proves_normal_cold_start_and_reuse_with_single_prefixed_alias(
    cfg: Config,
    fake_gateway: FakeGateway,
) -> None:
    paths.gateway_extra_file().write_text(
        json.dumps(
            {
                "api-keys": {
                    "openai-compatibility": [
                        {
                            "name": "duplicate",
                            "prefix": "duplicate",
                            "base-url": "https://example.invalid/v1",
                            "keys": [{"api-key": "fake-duplicate-key"}],
                            "models": [{"name": "model-a"}],
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    for _ in range(2):
        (result,) = probe.probe(cfg, ["sub/model-a"])
        assert result.reply, result.error
    record = paths.gateway_pid_file().read_bytes()
    extra_path = paths.gateway_extra_file()
    extra = json.loads(extra_path.read_text(encoding="utf-8"))
    extra["debug"] = True
    extra_path.write_text(json.dumps(extra), encoding="utf-8")
    for _ in range(2):
        (result,) = probe.probe(cfg, ["sub/model-a"])
        assert result.reply, result.error
    assert paths.gateway_pid_file().read_bytes() == record
    starts = [e for e in fake_gateway.requests() if e.get("event") == "start"]
    assert len(starts) == 1


def test_generic_with_known_efforts_tests_only_supported(
    cfg: Config, fake_gateway: FakeGateway
) -> None:
    (result,) = probe.probe(cfg, ["oa/model-h"])
    assert result.gateway_id == "oa/model-h"
    assert result.tools is False
    assert result.image is True
    assert dict(result.efforts) == {"low": True, "high": True}
    assert result.efforts_note is not None
    assert "规则" in result.efforts_note
    assert _efforts_sent(fake_gateway, "oa/model-h") == ["low", "high"]
    assert 'input = ["text", "image"]' in result.suggestion


def test_unusable_model_probed_with_its_metadata(
    cfg: Config, fake_gateway: FakeGateway
) -> None:
    """不可用的模型照样可以探测，元数据取自它在不可用记录里的一份。"""
    del cfg
    path = paths.config_file()
    text = path.read_text(encoding="utf-8")
    path.write_text(
        text.replace(
            'efforts = ["low", "high"]\ncontext = 1000000\n',
            'efforts = ["low", "high"]\n',
        ),
        encoding="utf-8",
    )
    unusable = config.load_config(path)
    (result,) = probe.probe(unusable, ["oa/model-h"])
    assert result.reply is True
    assert dict(result.efforts) == {"low": True, "high": True}
    assert _efforts_sent(fake_gateway, "oa/model-h") == ["low", "high"]


@pytest.mark.parametrize("ref", ["sub/model-a", "oa/model-h"])
def test_explicit_empty_efforts_explains_source_limit(
    cfg: Config,
    fake_gateway: FakeGateway,
    ref: str,
) -> None:
    file = paths.config_file()
    text = file.read_text(encoding="utf-8")
    if ref.startswith("sub/"):
        text += '\n[models."sub/model-a"]\nefforts = []\n'
    else:
        text = text.replace('efforts = ["low", "high"]', "efforts = []")
    file.write_text(text, encoding="utf-8")
    (result,) = probe.probe(config.load_config(file), [ref])
    assert result.efforts == {}
    assert result.efforts_note is not None
    if ref.startswith("sub/"):
        assert "不能保证" in result.efforts_note
    else:
        assert "不向上游发送档位" in result.efforts_note
    assert _efforts_sent(fake_gateway, result.gateway_id) == []
    assert _messages_for(fake_gateway, result.gateway_id) == 3
    del cfg


def test_probe_timeouts() -> None:
    """发给模型的请求单独以 120 秒为超时；管理接口照旧 5 秒。"""
    assert probe.PROBE_TIMEOUT == 120.0
    assert client_module.REQUEST_TIMEOUT == 5.0


def _slow_model_k(fake_gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch) -> None:
    """oa/model-k 的应答等 1 秒，探测的超时缩到 0.3 秒，使它的请求超时。"""
    data = json.loads(fake_gateway.data_file.read_text(encoding="utf-8"))
    data["messages"] = {"oa/model-k": {"delay": 1.0}}
    fake_gateway.set_data(data)
    monkeypatch.setattr(probe, "PROBE_TIMEOUT", 0.3)


def _messages_for(fake_gateway: FakeGateway, model: str) -> int:
    return sum(
        1
        for entry in fake_gateway.requests()
        if entry.get("path") == "/v1/messages"
        and isinstance(entry.get("body"), dict)
        and cast("dict[str, object]", entry["body"]).get("model") == model
    )


def test_timeout_recorded_and_rest_continue(
    cfg: Config, fake_gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    """一个模型的请求超时、网关仍健康：失败记在这个模型上，其余模型照常探测。"""
    _slow_model_k(fake_gateway, monkeypatch)
    slow, other = probe.probe(cfg, ["oa/model-k", "sub/model-a"])
    assert slow.reply is False
    assert slow.error is not None
    assert "跳过" in slow.error
    assert (slow.tools, slow.image, dict(slow.efforts)) == (None, None, {})
    assert _messages_for(fake_gateway, "oa/model-k") == 1
    assert other.reply is True
    assert other.tools is True
    assert len(other.efforts) == len(ALL)


def test_truncated_reply_recorded_and_rest_continue(
    cfg: Config, fake_gateway: FakeGateway
) -> None:
    """应答体读到一半连接被关（IncompleteRead）：同样记在这个模型上，接着探测下一个。"""
    data = json.loads(fake_gateway.data_file.read_text(encoding="utf-8"))
    data["messages"] = {"oa/model-k": {"truncate": True}}
    fake_gateway.set_data(data)
    broken, other = probe.probe(cfg, ["oa/model-k", "sub/model-a"])
    assert broken.reply is False
    assert broken.error is not None
    assert "跳过" in broken.error
    assert other.reply is True
    assert len(other.efforts) == len(ALL)


def test_truncated_error_reply_recorded_and_rest_continue(
    cfg: Config, fake_gateway: FakeGateway
) -> None:
    """报错的应答体读到一半中断（HTTPError 分支里的 IncompleteRead）：同样只记在
    这个模型上，接着探测下一个。"""
    data = json.loads(fake_gateway.data_file.read_text(encoding="utf-8"))
    data["messages"] = {"oa/model-k": {"truncate": True, "status": 500}}
    fake_gateway.set_data(data)
    broken, other = probe.probe(cfg, ["oa/model-k", "sub/model-a"])
    assert broken.reply is False
    assert broken.error is not None
    assert "跳过" in broken.error
    assert other.reply is True


@pytest.mark.parametrize("failure", [400, 401, 403, 429, 500, 503, "transport"])
def test_uncertain_effort_never_produces_a_suggestion(
    cfg: Config,
    fake_gateway: FakeGateway,
    monkeypatch: pytest.MonkeyPatch,
    failure: int | str,
) -> None:
    send = GatewayClient.messages
    attempts: list[object] = []

    def fail_effort(
        client: GatewayClient, body: Mapping[str, object]
    ) -> tuple[int, str]:
        if body["model"] == "model-a" and "output_config" in body:
            attempts.append(body["output_config"])
            if isinstance(failure, int):
                return (
                    failure,
                    '{"error":{"type":"invalid_request_error","message":"opaque-marker"}}',
                )
            raise GatewayError("模拟传输失败")
        return send(client, body)

    monkeypatch.setattr(GatewayClient, "messages", fail_effort)
    first, other = probe.probe(cfg, ["sub/model-a", "oa/model-h"])
    assert first.reply
    assert first.error is not None
    assert "opaque-marker" not in first.error
    assert not first.suggestion
    assert attempts == [{"effort": "low"}]
    assert _messages_for(fake_gateway, "model-a") == 2
    assert other.reply


def test_parameter_name_alone_is_not_a_capability_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = GatewayClient(1, "fake-client", "fake-management")
    error = {
        "type": "invalid_request_error",
        "param": "tools",
        "message": "max_tokens too small for tools",
    }
    monkeypatch.setattr(
        client, "messages", lambda _body: (400, json.dumps({"error": error}))
    )
    with pytest.raises(GatewayError, match="无法判定"):
        probe._accepted(client, {"tools": [probe.PROBE_TOOL]}, "tools")


def test_cli_aborts_after_second_failure_without_reporting_first(
    cfg: Config,
    fake_gateway: FakeGateway,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    process.ensure_running(cfg, lineup.static_metadata(cfg))
    monkeypatch.setattr(GatewayClient, "healthy", lambda _self: False)
    assert cli.main(["probe", "sub/model-a", "oa/model-k", "oa/model-h"]) == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert "中止" in captured.err
    assert _messages_for(fake_gateway, "model-a") > 1
    assert _messages_for(fake_gateway, "oa/model-k") == 1
    assert _messages_for(fake_gateway, "oa/model-h") == 0


def test_unhealthy_gateway_aborts_batch(
    cfg: Config, fake_gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    """请求失败之后网关不健康：整批中止，不再探测下一个模型。"""
    process.ensure_running(cfg, lineup.static_metadata(cfg))
    _slow_model_k(fake_gateway, monkeypatch)
    monkeypatch.setattr(GatewayClient, "healthy", lambda _self: False)
    with pytest.raises(GatewayError):
        probe.probe(cfg, ["oa/model-k", "sub/model-a"])
    assert _messages_for(fake_gateway, "model-a") == 0


def test_cli_probe_image_wording(
    cfg: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["probe", "oa/model-h"]) == 0
    out = capsys.readouterr().out
    assert "  上游接受带图片的请求\n" in out
    assert "图片输入" not in out
    del cfg


def test_reply_failure_skips_the_rest(cfg: Config) -> None:
    (result,) = probe.probe(cfg, ["oa/model-k"])
    assert result.reply is False
    assert result.tools is None
    assert result.image is None
    assert dict(result.efforts) == {}
    assert result.error is not None
    assert "500" in result.error
    assert "boom" not in result.error


def test_several_refs(cfg: Config) -> None:
    results = probe.probe(cfg, ["sub/model-a", "oa/model-h"])
    assert [r.ref for r in results] == ["sub/model-a", "oa/model-h"]


@pytest.mark.parametrize("ref", ["nope/model-a", "not-a-ref"])
def test_usage_errors(cfg: Config, ref: str) -> None:
    with pytest.raises(UsageError):
        probe.probe(cfg, [ref])


def test_cli_probe(cfg: Config, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["probe", "sub/model-a"]) == 0
    out = capsys.readouterr().out
    assert "sub/model-a" in out
    assert "工具声明：接受" in out
    assert "工具调用：" not in out
    assert 'efforts = ["low", "medium", "high"]' in out
    del cfg


def test_cli_probe_needs_refs(cfg: Config) -> None:
    assert cli.main(["probe"]) == 2
    del cfg
