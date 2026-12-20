"""假网关：代替 CLIProxyAPI 的可执行程序，供需要真实子进程的测试使用。

安装（`install`，由夹具 `fake_gateway` 调用）：“网关的各个版本”目录下以版本命名的
子目录里放 `cli-proxy-api`，它是指向真实 Python 解释器的链接；“网关的链接”目录里的
`cli-proxy-api` 指向它。链接目录的上一级与版本目录里各放一份 `pyvenv.cfg` 与
`lib/pythonX.Y/site-packages`（`make_env`），使经链接启动或直接运行版本目录里的
文件时，解释器都按一个独立的虚拟环境运行；其中的 `sitecustomize.py` 在解释器
初始化时读到原始的命令行，就运行本模块的 `main` 并直接结束进程。这样
`/proc/<pid>/exe` 与链接解析之后是同一个文件，身份的核对照常生效，仓库里也不
需要编译器。

一条限制：命令行的第一个参数必须以 `-c` 起头（例如 `-config <文件>` 写在最前），
因为解释器先按自己的选项解析命令行，`-a` 一类的开头会被解释器拒绝。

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
  `credentials`（凭据清单的 `files`；省略时根据非空的通道定义构造占位凭据），
  `registrations`（可选，凭据名称到已注册模型 ID 列表），`api_calls`（代发请求的应答，按
  `auth_index` 与 `url` 匹配，`header` 可以写成字符串或字符串列表），`messages`
  （按模型 id 指定 `/v1/messages` 的状态码与应答 `status`、`body`，以及应答之前
  等待的秒数 `delay`；只写 `delay` 时等待之后给出缺省的应答；`truncate` 为真时
  应答体写到一半就关闭连接，状态码取 `status`），`rejections`（按
  模型 id 列出以 400 拒绝的特性：`tools`、`image`、`effort:<档位>`），`unhealthy`
  （为真时 `/v1/models` 一律 503），`start_delay`（开始监听之前等待的秒数），
  `startup`（请求路径到 JSON 对象列表；鉴权通过且未被 `unhealthy` 拒绝时按路径
  依次返回 HTTP 200 和一个对象，耗尽后走常规应答；进度保存在子进程内）。
- 配置文件旁边的 `fake-gateway-requests.jsonl` 每行记一个事件：启动时记 `event`、
  `pid`、`start_ticks`、`argv`、`cwd`、`writable_path`、`umask`；每个请求记
  `method`、`path`、
  `auth`（`client`、`management` 或 `none`）与 JSON 请求体，不记请求头的值；
  `/v1/messages` 另记 `anthropic-version` 请求头的取值（协议版本，不是凭据）。

接口与应答的形状：

- `GET /v1/models`（客户端 key，`Authorization: Bearer` 或 `x-api-key`）：
  `{"object": "list", "data": [{"id": …, "object": "model"}]}`，其中是通用来源的
  `<prefix>/<alias>` 和各通道定义里的 id，去掉 `hidden`。强制前缀未开启时，另有
  带前缀来源的裸 `<alias>`；没有配置前缀的来源始终保留裸 ID。
- `GET /v8/management/routing/model-definitions/<通道>`（管理密钥，
  `Authorization: Bearer` 或 `X-Management-Key`）：`{"channel": …, "models": […]}`。
- `GET /v8/management/credentials`：`{"files": […], "observed_at": …}`。
- `GET /v8/management/credentials/models?name=…`：`{"models": [{"id": …}, …]}`；
  查不到名称时返回空列表；日志只记录路径，不记录查询串。
- `POST /v8/management/requests/api-call`：请求体有 `auth_index`、`method`、`url`、
  `header` 与可选的 `data`，缺 `method` 或 `url` 时 400 `{"error": "invalid body"}`；
  应答 `{"status_code": …, "header": {<名字>: [<取值>, …]}, "body": "…"}`，没有对应
  的条目时 `status_code` 是 404。
- `POST /v1/messages`（客户端 key）：缺省应答一条最小的 Anthropic 消息；请求用到
  `rejections` 里列出的特性时 400。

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
from urllib.parse import parse_qs, urlsplit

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
    context_length: int | None = 1000000,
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
    status_message: str = "",
    disabled: bool = False,
    unavailable: bool = False,
    requires_sign_in: bool = False,
    quota_blocked: bool = False,
    cooldowns: list[dict[str, object]] | None = None,
    tos_appeal_url: str | None = None,
) -> dict[str, object]:
    """凭据清单里的一项，形状照网关 v8 的 `buildAuthFileEntryLocked`。

    `signals` 的键是上游的响应头名。与状态有关的键：`status` 取 unknown、active、
    pending、refreshing、error、disabled 之一；`disabled`、`unavailable`、
    `requires_sign_in`、`quota_blocked` 是布尔；`cooldowns` 是冷却视图的列表（网关
    以 home 模式运行时为 null，这里不模拟）；`tos_appeal_url` 只在上游以违反服务
    条款为由停用凭据之后出现。读数见项目档案“CLIProxyAPI v8：claudex 用到的配置与
    接口”。
    """
    entry: dict[str, object] = {
        "provider": provider,
        "type": provider,
        "auth_index": auth_index,
        "name": f"{provider}-{auth_index}.json",
        "account": account,
        "status": status,
        "status_message": status_message,
        "disabled": disabled,
        "unavailable": unavailable,
        "requires_sign_in": requires_sign_in,
        "quota_blocked": quota_blocked,
        "cooldowns": cooldowns if cooldowns is not None else [],
        "quota": {"observed_at": OBSERVED_AT, "signals": signals or {}},
    }
    if model_quotas is not None:
        entry["model_quotas"] = model_quotas
    if tos_appeal_url is not None:
        entry["tos_appeal_url"] = tos_appeal_url
    return entry


def cooldown(
    model_key: str = "model-a", *, reason: str = "quota", remaining: int = 60
) -> dict[str, object]:
    """冷却视图的一项，形状照网关 v8 的 `CooldownView`：`scope` 是 credential 或
    model，模型一级带 `model_key`。"""
    return {
        "scope": "model",
        "model_key": model_key,
        "reason": reason,
        "retry_at": OBSERVED_AT,
        "remaining_seconds": remaining,
    }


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

    `generic` 与 `anthropic` 是来源名到上游 id 的映射，分别写入
    `api-keys.openai-compatibility` 与 `api-keys.claude`。
    """

    def sources(mapping: dict[str, list[str]]) -> list[dict[str, object]]:
        return [
            {
                "name": name,
                "prefix": name,
                "base-url": "https://example.invalid/v1",
                "keys": [{"api-key": f"fake-{name}-key"}],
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
    make_env(executable.parent)
    bin_dir.mkdir(parents=True, exist_ok=True)
    link = bin_dir / BINARY_NAME
    link.symlink_to(executable)
    make_env(bin_dir.parent)
    return link


def make_env(prefix: Path) -> None:
    """在 `prefix` 放 `pyvenv.cfg` 与 site-packages，使 `prefix` 或它下一级目录里的
    解释器入口按假网关的虚拟环境运行。"""
    interpreter = Path(sys.executable).resolve()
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
        self._startup_positions: dict[str, int] = {}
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

    def startup_response(
        self, path: str, data: dict[str, object]
    ) -> dict[str, object] | None:
        """领取本路径的下一份应答；没有应答可领取时返回 None。"""
        sequence = _list(_mapping(data.get("startup")).get(path))
        with self.lock:
            position = self._startup_positions.get(path, 0)
            if position >= len(sequence):
                return None
            response = sequence[position]
            if not isinstance(response, dict):
                raise ValueError(f"startup[{path!r}][{position}] 必须是 JSON 对象")
            self._startup_positions[path] = position + 1
        return cast("dict[str, object]", response)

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

    def credentials(self, data: dict[str, object]) -> list[object]:
        """显式提供的列表优先，否则为有定义的通道各生成一份虚构凭据。"""
        if "credentials" in data:
            return _list(data["credentials"])
        return [
            credential(channel, f"fake-{channel}", "fake@example.invalid")
            for channel, models in _mapping(data.get("definitions")).items()
            if models
        ]

    def registered_ids(self, name: str, data: dict[str, object]) -> list[object]:
        """读取按凭据名称给出的注册 ID，缺省取对应通道的定义。"""
        overrides = _mapping(data.get("registrations"))
        if name in overrides:
            return _list(overrides[name])
        for raw in self.credentials(data):
            item = _mapping(raw)
            provider = item.get("provider")
            if isinstance(provider, str) and name in (item.get("name"), item.get("id")):
                entries = _list(_mapping(data.get("definitions")).get(provider))
                return [
                    _mapping(entry)["id"]
                    for entry in entries
                    if "id" in _mapping(entry)
                ]
        return []

    def model_ids(self) -> list[str]:
        ids: list[str] = []
        groups = _mapping(self.content.get("api-keys"))
        force_prefix = (
            _mapping(self.content.get("routing")).get("force-model-prefix") is True
        )
        for group in groups.values():
            for source in _list(group):
                source_map = _mapping(source)
                prefix = source_map.get("prefix")
                for model in _list(source_map.get("models")):
                    entry = _mapping(model)
                    alias = entry.get("alias") or entry.get("name")
                    if isinstance(alias, str):
                        if isinstance(prefix, str) and prefix:
                            ids.append(f"{prefix}/{alias}")
                        if not prefix or not force_prefix:
                            ids.append(alias)
        data = self.data()
        for entries in _mapping(data.get("definitions")).values():
            for entry in _list(entries):
                model_id = _mapping(entry).get("id")
                if isinstance(model_id, str):
                    ids.append(model_id)
        hidden = set(cast("list[str]", _list(data.get("hidden"))))
        return [model_id for model_id in dict.fromkeys(ids) if model_id not in hidden]


def _header_lists(value: object) -> dict[str, list[str]]:
    """api-call 应答的 header：取值是字符串列表，照真实网关；缺省带一个内容类型。"""
    if not isinstance(value, dict):
        return {"Content-Type": ["application/json"]}
    result: dict[str, list[str]] = {}
    for name, raw in cast("dict[str, object]", value).items():
        items = cast("list[object]", raw) if isinstance(raw, list) else [raw]
        result[name] = [str(item) for item in items]
    return result


def _features(body: dict[str, object]) -> list[str]:
    """一条 /v1/messages 请求用到的特性：tools、image、effort:<档位>。"""
    features: list[str] = []
    if body.get("tools"):
        features.append("tools")
    for message in _list(body.get("messages")):
        content = _mapping(message).get("content")
        if any(_mapping(block).get("type") == "image" for block in _list(content)):
            features.append("image")
    level = _mapping(body.get("output_config")).get("effort")
    if isinstance(level, str):
        features.append(f"effort:{level}")
    return features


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
            entry: dict[str, object] = {
                "method": method,
                "path": path,
                "auth": auth,
                "body": body,
            }
            if path == "/v1/messages":
                # 协议版本不是凭据，记下取值供用例核对
                entry["anthropic_version"] = self.headers.get("anthropic-version")
            gateway.log(entry)
            required_auth = (
                "management" if path.startswith("/v8/management/") else "client"
            )
            if auth != required_auth:
                self._reply(401, {"error": "unauthorized"})
                return
            data = gateway.data()
            if (method, path) == ("GET", "/v1/models") and data.get("unhealthy"):
                self._reply(503, {"error": "unhealthy"})
                return
            startup = gateway.startup_response(path, data)
            if startup is not None:
                self._reply(200, startup)
            elif required_auth == "management":
                self._management(method, path, _mapping(body), data)
            elif (method, path) == ("GET", "/v1/models"):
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
                files = gateway.credentials(data)
                self._reply(200, {"files": files, "observed_at": OBSERVED_AT})
            elif (method, path) == ("GET", "/v8/management/credentials/models"):
                name = parse_qs(urlsplit(self.path).query).get("name", [""])[0]
                ids = gateway.registered_ids(name, data)
                self._reply(200, {"models": [{"id": model_id} for model_id in ids]})
            elif (method, path) == ("POST", "/v8/management/requests/api-call"):
                if not body.get("method") or not body.get("url"):
                    self._reply(400, {"error": "invalid body"})
                    return
                for call in _list(data.get("api_calls")):
                    entry = _mapping(call)
                    if entry.get("auth_index") == body.get("auth_index") and entry.get(
                        "url"
                    ) == body.get("url"):
                        self._reply(
                            200,
                            {
                                "status_code": entry.get("status_code", 200),
                                "header": _header_lists(entry.get("header")),
                                "body": entry.get("body", ""),
                            },
                        )
                        return
                self._reply(
                    200,
                    {"status_code": 404, "header": _header_lists(None), "body": ""},
                )
            else:
                self._reply(404, {"error": "not found"})

        def _message(self, body: dict[str, object], data: dict[str, object]) -> None:
            model = body.get("model")
            override = _mapping(_mapping(data.get("messages")).get(str(model)))
            rejected = _list(_mapping(data.get("rejections")).get(str(model)))
            feature = next((f for f in _features(body) if f in rejected), None)
            if feature is not None:
                self._reply(
                    400,
                    {
                        "type": "error",
                        "error": {
                            "type": "invalid_request_error",
                            "message": f"rejected {feature}",
                        },
                    },
                )
                return
            delay = override.get("delay")
            if isinstance(delay, int | float):
                time.sleep(delay)
            if override.get("truncate") is True:
                # 声明的长度大于实际写出的字节，随后关闭连接：读应答体读到一半中断；
                # 状态码取 `status`（缺省 200），可以模拟报错的应答体被截断
                status = override.get("status", 200)
                self.send_response(status if isinstance(status, int) else 500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "1000")
                self.end_headers()
                self.wfile.write(b'{"id": "msg_')
                self.wfile.flush()
                self.close_connection = True
                return
            if "body" in override:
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
            "start_ticks": int(
                Path("/proc/self/stat").read_bytes().rsplit(b")", 1)[1].split()[19]
            ),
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
    if port == 0:
        sys.stdout.write(f"{server.server_port}\n")
        sys.stdout.flush()
    threading.Thread(target=gateway.watch, daemon=True).start()
    try:
        server.serve_forever()
    finally:
        os._exit(0)
