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
    """一条应答：状态码、请求体与内容类型。"""

    status: int
    body: bytes
    content_type: str = "application/json"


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

    def route(self, method: str, path: str, handler: Handler) -> None:
        """登记一个按请求现算应答的处理函数。"""
        self.routes[(method, path)] = handler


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
            self.send_header("Content-Type", reply.content_type)
            self.send_header("Content-Length", str(len(reply.body)))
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
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield service
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
