"""假网关：代替 CLIProxyAPI 的可执行程序，供需要真实子进程的测试使用。

安装（`install`，由夹具 `fake_gateway` 调用）：“网关的各个版本”目录下以版本命名的
子目录里放 `cli-proxy-api`，它是指向真实 Python 解释器的链接；“网关的链接”目录里的
`cli-proxy-api` 指向它。链接目录的上一级放 `pyvenv.cfg` 与 `lib/pythonX.Y/
site-packages`，使经链接启动的解释器按一个独立的虚拟环境运行；其中的
`sitecustomize.py` 在解释器初始化时读到原始的命令行，就运行本模块的 `main`
并直接结束进程。这样 `/proc/<pid>/exe` 与链接解析之后是同一个文件，身份的核对
照常生效，仓库里也不需要编译器。

两条限制：只能经“网关的链接”启动，直接运行版本目录里的文件不会进入虚拟环境；
命令行的第一个参数必须以 `-c` 起头（例如 `-config <文件>` 写在最前），因为解释器
先按自己的选项解析命令行，`-a` 一类的开头会被解释器拒绝。

运行时的行为：

- 接受 `-config <文件>`，读取其中 v8 布局的 `server.host`、`server.port`、
  `access.api-keys`、`management.secret-key`、`oauth.auth-dir` 与
  `api-keys.openai-compatibility`、`api-keys.claude` 两个列表。
- 启动时与配置文件每次变化之后（就地覆写或者改名替换，0.05 秒轮询一次），像真实
  网关一样就地写回：明文的管理密钥换成以 `$2a$` 开头的 60 个字符，缺少
  `server.server-id` 时追加一个；写回不改变文件的 inode。
- 带 `-codex-device-login` 或 `-antigravity-login` 时，在 `oauth.auth-dir` 里写一份
  占位的凭据 `<类型>-fake.json` 之后以 0 退出。
- 配置文件旁边的 `fake-gateway.json` 是夹具数据，每个请求都重新读取，格式是：
  `definitions`（通道名到模型定义列表），`hidden`（不出现在 `/v1/models` 里的 id），
  `credentials`（凭据清单的 `files`），`api_calls`（代发请求的应答，按
  `auth_index` 与 `url` 匹配），`messages`（按模型 id 指定 `/v1/messages` 的状态码
  与应答），`unhealthy`（为真时 `/v1/models` 一律 503），`start_delay`（开始监听
  之前等待的秒数）。
- 配置文件旁边的 `fake-gateway-requests.jsonl` 每行记一个事件：启动时记 `event`、
  `pid`、`argv`、`cwd`、`writable_path`、`umask`；每个请求记 `method`、`path`、
  `auth`（`client`、`management` 或 `none`）与 JSON 请求体，不记请求头的值。

接口与应答的形状：

- `GET /v1/models`（客户端 key，`Authorization: Bearer` 或 `x-api-key`）：
  `{"object": "list", "data": [{"id": …, "object": "model"}]}`，其中是通用来源的
  `<prefix>/<alias>` 与不带前缀的 `<alias>`，以及各通道定义里的 id，去掉 `hidden`。
- `GET /v8/management/routing/model-definitions/<通道>`（管理密钥，
  `Authorization: Bearer` 或 `X-Management-Key`）：`{"channel": …, "models": […]}`。
- `GET /v8/management/credentials`：`{"files": […], "observed_at": …}`。
- `POST /v8/management/requests/api-call`：请求体有 `auth_index`、`method`、`url`、
  `header` 与可选的 `data`；应答 `{"status_code": …, "header": {…}, "body": "…"}`，
  没有对应的条目时 `status_code` 是 404。这个形状没有对照真实网关核实。
- `POST /v1/messages`（客户端 key）：缺省应答一条最小的 Anthropic 消息。

不实现档位的夹紧与 `requests.payload` 的规则。
"""

import hashlib
import json
import os
import secrets
import sys
import sysconfig
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

import yaml

DATA_NAME = "fake-gateway.json"
LOG_NAME = "fake-gateway-requests.jsonl"
BINARY_NAME = "cli-proxy-api"
HASH_PREFIX = "$2a$10$"
HASH_LENGTH = 60
POLL_SECONDS = 0.05
LOGIN_FLAGS = {"-codex-device-login": "codex", "-antigravity-login": "antigravity"}
OBSERVED_AT = "2026-01-01T00:00:00Z"
_SITECUSTOMIZE = """\
import sys

if sys.orig_argv[1:2] and sys.orig_argv[1].startswith("-c") and len(sys.orig_argv) > 2:
    import fake_gateway

    fake_gateway.main(sys.orig_argv[1:])
"""


# -----------------------------------------------------------------------------
# 供测试构造夹具数据与配置的函数


def definition(
    model_id: str,
    *,
    display_name: str | None = None,
    context_length: int | None = 200000,
    levels: list[str] | None = None,
    thinking: dict[str, object] | bool | None = True,
    inputs: list[str] | None = None,
    outputs: list[str] | None = None,
) -> dict[str, object]:
    """一条模型定义，形状照真实网关的管理接口。

    `thinking` 取 True 时写 `{"levels": levels}`（`levels` 缺省为 low、medium、
    high），取一个字典时原样写入，取 None 时没有这个键。
    """
    entry: dict[str, object] = {
        "id": model_id,
        "display_name": display_name or model_id,
        "context_length": context_length,
        "supportedInputModalities": inputs if inputs is not None else ["text"],
        "supportedOutputModalities": outputs if outputs is not None else ["text"],
        "type": "model",
    }
    if thinking is True:
        entry["thinking"] = {"levels": levels or ["low", "medium", "high"]}
    elif isinstance(thinking, dict):
        entry["thinking"] = thinking
    return entry


def image_definition(model_id: str) -> dict[str, object]:
    """一条图像一类的定义：上下文长度为空，输入输出模态是空列表，没有 `thinking`。"""
    return definition(
        model_id, context_length=None, thinking=None, inputs=[], outputs=[]
    )


def credential(
    provider: str,
    auth_index: str,
    account: str,
    *,
    signals: dict[str, str] | None = None,
    model_quotas: dict[str, object] | None = None,
    status: str = "active",
) -> dict[str, object]:
    """凭据清单里的一项；`signals` 的键是上游的响应头名。"""
    entry: dict[str, object] = {
        "provider": provider,
        "auth_index": auth_index,
        "account": account,
        "status": status,
        "quota": {"observed_at": OBSERVED_AT, "signals": signals or {}},
    }
    if model_quotas is not None:
        entry["model_quotas"] = model_quotas
    return entry


def v8_config(
    port: int,
    client_key: str,
    management_key: str,
    *,
    auth_dir: Path,
    generic: dict[str, list[str]] | None = None,
    anthropic: dict[str, list[str]] | None = None,
) -> dict[str, object]:
    """一份最小的 v8 布局的网关配置，供不经 claudex 生成配置的测试使用。

    `generic` 与 `anthropic` 是来源名到上游 id 的映射，分别写进
    `api-keys.openai-compatibility` 与 `api-keys.claude`。
    """

    def sources(mapping: dict[str, list[str]]) -> list[dict[str, object]]:
        return [
            {
                "name": name,
                "prefix": name,
                "base-url": "https://example.invalid/v1",
                "keys": [{"api-key": f"sk-test-{name}-placeholder"}],
                "models": [
                    {"name": model, "alias": model.replace("/", "-")}
                    for model in models
                ],
            }
            for name, models in mapping.items()
        ]

    return {
        "config-version": 8,
        "server": {"host": "127.0.0.1", "port": port},
        "access": {"api-keys": [client_key]},
        "management": {"secret-key": management_key},
        "oauth": {"auth-dir": str(auth_dir)},
        "api-keys": {
            "openai-compatibility": sources(generic or {}),
            "claude": sources(anthropic or {}),
        },
    }


def install(versions_dir: Path, bin_dir: Path, version: str) -> Path:
    """装好假网关，返回“网关的链接”的路径。"""
    interpreter = Path(sys.executable).resolve()
    executable = versions_dir / version / BINARY_NAME
    executable.parent.mkdir(parents=True, exist_ok=True)
    executable.symlink_to(interpreter)
    bin_dir.mkdir(parents=True, exist_ok=True)
    link = bin_dir / BINARY_NAME
    link.symlink_to(executable)
    prefix = bin_dir.parent
    python = f"python{sys.version_info.major}.{sys.version_info.minor}"
    (prefix / "pyvenv.cfg").write_text(
        f"home = {interpreter.parent}\ninclude-system-site-packages = false\n",
        encoding="utf-8",
    )
    site_packages = prefix / "lib" / python / "site-packages"
    site_packages.mkdir(parents=True, exist_ok=True)
    # 本模块所在的目录，以及项目环境的 site-packages（取 PyYAML）
    (site_packages / "fake_gateway.pth").write_text(
        f"{Path(__file__).resolve().parent}\n{sysconfig.get_path('purelib')}\n",
        encoding="utf-8",
    )
    (site_packages / "sitecustomize.py").write_text(_SITECUSTOMIZE, encoding="utf-8")
    return link


def fake_hash(secret: str) -> str:
    """把明文的管理密钥换成 60 个字符的占位哈希，以 `$2a$` 起头。"""
    digest = hashlib.sha256(secret.encode("utf-8")).hexdigest()
    return (HASH_PREFIX + digest)[:HASH_LENGTH]


# -----------------------------------------------------------------------------
# 运行时


def _mapping(value: object) -> dict[str, object]:
    return cast("dict[str, object]", value) if isinstance(value, dict) else {}


def _list(value: object) -> list[object]:
    return cast("list[object]", value) if isinstance(value, list) else []


class _Gateway:
    """当前生效的配置、夹具数据与请求记录。"""

    def __init__(self, config_path: Path) -> None:
        self.path = config_path
        self.data_path = config_path.parent / DATA_NAME
        self.log_path = config_path.parent / LOG_NAME
        self.lock = threading.Lock()
        self.content: dict[str, object] = {}
        self.signature: tuple[int, int, int] | None = None
        self.reload()

    def log(self, entry: dict[str, object]) -> None:
        with self.lock, self.log_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def data(self) -> dict[str, object]:
        if not self.data_path.exists():
            return {}
        return _mapping(json.loads(self.data_path.read_text(encoding="utf-8")))

    def reload(self) -> None:
        """读入配置，需要时就地写回哈希与 `server-id`。"""
        loaded = _mapping(yaml.safe_load(self.path.read_text(encoding="utf-8")))
        changed = False
        management = _mapping(loaded.get("management"))
        secret = management.get("secret-key")
        if isinstance(secret, str) and secret and not secret.startswith("$2a$"):
            management["secret-key"] = fake_hash(secret)
            loaded["management"] = management
            changed = True
        server = _mapping(loaded.get("server"))
        if "server-id" not in server:
            server["server-id"] = f"fake-{secrets.token_hex(8)}"
            loaded["server"] = server
            changed = True
        if changed:
            text = yaml.safe_dump(loaded, sort_keys=False)
            with self.path.open("r+", encoding="utf-8") as stream:
                stream.write(text)
                stream.truncate()
        self.content = loaded
        info = self.path.stat()
        self.signature = (info.st_ino, info.st_mtime_ns, info.st_size)

    def watch(self) -> None:
        """轮询配置文件，变化时重新读入。"""
        while True:
            time.sleep(POLL_SECONDS)
            try:
                info = self.path.stat()
                signature = (info.st_ino, info.st_mtime_ns, info.st_size)
                if signature != self.signature:
                    self.reload()
            except (OSError, yaml.YAMLError):
                continue

    def client_keys(self) -> list[object]:
        return _list(_mapping(self.content.get("access")).get("api-keys"))

    def management_ok(self, presented: str) -> bool:
        stored = _mapping(self.content.get("management")).get("secret-key")
        if not isinstance(stored, str) or not presented:
            return False
        if stored.startswith("$2a$"):
            return fake_hash(presented) == stored
        return presented == stored

    def model_ids(self) -> list[str]:
        ids: list[str] = []
        groups = _mapping(self.content.get("api-keys"))
        for section in ("openai-compatibility", "claude"):
            for source in _list(groups.get(section)):
                source_map = _mapping(source)
                prefix = source_map.get("prefix")
                for model in _list(source_map.get("models")):
                    alias = _mapping(model).get("alias")
                    if isinstance(alias, str):
                        ids.extend([f"{prefix}/{alias}", alias])
        data = self.data()
        for entries in _mapping(data.get("definitions")).values():
            for entry in _list(entries):
                model_id = _mapping(entry).get("id")
                if isinstance(model_id, str):
                    ids.append(model_id)
        hidden = set(cast("list[str]", _list(data.get("hidden"))))
        return [model_id for model_id in ids if model_id not in hidden]


def _handler(gateway: _Gateway) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(
            self,
            format: str,  # noqa: A002  覆写基类方法，参数名随基类签名
            *args: object,
        ) -> None:
            del format, args

        def _reply(self, status: int, payload: object) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _auth(self) -> str:
            bearer = self.headers.get("Authorization", "").removeprefix("Bearer ")
            api_key = self.headers.get("x-api-key", "")
            management = self.headers.get("X-Management-Key", "")
            if bearer in gateway.client_keys() or api_key in gateway.client_keys():
                return "client"
            if gateway.management_ok(bearer) or gateway.management_ok(management):
                return "management"
            return "none"

        def _handle(self, method: str) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            body: object = json.loads(raw) if raw else None
            path = urlsplit(self.path).path
            auth = self._auth()
            gateway.log({"method": method, "path": path, "auth": auth, "body": body})
            data = gateway.data()
            if path.startswith("/v8/management/"):
                if auth != "management":
                    self._reply(401, {"error": "unauthorized"})
                    return
                self._management(method, path, _mapping(body), data)
                return
            if auth != "client":
                self._reply(401, {"error": "unauthorized"})
            elif (method, path) == ("GET", "/v1/models"):
                if data.get("unhealthy"):
                    self._reply(503, {"error": "unhealthy"})
                    return
                models = [{"id": i, "object": "model"} for i in gateway.model_ids()]
                self._reply(200, {"object": "list", "data": models})
            elif (method, path) == ("POST", "/v1/messages"):
                self._message(_mapping(body), data)
            else:
                self._reply(404, {"error": "not found"})

        def _management(
            self,
            method: str,
            path: str,
            body: dict[str, object],
            data: dict[str, object],
        ) -> None:
            channel_prefix = "/v8/management/routing/model-definitions/"
            if method == "GET" and path.startswith(channel_prefix):
                channel = path.removeprefix(channel_prefix)
                models = _list(_mapping(data.get("definitions")).get(channel))
                self._reply(200, {"channel": channel, "models": models})
            elif (method, path) == ("GET", "/v8/management/credentials"):
                files = _list(data.get("credentials"))
                self._reply(200, {"files": files, "observed_at": OBSERVED_AT})
            elif (method, path) == ("POST", "/v8/management/requests/api-call"):
                for call in _list(data.get("api_calls")):
                    entry = _mapping(call)
                    if entry.get("auth_index") == body.get("auth_index") and entry.get(
                        "url"
                    ) == body.get("url"):
                        self._reply(
                            200,
                            {
                                "status_code": entry.get("status_code", 200),
                                "header": entry.get("header", {}),
                                "body": entry.get("body", ""),
                            },
                        )
                        return
                self._reply(200, {"status_code": 404, "header": {}, "body": ""})
            else:
                self._reply(404, {"error": "not found"})

        def _message(self, body: dict[str, object], data: dict[str, object]) -> None:
            model = body.get("model")
            override = _mapping(_mapping(data.get("messages")).get(str(model)))
            if override:
                status = override.get("status", 200)
                self._reply(
                    status if isinstance(status, int) else 500, override["body"]
                )
                return
            self._reply(
                200,
                {
                    "id": "msg_fake",
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [{"type": "text", "text": "ok"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                },
            )

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

    return Handler


def _login(gateway: _Gateway, provider: str) -> None:
    auth_dir = Path(str(_mapping(gateway.content.get("oauth")).get("auth-dir")))
    auth_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = auth_dir / f"{provider}-fake.json"
    target.write_text(json.dumps({"type": provider, "placeholder": True}), "utf-8")
    sys.stdout.write(f"fake gateway: {provider} login ok\n")


def main(argv: list[str]) -> None:
    """按命令行运行假网关；不返回，直接结束进程。"""
    if "-config" not in argv:
        sys.stderr.write("fake gateway: missing -config\n")
        os._exit(2)
    gateway = _Gateway(Path(argv[argv.index("-config") + 1]))
    mask = os.umask(0)
    os.umask(mask)
    writable = os.environ.get("WRITABLE_PATH", "")
    gateway.log(
        {
            "event": "start",
            "pid": os.getpid(),
            "argv": argv,
            "cwd": str(Path.cwd()),
            "writable_path": writable,
            "umask": f"{mask:03o}",
        }
    )
    for flag, provider in LOGIN_FLAGS.items():
        if flag in argv:
            _login(gateway, provider)
            sys.stdout.flush()
            os._exit(0)
    if writable:
        (Path(writable) / "logs").mkdir(exist_ok=True)
    delay = gateway.data().get("start_delay", 0)
    if isinstance(delay, int | float) and delay > 0:
        time.sleep(delay)
    server_map = _mapping(gateway.content.get("server"))
    host = str(server_map.get("host", "127.0.0.1"))
    port = int(str(server_map.get("port")))
    try:
        server = ThreadingHTTPServer((host, port), _handler(gateway))
    except OSError as error:
        sys.stderr.write(f"fake gateway: listen on {host}:{port} failed: {error}\n")
        os._exit(1)
    threading.Thread(target=gateway.watch, daemon=True).start()
    try:
        server.serve_forever()
    finally:
        os._exit(0)
