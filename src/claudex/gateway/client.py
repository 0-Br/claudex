"""对本机网关的 HTTP 请求，包括管理接口。

全部请求发往 `127.0.0.1`，不经环境里的代理，带超时。客户端的 key 与管理密钥只放在
请求头里；失败时抛 `GatewayError`，消息里写地址与状态码，不写 key。
"""

import http.client
import json
import urllib.error
import urllib.request
from collections.abc import Mapping
from typing import cast, override
from urllib.parse import urlencode

from claudex.output import GatewayError

REQUEST_TIMEOUT = 5.0
ANTHROPIC_VERSION = "2023-06-01"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """带认证的请求只交给原目标，重定向作为普通的 HTTP 错误处理。"""

    @override
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
        newurl: str,
    ) -> None:
        """不为新地址创建请求，也不复制原请求的认证头。"""
        return None


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
# 直连来源沿用调用环境里的代理。本机网关的禁代理设置不适用于这条路径。
AUTHENTICATED_OPENER = urllib.request.build_opener(_NoRedirect())


class _NotListeningError(GatewayError):
    """连接被拒绝；只有这个错误可能表示尚未开始监听。"""


class GatewayClient:
    """本机网关的客户端。

    参数
    ----------
    port : int
        网关监听的端口。
    client_key : str
        下游 key，用于 `/v1/*`。
    management_key : str
        管理密钥，用于 `/v8/management/*`。
    timeout : float
        每个请求的超时，单位秒。
    """

    def __init__(
        self,
        port: int,
        client_key: str,
        management_key: str,
        *,
        timeout: float = REQUEST_TIMEOUT,
    ) -> None:
        """记下端口、两枚 key 与超时。"""
        self.port = port
        self.timeout = timeout
        self._client_key = client_key
        self._management_key = management_key

    def _url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def _send(
        self,
        method: str,
        path: str,
        *,
        management: bool,
        body: object = None,
        extra_headers: Mapping[str, str] | None = None,
        query: Mapping[str, str] | None = None,
    ) -> tuple[int, bytes]:
        """发出一个请求，返回状态码与应答体；连不上时抛 `GatewayError`。"""
        key = self._management_key if management else self._client_key
        data = None if body is None else json.dumps(body).encode("utf-8")
        url = self._url(path)
        if query:
            url = f"{url}?{urlencode(query)}"
        request = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                **(extra_headers or {}),
            },
        )
        try:
            with _OPENER.open(request, timeout=self.timeout) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            with error:
                try:
                    return error.code, error.read()
                except (OSError, http.client.HTTPException) as broken:
                    # 报错的应答体读到一半中断，同样是请求失败
                    raise self._failed(method, path, broken) from None
        except (
            urllib.error.URLError,
            OSError,
            http.client.HTTPException,
            ValueError,
        ) as error:
            raise self._failed(method, path, getattr(error, "reason", error)) from None

    def _failed(self, method: str, path: str, reason: object) -> GatewayError:
        """请求没有完成（连不上、超时、应答读到一半中断）时的报错。"""
        kind = (
            _NotListeningError
            if isinstance(reason, ConnectionRefusedError)
            else GatewayError
        )
        return kind(
            f"请求本机网关 {method} {self._url(path)} 失败：{type(reason).__name__}",
            "运行 claudex gateway status 查看网关是否在运行",
        )

    def _json(
        self,
        method: str,
        path: str,
        *,
        management: bool,
        body: object = None,
        query: Mapping[str, str] | None = None,
    ) -> object:
        """发出请求，要求状态码 200 并且应答是 JSON，返回解析之后的内容。"""
        status, raw = self._send(
            method, path, management=management, body=body, query=query
        )
        if status != 200:  # noqa: PLR2004  HTTP 的成功状态码
            raise GatewayError(
                f"本机网关 {method} {self._url(path)} 返回状态码 {status}",
                "运行 claudex doctor 检查网关与 key",
            )
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            raise GatewayError(
                f"本机网关 {method} {self._url(path)} 的应答不是 JSON"
            ) from None

    def _shape_error(self, path: str, what: str) -> GatewayError:
        return GatewayError(f"本机网关 {self._url(path)} 的应答形状不正确：{what}")

    def _list_of_objects(
        self, value: object, path: str, what: str
    ) -> list[dict[str, object]]:
        if not isinstance(value, list):
            raise self._shape_error(path, f"{what} 不是列表")
        items = cast("list[object]", value)
        if not all(isinstance(item, dict) for item in items):
            raise self._shape_error(path, f"{what} 里有不是对象的条目")
        return cast("list[dict[str, object]]", items)

    def _read_model_ids(self, payload: object, path: str, field: str) -> list[str]:
        """读取清单条目的字符串 ID，错误中不包含应答内容。"""
        if not isinstance(payload, dict):
            raise self._shape_error(path, "顶层不是对象")
        entries = self._list_of_objects(
            cast("dict[str, object]", payload).get(field), path, field
        )
        ids = [entry.get("id") for entry in entries]
        if not all(isinstance(model_id, str) for model_id in ids):
            raise self._shape_error(path, f"{field} 里有没有字符串 id 的条目")
        return cast("list[str]", ids)

    def models(self) -> list[str]:
        """`GET /v1/models` 列出的全部模型 id。"""
        path = "/v1/models"
        return self._read_model_ids(
            self._json("GET", path, management=False), path, "data"
        )

    def registered_model_ids(self, name: str) -> frozenset[str]:
        """返回单份凭据在运行中网关的注册 ID；`name` 为文件名或凭据 ID。

        有效空应答表示没有登记。失败时抛 `GatewayError`，不写出凭据标识、查询串或应答。
        """
        path = "/v8/management/credentials/models"
        payload = self._json("GET", path, management=True, query={"name": name})
        return frozenset(self._read_model_ids(payload, path, "models"))

    def model_definitions(self, channel: str) -> list[dict[str, object]]:
        """订阅通道 `channel` 的模型定义，即应答里 `models` 的各项。"""
        path = f"/v8/management/routing/model-definitions/{channel}"
        payload = self._json("GET", path, management=True)
        if not isinstance(payload, dict):
            raise self._shape_error(path, "顶层不是对象")
        return self._list_of_objects(
            cast("dict[str, object]", payload).get("models"), path, "models"
        )

    def credentials(self) -> list[dict[str, object]]:
        """凭据清单，即应答里 `files` 的各项。"""
        path = "/v8/management/credentials"
        payload = self._json("GET", path, management=True, query={})
        if not isinstance(payload, dict):
            raise self._shape_error(path, "顶层不是对象")
        return self._list_of_objects(
            cast("dict[str, object]", payload).get("files"), path, "files"
        )

    def api_call(
        self,
        auth_index: str,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: str | None = None,
    ) -> tuple[int, str]:
        """经网关以已存的凭据代发一个请求。

        参数
        ----------
        auth_index : str
            凭据清单里的 `auth_index`。
        method, url : str
            上游请求的方法与地址。
        headers : Mapping[str, str]
            上游请求的请求头。
        body : str | None
            上游请求的请求体。

        返回
        ----------
        tuple[int, str]
            上游的状态码与应答体。
        """
        path = "/v8/management/requests/api-call"
        request: dict[str, object] = {
            "auth_index": auth_index,
            "method": method,
            "url": url,
            "header": dict(headers),
        }
        if body is not None:
            request["data"] = body
        payload = self._json("POST", path, management=True, body=request)
        if not isinstance(payload, dict):
            raise self._shape_error(path, "顶层不是对象")
        result = cast("dict[str, object]", payload)
        status = result.get("status_code")
        text = result.get("body", "")
        if not isinstance(status, int) or not isinstance(text, str):
            raise self._shape_error(path, "缺少 status_code 或 body")
        return status, text

    def models_status(self) -> int | None:
        """返回 `GET /v1/models` 的状态码；连接被拒绝时为 None。

        其他传输错误抛出 `GatewayError`，不视为尚未监听。
        """
        try:
            status, _raw = self._send("GET", "/v1/models", management=False)
        except _NotListeningError:
            return None
        return status

    def messages(self, body: Mapping[str, object]) -> tuple[int, str]:
        """经网关发一条 Anthropic 格式的 `POST /v1/messages`，返回状态码与应答体。

        带 `anthropic-version` 请求头，与 Claude Code 的请求一致。不按状态码抛错，
        由调用方判定；连不上时抛 `GatewayError`。
        """
        status, raw = self._send(
            "POST",
            "/v1/messages",
            management=False,
            body=dict(body),
            extra_headers={"anthropic-version": ANTHROPIC_VERSION},
        )
        return status, raw.decode("utf-8", errors="replace")

    def healthy(self) -> bool:
        """健康检查：带客户端 key 的 `GET /v1/models` 返回 200。"""
        try:
            return self.models_status() == 200  # noqa: PLR2004  HTTP 的成功状态码
        except GatewayError:
            return False
