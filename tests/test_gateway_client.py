"""`claudex.gateway.client`：对本机网关的请求，以假网关的进程为对端。"""

import socket
import subprocess
from collections.abc import Iterator

import pytest
import yaml

from claudex import paths
from claudex.gateway.client import GatewayClient
from claudex.output import GatewayError
from conftest import CLIENT_KEY, MANAGEMENT_KEY, FakeGateway, Roots, free_port
from fake_gateway import credential, definition, v8_config
from fake_services import FakeServices


def _start(fake_gateway: FakeGateway, roots: Roots) -> subprocess.Popen[bytes]:
    config_file = paths.gateway_config_file()
    config_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    document = v8_config(
        0,
        CLIENT_KEY,
        MANAGEMENT_KEY,
        auth_dir=roots.data / "auth",
        generic={"or": ["vendor/model-c"]},
    )
    config_file.write_text(yaml.safe_dump(document), encoding="utf-8")
    return subprocess.Popen(
        [str(fake_gateway.binary), "-config", str(config_file)],
        cwd=roots.state,
        stdout=subprocess.PIPE,
    )


@pytest.fixture
def port(fake_gateway: FakeGateway, roots: Roots) -> Iterator[int]:
    """启动假网关并等到就绪，返回端口。"""
    fake_gateway.set_data(
        {
            "definitions": {"codex": [definition("model-a")]},
            "credentials": [credential("codex", "1", "user@example.invalid")],
            "api_calls": [
                {
                    "auth_index": "1",
                    "url": "https://example.invalid/usage",
                    "status_code": 200,
                    "body": "{}",
                }
            ],
        }
    )
    process = _start(fake_gateway, roots)
    try:
        yield fake_gateway.bound_port(process)
    finally:
        process.terminate()
        process.wait(timeout=5)


def _assert_no_keys(error: GatewayError) -> None:
    text = f"{error.message}\n{error.fix or ''}"
    assert CLIENT_KEY not in text
    assert MANAGEMENT_KEY not in text


def test_models(port: int) -> None:
    client = GatewayClient(port, CLIENT_KEY, MANAGEMENT_KEY)
    assert {"or/vendor-model-c", "model-a"} <= set(client.models())


def test_model_definitions(port: int) -> None:
    client = GatewayClient(port, CLIENT_KEY, MANAGEMENT_KEY)
    entries = client.model_definitions("codex")
    assert [entry["id"] for entry in entries] == ["model-a"]
    assert client.model_definitions("antigravity") == []


def test_credentials(port: int) -> None:
    client = GatewayClient(port, CLIENT_KEY, MANAGEMENT_KEY)
    files = client.credentials()
    assert files[0]["provider"] == "codex"


def test_registered_model_ids_encode_name_and_omit_query_from_log(
    port: int,
    fake_gateway: FakeGateway,
) -> None:
    name = "fake credential +?#.json"
    fake_gateway.set_data({"registrations": {name: ["model-a", "model-b"]}})
    client = GatewayClient(port, CLIENT_KEY, MANAGEMENT_KEY)
    assert client.registered_model_ids(name) == {"model-a", "model-b"}
    assert client.registered_model_ids("not-registered.json") == frozenset()
    logged = fake_gateway.requests()[-2:]
    assert [request["path"] for request in logged] == [
        "/v8/management/credentials/models"
    ] * 2
    assert all(
        name not in str(request) and "name=" not in str(request) for request in logged
    )


@pytest.mark.parametrize("status", [200, 401])
def test_registry_failure_does_not_expose_name_query_or_body(
    fake_services: FakeServices,
    status: int,
) -> None:
    name = "fake credential +?#.json"
    marker = "fake-response-marker"
    service = fake_services.openrouter
    service.reply(
        "GET", "/v8/management/credentials/models", {"error": marker}, status=status
    )
    port = int(service.url.rsplit(":", 1)[1])
    with pytest.raises(GatewayError) as caught:
        GatewayClient(port, CLIENT_KEY, MANAGEMENT_KEY).registered_model_ids(name)
    text = str(caught.value)
    assert name not in text
    assert "name=" not in text
    assert marker not in text
    _assert_no_keys(caught.value)


@pytest.mark.parametrize("management", [False, True])
def test_gateway_redirect_stops_at_first_service(
    fake_services: FakeServices, management: bool
) -> None:
    service = fake_services.openrouter
    path = "/v8/management/credentials" if management else "/v1/models"
    service.redirect(path, fake_services.releases.url + "/target")
    client = GatewayClient(
        int(service.url.rsplit(":", 1)[1]), CLIENT_KEY, MANAGEMENT_KEY
    )
    with pytest.raises(GatewayError) as caught:
        (client.credentials if management else client.models)()
    assert len(fake_services.releases.requests) == 0
    assert "302" in caught.value.message
    _assert_no_keys(caught.value)


def test_api_call(port: int) -> None:
    client = GatewayClient(port, CLIENT_KEY, MANAGEMENT_KEY)
    status, body = client.api_call(
        "1", "GET", "https://example.invalid/usage", {"Accept": "application/json"}
    )
    assert (status, body) == (200, "{}")


def test_messages(port: int, fake_gateway: FakeGateway) -> None:
    client = GatewayClient(port, CLIENT_KEY, MANAGEMENT_KEY)
    status, text = client.messages(
        {"model": "model-a", "max_tokens": 8, "messages": []}
    )
    assert status == 200
    assert '"type": "message"' in text
    sent = [e for e in fake_gateway.requests() if e.get("path") == "/v1/messages"]
    assert sent[-1]["anthropic_version"] == "2023-06-01"


def test_healthy_true(port: int) -> None:
    assert GatewayClient(port, CLIENT_KEY, MANAGEMENT_KEY).healthy() is True


def test_wrong_client_key(port: int) -> None:
    wrong = "c" * 64
    client = GatewayClient(port, wrong, MANAGEMENT_KEY)
    assert client.healthy() is False
    with pytest.raises(GatewayError) as caught:
        client.models()
    assert f"127.0.0.1:{port}" in caught.value.message
    assert "401" in caught.value.message
    assert wrong not in caught.value.message
    _assert_no_keys(caught.value)


def test_wrong_management_key(port: int) -> None:
    wrong = "d" * 64
    client = GatewayClient(port, CLIENT_KEY, wrong)
    with pytest.raises(GatewayError) as caught:
        client.credentials()
    assert "401" in caught.value.message
    assert wrong not in caught.value.message
    _assert_no_keys(caught.value)


def test_not_listening() -> None:
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
        client = GatewayClient(port, CLIENT_KEY, MANAGEMENT_KEY)
        assert client.healthy() is False
        assert client.models_status() is None
        with pytest.raises(GatewayError) as caught:
            client.models()
    assert f"127.0.0.1:{port}" in caught.value.message
    _assert_no_keys(caught.value)


def test_models_status(port: int) -> None:
    assert GatewayClient(port, CLIENT_KEY, MANAGEMENT_KEY).models_status() == 200
    assert GatewayClient(port, "c" * 64, MANAGEMENT_KEY).models_status() == 401


def test_models_status_does_not_treat_short_body_as_not_listening(
    fake_services: FakeServices,
) -> None:
    service = fake_services.openrouter
    service.reply_truncated("GET", "/v1/models", b'{"data": [')
    port = int(service.url.rsplit(":", 1)[1])
    with pytest.raises(GatewayError):
        GatewayClient(port, CLIENT_KEY, MANAGEMENT_KEY).models_status()
    assert [r.path for r in service.requests] == ["/v1/models"]


def test_ignores_proxy_environment(port: int, monkeypatch: pytest.MonkeyPatch) -> None:
    unused = free_port()
    for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{unused}")
    monkeypatch.setenv("no_proxy", "")
    assert GatewayClient(port, CLIENT_KEY, MANAGEMENT_KEY).healthy() is True


def test_bad_shape_is_error(fake_services: FakeServices) -> None:
    fake_services.openrouter.reply("GET", "/v1/models", {"unexpected": True})
    service_port = int(fake_services.openrouter.url.rsplit(":", 1)[1])
    with pytest.raises(GatewayError) as caught:
        GatewayClient(service_port, CLIENT_KEY, MANAGEMENT_KEY).models()
    _assert_no_keys(caught.value)


def test_timeout_is_configurable() -> None:
    assert GatewayClient(1, CLIENT_KEY, MANAGEMENT_KEY).timeout > 0
    assert GatewayClient(1, CLIENT_KEY, MANAGEMENT_KEY, timeout=0.5).timeout == 0.5
