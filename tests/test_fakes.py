"""测试设施自身的用例：隔离的环境、伪造的主配置、假网关与进程内的假服务。"""

import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
import yaml

from claudex import keys, paths
from conftest import (
    FakeClaude,
    FakeGateway,
    MainClaude,
    Roots,
    free_port,
    subprocess_env,
)
from fake_gateway import credential, definition, image_definition, v8_config
from fake_services import FakeServices

CLIENT = "a" * 64
MANAGEMENT = "b" * 64
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_READY_TIMEOUT = 10.0


def test_gateway_cleanup_identity(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """历史事件中的 PID 已被复用，夹具退出时不能向当前实例发信号。"""

    def unexpected(*_args: object) -> None:
        pytest.fail("清理向无关进程发送了信号")

    monkeypatch.setattr(os, "kill", unexpected)
    monkeypatch.setattr(signal, "pidfd_send_signal", unexpected)
    gateway: FakeGateway = request.getfixturevalue("fake_gateway")
    gateway.log_file.parent.mkdir(parents=True, exist_ok=True)
    event = {
        "event": "start",
        "pid": os.getpid(),
        "start_ticks": -1,
        "argv": ["-config", str(paths.gateway_config_file())],
    }
    gateway.log_file.write_text(json.dumps(event) + "\n", encoding="utf-8")


def _request(
    port: int,
    method: str,
    path: str,
    headers: dict[str, str] | None = None,
    body: object = None,
) -> tuple[int, object]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=data,
        method=method,
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with _OPENER.open(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        with error:
            return error.code, json.loads(error.read())


def _client(port: int, path: str) -> tuple[int, object]:
    return _request(port, "GET", path, {"Authorization": f"Bearer {CLIENT}"})


def _management(port: int, path: str, body: object = None) -> tuple[int, object]:
    method = "GET" if body is None else "POST"
    return _request(port, method, path, {"Authorization": f"Bearer {MANAGEMENT}"}, body)


def _write_yaml(path: Path, document: dict[str, object]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    path.chmod(0o600)


DATA: dict[str, object] = {
    "definitions": {
        "codex": [
            definition("model-a", display_name="Model A", context_length=400000),
            definition("model-b", levels=["low", "medium", "high"]),
            image_definition("model-image-a"),
        ],
        "antigravity": [
            definition(
                "model-g",
                thinking={
                    "levels": ["low", "high"],
                    "min": 128,
                    "max": 32768,
                    "dynamic_allowed": True,
                    "zero_allowed": False,
                },
            ),
            definition("model-g-plain", thinking=None),
            definition(
                "model-g-image",
                context_length=None,
                outputs=["text", "image"],
            ),
        ],
    },
    "hidden": ["model-b"],
    "credentials": [
        credential(
            "codex",
            "1",
            "user@example.invalid",
            signals={"X-Codex-Primary-Used-Percent": "12"},
            model_quotas={"model-image-a": {"observed_at": 1, "signals": {}}},
        )
    ],
    "api_calls": [
        {
            "auth_index": "1",
            "url": "https://example.invalid/usage",
            "status_code": 200,
            "body": '{"ok": true}',
        }
    ],
    "messages": {"or/vendor-model-c": {"status": 400, "body": {"error": "bad"}}},
}


@pytest.fixture
def running(
    fake_gateway: FakeGateway, roots: Roots, request: pytest.FixtureRequest
) -> Iterator[tuple[int, Path]]:
    """启动假网关，返回端口与配置文件；可经间接参数传入启动序列。"""
    config_file = paths.gateway_config_file()
    document = v8_config(
        0,
        CLIENT,
        MANAGEMENT,
        auth_dir=roots.data / "auth",
        generic={"or": ["vendor/model-c"]},
    )
    _write_yaml(config_file, document)
    startup: object = getattr(request, "param", None)
    fake_gateway.set_data(DATA if startup is None else {**DATA, "startup": startup})
    env = {**os.environ, "WRITABLE_PATH": str(roots.state)}
    process = subprocess.Popen(
        [str(fake_gateway.binary), "-config", str(config_file)],
        cwd=roots.state,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        port = fake_gateway.bound_port(process)
        assert _client(port, "/v1/models")[0] == 200
        yield port, config_file
    finally:
        process.terminate()
        process.wait(timeout=5)
        assert process.stderr is not None
        process.stderr.close()


# --------------------------------------------------------------------------
# 隔离的环境与伪造的主配置


_FETCH = """\
import sys
import urllib.request

try:
    with urllib.request.urlopen(sys.argv[1], timeout=5) as response:
        sys.stdout.write(str(response.status))
except OSError as error:
    sys.stdout.write(type(error).__name__)
"""


def _fetch_in_subprocess(url: str) -> str:
    result = subprocess.run(
        [sys.executable, "-I", "-c", _FETCH, url],
        env=subprocess_env(),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return result.stdout


def test_subprocess_env_reaches_local_and_blocks_external(
    fake_services: FakeServices,
) -> None:
    fake_services.openrouter.reply("GET", "/probe", {"ok": True})
    # 本机的假服务照常可达（不经代理）
    assert _fetch_in_subprocess(f"{fake_services.openrouter.url}/probe") == "200"
    # 外部地址经不可达的代理，立即失败，不会联网
    assert _fetch_in_subprocess("http://example.invalid/") == "URLError"
    requests = fake_services.openrouter.requests
    assert [r.path for r in requests] == ["/probe"]


def test_subprocess_ignores_external_startup_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    startup = tmp_path / "init.bash"
    startup.write_text("printf external", encoding="utf-8")
    (tmp_path / "sitecustomize.py").write_text(
        "import sys; sys.stdout.write('external')", encoding="utf-8"
    )
    monkeypatch.setenv("BASH_ENV", str(startup))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    for cmd in (["bash", "-c", ":"], [sys.executable, "-P", "-c", "pass"]):
        control = subprocess.run(cmd, capture_output=True, check=True, timeout=10)
        assert control.stdout == b"external"
        result = subprocess.run(
            cmd, env=subprocess_env(), capture_output=True, check=True, timeout=10
        )
        assert result.stdout == b""


def test_inherited_variables_cleared() -> None:
    assert not [name for name in os.environ if name.startswith("ANTHROPIC_")]
    assert "CLAUDE_CONFIG_DIR" not in os.environ
    claudex_vars = {name for name in os.environ if name.startswith("CLAUDEX_")}
    assert claudex_vars == {*paths.ROOT_ENVS, "CLAUDEX_CLAUDE_BIN"}


def test_claude_is_the_fake(fake_claude: FakeClaude, tmp_path: Path) -> None:
    assert os.environ["CLAUDEX_CLAUDE_BIN"] == str(fake_claude.path)
    assert fake_claude.path.is_relative_to(tmp_path)


def test_fake_claude_records_auth_presence_without_environment_values(
    fake_claude: FakeClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = "irrelevant-environment-placeholder"
    token = "test-auth-token-placeholder"
    monkeypatch.setenv("UNRELATED_TEST_VALUE", marker)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", token)
    result = subprocess.run(
        [str(fake_claude.path)], capture_output=True, timeout=10, check=False
    )
    assert result.returncode == 0
    raw = fake_claude.record_file.read_text(encoding="utf-8")
    if marker in raw or token in raw:
        pytest.fail("假客户端记录了不应落盘的合成环境变量值", pytrace=False)
    (record,) = fake_claude.runs()
    assert record["cleared_env_present"] == ["ANTHROPIC_AUTH_TOKEN"]


def test_roots_are_temporary(roots: Roots, tmp_path: Path) -> None:
    assert Path.home() == roots.home
    for root in (
        paths.config_dir(),
        paths.data_dir(),
        paths.state_dir(),
        paths.cache_dir(),
        paths.gateway_versions_dir(),
        paths.bin_dir(),
    ):
        assert root.is_relative_to(tmp_path)


def test_config_and_data_dirs_not_created(roots: Roots) -> None:
    assert not roots.config.exists()
    assert not roots.data.exists()


def test_main_claude_layout(main_claude: MainClaude, roots: Roots) -> None:
    assert main_claude.dir == roots.home / ".claude"
    assert main_claude.json == roots.home / ".claude.json"
    for name in ("CLAUDE.md", "rules", "skills", "projects", "settings.json"):
        assert (main_claude.dir / name).exists(), name
    credentials = (main_claude.dir / ".credentials.json").read_text(encoding="utf-8")
    assert "placeholder" in credentials
    assert isinstance(json.loads((main_claude.dir / "settings.json").read_text()), dict)
    assert isinstance(json.loads(main_claude.json.read_text()), dict)


def test_main_claude_snapshot_detects_changes(main_claude: MainClaude) -> None:
    before = main_claude.snapshot()
    assert main_claude.snapshot() == before
    (main_claude.dir / "settings.json").write_text("{}", encoding="utf-8")
    assert main_claude.snapshot() != before


def test_main_claude_snapshot_covers_json(main_claude: MainClaude) -> None:
    before = main_claude.snapshot()
    main_claude.json.write_text('{"changed": true}', encoding="utf-8")
    assert main_claude.snapshot() != before


def test_write_keys(write_keys: Callable[..., dict[str, str]]) -> None:
    values = write_keys("or", "plan")
    assert keys.read_client_key() == values["client"]
    assert keys.read_management_key() == values["management"]
    assert keys.read_source_key("or") == values["or"]
    assert keys.read_source_key("plan") == values["plan"]


# --------------------------------------------------------------------------
# 假网关


def test_gateway_rewrites_config_in_place(running: tuple[int, Path]) -> None:
    _port, config_file = running
    deadline = time.monotonic() + _READY_TIMEOUT
    content: dict[str, dict[str, object]] = {}
    while time.monotonic() < deadline:
        content = yaml.safe_load(config_file.read_text(encoding="utf-8"))
        if "server-id" in content["server"]:
            break
        time.sleep(0.05)
    secret = content["management"]["secret-key"]
    assert isinstance(secret, str)
    assert secret.startswith("$2a$")
    assert len(secret) == 60
    assert MANAGEMENT not in config_file.read_text(encoding="utf-8")
    assert "server-id" in content["server"]


def test_gateway_keeps_inode(fake_gateway: FakeGateway, roots: Roots) -> None:
    config_file = paths.gateway_config_file()
    _write_yaml(config_file, v8_config(0, CLIENT, MANAGEMENT, auth_dir=roots.data))
    inode = config_file.stat().st_ino
    process = subprocess.Popen(
        [str(fake_gateway.binary), "-config", str(config_file)],
        cwd=roots.home,
        stdout=subprocess.PIPE,
    )
    try:
        fake_gateway.bound_port(process)
        deadline = time.monotonic() + _READY_TIMEOUT
        while "$2a$" not in config_file.read_text(encoding="utf-8"):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        assert config_file.stat().st_ino == inode
    finally:
        process.terminate()
        process.wait(timeout=5)


def test_gateway_process_exe_is_binary(
    fake_gateway: FakeGateway, running: tuple[int, Path]
) -> None:
    del running
    log = fake_gateway.requests()
    start = next(entry for entry in log if entry.get("event") == "start")
    pid = start["pid"]
    assert isinstance(pid, int)
    assert Path(f"/proc/{pid}/exe").resolve() == fake_gateway.binary.resolve()
    assert fake_gateway.binary == paths.gateway_link()
    assert fake_gateway.binary.readlink() == (
        paths.gateway_versions_dir() / fake_gateway.version / "cli-proxy-api"
    )


def test_gateway_records_start_environment(
    fake_gateway: FakeGateway, running: tuple[int, Path], roots: Roots
) -> None:
    del running
    start = next(e for e in fake_gateway.requests() if e.get("event") == "start")
    assert start["cwd"] == str(roots.state)
    assert start["writable_path"] == str(roots.state)
    assert (roots.state / "logs").is_dir()


def test_models_requires_client_key(running: tuple[int, Path]) -> None:
    port, _config = running
    assert _request(port, "GET", "/v1/models")[0] == 401
    status, _payload = _request(port, "GET", "/v1/models", {"x-api-key": CLIENT})
    assert status == 200


def test_models_lists_routable(running: tuple[int, Path]) -> None:
    port, _config = running
    status, payload = _client(port, "/v1/models")
    assert status == 200
    assert isinstance(payload, dict)
    ids = {entry["id"] for entry in payload["data"]}
    assert {"or/vendor-model-c", "vendor-model-c", "model-a", "model-g"} <= ids
    assert "model-b" not in ids


@pytest.mark.parametrize(
    "running",
    [
        {
            "/v1/models": [
                {"object": "list", "data": []},
                {"object": "list", "data": [{"id": "model-a", "object": "model"}]},
            ],
        },
    ],
    indirect=True,
)
def test_startup_models_advance_from_health_to_full_list(
    running: tuple[int, Path], fake_gateway: FakeGateway
) -> None:
    port, _config = running
    path = "/v1/models"
    # 夹具的健康检查已经接收首份 HTTP 200，首次读取清单时应得到第二份应答。
    assert _client(port, path) == (
        200,
        {"object": "list", "data": [{"id": "model-a", "object": "model"}]},
    )
    status, payload = _client(port, path)
    assert status == 200
    assert isinstance(payload, dict)
    assert {entry["id"] for entry in payload["data"]} >= {"model-a", "model-g"}
    request = {"method": "GET", "path": path, "auth": "client", "body": None}
    assert fake_gateway.requests()[1:] == [request, request, request]


def test_startup_requests_advance_independently_by_path(
    running: tuple[int, Path], fake_gateway: FakeGateway
) -> None:
    port, _config = running
    models_path = "/v1/models"
    definitions_path = "/v8/management/routing/model-definitions/codex"
    empty_models = {"object": "list", "data": []}
    partial_models = {"object": "list", "data": [{"id": "model-a", "object": "model"}]}
    empty_definitions = {"channel": "codex", "models": []}
    normal_definitions = _management(port, definitions_path)
    fake_gateway.set_data(
        {
            **DATA,
            "startup": {
                models_path: [empty_models, partial_models],
                definitions_path: [empty_definitions],
            },
        }
    )
    assert _client(port, models_path) == (200, empty_models)
    assert _management(port, definitions_path) == (200, empty_definitions)
    assert _client(port, models_path) == (200, partial_models)
    assert _management(port, definitions_path) == normal_definitions


def test_startup_rejects_unauthorized_requests_without_advancing(
    running: tuple[int, Path], fake_gateway: FakeGateway
) -> None:
    port, _config = running
    models_path = "/v1/models"
    definitions_path = "/v8/management/routing/model-definitions/codex"
    empty_models = {"object": "list", "data": []}
    empty_definitions = {"channel": "codex", "models": []}
    fake_gateway.set_data(
        {
            **DATA,
            "startup": {
                models_path: [empty_models],
                definitions_path: [empty_definitions],
            },
        }
    )
    assert _management(port, models_path)[0] == 401
    assert _client(port, models_path) == (200, empty_models)
    assert _client(port, definitions_path)[0] == 401
    assert _management(port, definitions_path) == (200, empty_definitions)


def test_model_definitions_shape(running: tuple[int, Path]) -> None:
    port, _config = running
    path = "/v8/management/routing/model-definitions/codex"
    status, payload = _management(port, path)
    assert status == 200
    assert isinstance(payload, dict)
    assert payload["channel"] == "codex"
    by_id = {entry["id"]: entry for entry in payload["models"]}
    assert by_id["model-a"]["context_length"] == 400000
    assert by_id["model-a"]["display_name"] == "Model A"
    assert by_id["model-a"]["supportedOutputModalities"] == ["text"]
    assert by_id["model-b"]["thinking"] == {"levels": ["low", "medium", "high"]}
    image = by_id["model-image-a"]
    assert image["context_length"] is None
    assert image["supportedInputModalities"] == []
    assert image["supportedOutputModalities"] == []
    assert "thinking" not in image


def test_model_definitions_thinking_variants(running: tuple[int, Path]) -> None:
    port, _config = running
    path = "/v8/management/routing/model-definitions/antigravity"
    _status, payload = _management(port, path)
    assert isinstance(payload, dict)
    by_id = {entry["id"]: entry for entry in payload["models"]}
    assert set(by_id["model-g"]["thinking"]) == {
        "levels",
        "min",
        "max",
        "dynamic_allowed",
        "zero_allowed",
    }
    assert "thinking" not in by_id["model-g-plain"]
    assert by_id["model-g-image"]["supportedOutputModalities"] == ["text", "image"]


def test_management_requires_secret(running: tuple[int, Path]) -> None:
    port, _config = running
    path = "/v8/management/credentials"
    assert _request(port, "GET", path, {"Authorization": f"Bearer {CLIENT}"})[0] == 401
    status, _payload = _request(port, "GET", path, {"X-Management-Key": MANAGEMENT})
    assert status == 200


def test_credentials_shape(running: tuple[int, Path]) -> None:
    port, _config = running
    status, payload = _management(port, "/v8/management/credentials")
    assert status == 200
    assert isinstance(payload, dict)
    assert "observed_at" in payload
    entry = payload["files"][0]
    assert entry["provider"] == "codex"
    assert entry["auth_index"] == "1"
    assert entry["quota"]["signals"] == {"X-Codex-Primary-Used-Percent": "12"}
    assert "model-image-a" in entry["model_quotas"]


def test_api_call(running: tuple[int, Path], fake_gateway: FakeGateway) -> None:
    port, _config = running
    body = {
        "auth_index": "1",
        "method": "GET",
        "url": "https://example.invalid/usage",
        "header": {"Authorization": "Bearer $TOKEN$"},
    }
    status, payload = _management(port, "/v8/management/requests/api-call", body)
    assert status == 200
    assert payload == {
        "status_code": 200,
        "header": {"Content-Type": ["application/json"]},
        "body": '{"ok": true}',
    }
    status, invalid = _management(
        port, "/v8/management/requests/api-call", {"auth_index": "1"}
    )
    assert (status, invalid) == (400, {"error": "invalid body"})
    other = {**body, "url": "https://example.invalid/other"}
    _status, missing = _management(port, "/v8/management/requests/api-call", other)
    assert isinstance(missing, dict)
    assert missing["status_code"] == 404
    logged = [
        e["body"]
        for e in fake_gateway.requests()
        if str(e.get("path", "")).endswith("api-call")
    ]
    assert isinstance(logged[0], dict)
    assert logged[0]["url"] == "https://example.invalid/usage"


def test_messages(running: tuple[int, Path]) -> None:
    port, _config = running
    headers = {"x-api-key": CLIENT}
    status, payload = _request(
        port, "POST", "/v1/messages?beta=true", headers, {"model": "model-a"}
    )
    assert status == 200
    assert isinstance(payload, dict)
    assert payload["type"] == "message"
    assert payload["model"] == "model-a"
    status, payload = _request(
        port, "POST", "/v1/messages", headers, {"model": "or/vendor-model-c"}
    )
    assert (status, payload) == (400, {"error": "bad"})


def test_messages_rejections(
    running: tuple[int, Path], fake_gateway: FakeGateway
) -> None:
    port, _config = running
    fake_gateway.set_data({**DATA, "rejections": {"model-a": ["image", "effort:max"]}})
    headers = {"x-api-key": CLIENT}
    image = {"type": "image", "source": {"type": "base64", "data": "AA=="}}
    plain = {"model": "model-a", "messages": [{"role": "user", "content": "hi"}]}
    assert _request(port, "POST", "/v1/messages", headers, plain)[0] == 200
    with_image = {**plain, "messages": [{"role": "user", "content": [image]}]}
    assert _request(port, "POST", "/v1/messages", headers, with_image)[0] == 400
    high = {**plain, "output_config": {"effort": "high"}}
    assert _request(port, "POST", "/v1/messages", headers, high)[0] == 200
    top = {**plain, "output_config": {"effort": "max"}}
    assert _request(port, "POST", "/v1/messages", headers, top)[0] == 400


def test_request_log_has_no_key_values(
    running: tuple[int, Path], fake_gateway: FakeGateway
) -> None:
    port, _config = running
    _client(port, "/v1/models")
    raw = json.dumps(fake_gateway.requests())
    assert CLIENT not in raw
    assert MANAGEMENT not in raw


def test_hot_reload_after_rename(running: tuple[int, Path], roots: Roots) -> None:
    port, config_file = running
    document = v8_config(
        port,
        CLIENT,
        MANAGEMENT,
        auth_dir=roots.data / "auth",
        generic={"or": ["vendor/model-c", "vendor/model-x"]},
    )
    replacement = config_file.with_name("gateway.yaml.new")
    _write_yaml(replacement, document)
    replacement.replace(config_file)
    deadline = time.monotonic() + _READY_TIMEOUT
    while True:
        _status, payload = _client(port, "/v1/models")
        assert isinstance(payload, dict)
        if "or/vendor-model-x" in {entry["id"] for entry in payload["data"]}:
            break
        assert time.monotonic() < deadline
        time.sleep(0.05)
    while MANAGEMENT in config_file.read_text(encoding="utf-8"):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert _management(port, "/v8/management/credentials")[0] == 200


def test_unhealthy_flag(running: tuple[int, Path], fake_gateway: FakeGateway) -> None:
    port, _config = running
    fake_gateway.set_data({**DATA, "unhealthy": True})
    assert _client(port, "/v1/models")[0] == 503


def test_login_writes_credential(fake_gateway: FakeGateway, roots: Roots) -> None:
    config_file = paths.gateway_config_file()
    auth = roots.data / "auth"
    _write_yaml(config_file, v8_config(free_port(), CLIENT, MANAGEMENT, auth_dir=auth))
    result = subprocess.run(
        [
            str(fake_gateway.binary),
            "-config",
            str(config_file),
            "-antigravity-login",
            "-no-browser",
        ],
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0
    assert (auth / "antigravity-fake.json").is_file()


# --------------------------------------------------------------------------
# 进程内的假服务


def test_fake_services_reply_and_record(fake_services: FakeServices) -> None:
    fake_services.openrouter.reply("GET", "/api/v1/models", {"data": []})
    url = f"{fake_services.openrouter.url}/api/v1/models?x=1"
    with _OPENER.open(url, timeout=5) as response:
        assert json.loads(response.read()) == {"data": []}
    assert fake_services.openrouter.requests[0].path == "/api/v1/models?x=1"


def test_fake_services_raw_bytes(fake_services: FakeServices) -> None:
    fake_services.releases.reply_raw("GET", "/download/a.tar.gz", b"\x00\x01")
    with _OPENER.open(f"{fake_services.releases.url}/download/a.tar.gz") as response:
        assert response.read() == b"\x00\x01"


def test_fake_services_unknown_route(fake_services: FakeServices) -> None:
    with pytest.raises(urllib.error.HTTPError) as caught:
        _OPENER.open(f"{fake_services.releases.url}/nothing", timeout=5)
    with caught.value:
        assert caught.value.code == 404
