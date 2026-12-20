"""进程内的假 HTTP 服务：在 127.0.0.1 的随机端口上按路由表应答，并记下每个请求。

扮演 OpenRouter 的目录与余额接口、网关的发布页；夹具 `fake_services` 见
`conftest.py`。路由按“方法加路径”匹配，不看查询串；没有登记的路由一律 404。
"""

import json
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

type Handler = Callable[["Request"], "Reply"]


@dataclass(frozen=True)
class Request:
    """假服务收到的一个请求；请求头名一律小写，`body` 是原始的请求体。"""

    method: str
    path: str
    headers: dict[str, str]
    body: bytes

    def json(self) -> object:
        """把请求体按 JSON 解析；没有请求体时为 None。"""
        return json.loads(self.body) if self.body else None


@dataclass(frozen=True)
class Reply:
    """一条应答：状态码、应答体、内容类型和是否提前断开。"""

    status: int
    body: bytes
    content_type: str = "application/json"
    truncated: bool = False
    location: str | None = None


@dataclass
class FakeService:
    """按“方法加路径”应答的本地 HTTP 服务。"""

    url: str
    routes: dict[tuple[str, str], Handler] = field(default_factory=dict)
    requests: list[Request] = field(default_factory=list)

    def reply(self, method: str, path: str, payload: object, status: int = 200) -> None:
        """登记一条固定的 JSON 应答。"""
        body = json.dumps(payload).encode("utf-8")
        self.routes[(method, path)] = lambda _request: Reply(status, body)

    def reply_raw(
        self,
        method: str,
        path: str,
        body: bytes,
        status: int = 200,
        content_type: str = "application/octet-stream",
    ) -> None:
        """登记一条固定的原始字节应答，例如下载的归档。"""
        self.routes[(method, path)] = lambda _request: Reply(status, body, content_type)

    def redirect(self, path: str, location: str) -> None:
        """将读请求指到另一个临时回环服务。"""
        self.routes[("GET", path)] = lambda _request: Reply(302, b"", location=location)

    def reply_truncated(self, method: str, path: str, body: bytes) -> None:
        """声明应答比实发内容多一个字节，然后关闭连接。"""
        self.routes[(method, path)] = lambda _request: Reply(200, body, truncated=True)

    def route(self, method: str, path: str, handler: Handler) -> None:
        """登记一个按请求现算应答的处理函数。"""
        self.routes[(method, path)] = handler


def openrouter_entry(
    model_id: str,
    *,
    name: str | None = None,
    context_length: int | None = 1000000,
    reasoning: dict[str, object] | None = None,
    pricing: dict[str, str] | None = None,
    benchmarks: bool = False,
    intelligence: int | None = None,
) -> dict[str, object]:
    """OpenRouter 公开目录 `GET /api/v1/models` 里的一个条目，形状照真实的应答。

    `reasoning` 原样写入（可以是 None）；`pricing` 缺省给出四项单价，取值是每个
    token 的美元数的字符串。`benchmarks` 为假时条目不带 `benchmarks`（真实的目录里
    只有部分条目带它）；为真时带上，其中 `artificial_analysis` 一组的
    `intelligence_index` 取 `intelligence`（整数或 None），`coding_index` 与
    `agentic_index` 是 null，另有一组 `design_arena` 列表（形状见项目档案
    “CLIProxyAPI v8：claudex 用到的配置与接口”§9“OpenRouter 的公开模型目录”）。
    其余用不到的键只放几样占位，表明条目里还有别的键。
    """
    entry = _base_entry(model_id, name, context_length, reasoning, pricing)
    if benchmarks:
        entry["benchmarks"] = {
            "artificial_analysis": {
                "intelligence_index": intelligence,
                "coding_index": None,
                "agentic_index": None,
            },
            "design_arena": [],
        }
    return entry


def _base_entry(
    model_id: str,
    name: str | None,
    context_length: int | None,
    reasoning: dict[str, object] | None,
    pricing: dict[str, str] | None,
) -> dict[str, object]:
    return {
        "id": model_id,
        "canonical_slug": model_id,
        "name": name or model_id,
        "created": 1700000000,
        "description": "fake entry",
        "context_length": context_length,
        "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
        "pricing": pricing
        if pricing is not None
        else {
            "prompt": "0.000001",
            "completion": "0.000004",
            "input_cache_read": "0.0000001",
            "input_cache_write": "0.00000125",
            "web_search": "0",
        },
        "top_provider": {
            "context_length": context_length,
            "max_completion_tokens": 8192,
        },
        "reasoning": reasoning,
        "supported_parameters": ["reasoning", "include_reasoning", "tools"],
    }


# 一份 OpenRouter 目录：覆盖 `reasoning` 的几种真实形状
OPENROUTER_CATALOG: dict[str, object] = {
    "data": [
        openrouter_entry(
            "vendor/model-c",
            name="Vendor: Model C",
            context_length=1050000,
            reasoning={
                "mandatory": False,
                "default_enabled": False,
                "supported_efforts": ["high", "medium", "low", "none"],
                "default_effort": "medium",
            },
            benchmarks=True,
            intelligence=61,
        ),
        openrouter_entry(
            "vendor/model-d",
            name="Vendor: Model D",
            context_length=1000000,
            reasoning={
                "mandatory": False,
                "default_enabled": True,
                "supported_efforts": ["max", "xhigh", "high", "medium", "low"],
                "default_effort": "high",
                "supports_max_tokens": True,
            },
            pricing={"prompt": "0.000002", "completion": "0.00001"},
            benchmarks=True,
            intelligence=None,
        ),
        openrouter_entry("vendor/model-n", name="Vendor: Model N", reasoning=None),
        openrouter_entry(
            "vendor/model-m",
            name="Vendor: Model M",
            reasoning={"mandatory": False, "default_enabled": False},
        ),
        openrouter_entry(
            "vendor/model-z",
            name="Vendor: Model Z",
            reasoning={
                "mandatory": False,
                "supported_efforts": ["none", "minimal"],
                "default_effort": "minimal",
            },
        ),
        openrouter_entry(
            "vendor/model-f",
            name="Vendor: Model F",
            context_length=960000,
            benchmarks=True,
            intelligence=55,
        ),
    ]
}


@dataclass(frozen=True)
class FakeServices:
    """一次用例里的各个假服务。"""

    openrouter: FakeService
    releases: FakeService


def _handler_class(service: FakeService) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(
            self,
            format: str,  # noqa: A002  覆写基类方法，参数名随基类签名
            *args: object,
        ) -> None:
            del format, args

        def _handle(self, method: str) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            request = Request(
                method=method,
                path=self.path,
                headers={key.lower(): value for key, value in self.headers.items()},
                body=self.rfile.read(length) if length else b"",
            )
            service.requests.append(request)
            handler = service.routes.get((method, urlsplit(self.path).path))
            if handler is None:
                reply = Reply(404, b'{"error": "no route"}')
            else:
                reply = handler(request)
            self.send_response(reply.status)
            if reply.location is not None:
                self.send_header("Location", reply.location)
            self.send_header("Content-Type", reply.content_type)
            self.send_header("Content-Length", str(len(reply.body) + reply.truncated))
            if reply.truncated:
                self.close_connection = True
            self.end_headers()
            self.wfile.write(reply.body)

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

    return Handler


@contextmanager
def running_service() -> Generator[FakeService]:
    """运行一个假服务，退出上下文时关闭。"""
    server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    service = FakeService(url=f"http://127.0.0.1:{server.server_address[1]}")
    server.RequestHandlerClass = _handler_class(service)
    # 轮询间隔取得短，使关闭不必等缺省的半秒
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    )
    thread.start()
    try:
        yield service
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
