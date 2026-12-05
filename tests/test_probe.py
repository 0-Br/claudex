"""`claudex.probe`：对模型能力的探测（设计 §11）。

以假网关的 `POST /v1/messages` 为对端，按 `rejections` 拒绝指定的特性。
"""

from collections.abc import Callable
from pathlib import Path

import pytest

from claudex import cli, config, paths, probe
from claudex.config import Config
from claudex.output import UsageError
from conftest import FakeGateway, free_port
from fake_gateway import definition

type WriteConfig = Callable[[str], Path]
type WriteKeys = Callable[..., dict[str, str]]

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


def test_reply_failure_skips_the_rest(cfg: Config) -> None:
    (result,) = probe.probe(cfg, ["oa/model-k"])
    assert result.reply is False
    assert result.tools is None
    assert result.image is None
    assert dict(result.efforts) == {}
    assert result.error is not None
    assert "500" in result.error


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
    assert 'efforts = ["low", "medium", "high"]' in out
    del cfg


def test_cli_probe_needs_refs(cfg: Config) -> None:
    assert cli.main(["probe"]) == 2
    del cfg
