"""网关二进制的下载、校验与版本的切换（设计 §7.3）。

`install` 从网关的发布页下载 Linux x86_64 的归档，按同一发布的 `checksums.txt` 核对
SHA-256；核对之后先检查归档里每一个成员的路径与类型（不允许越界的路径、链接与特殊
文件），再只取出网关的二进制，放入“网关的各个版本”目录下以版本命名的子目录，最后把
“网关的链接”改指向它。已经装过的版本不再下载，只切换链接。不启动也不停止网关。
"""

import hashlib
import http.client
import io
import json
import os
import re
import tarfile
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import cast

from claudex import paths
from claudex.output import GatewayError

LATEST_RELEASE_URL = (
    "https://api.github.com/repos/router-for-me/CLIProxyAPI/releases/latest"
)
DOWNLOAD_BASE_URL = "https://github.com/router-for-me/CLIProxyAPI/releases/download"
CHECKSUMS_NAME = "checksums.txt"
BINARY_NAME = paths.GATEWAY_BINARY_NAME
RELEASE_TIMEOUT = 15.0
DOWNLOAD_TIMEOUT = 120.0
BINARY_MODE = 0o755
_VERSION = re.compile(r"v?(\d+\.\d+\.\d+)")


@dataclass(frozen=True)
class Installed:
    """一次安装的结果：版本、二进制的路径、链接是否改指了。"""

    version: str
    path: Path
    switched: bool


def _fetch(url: str, timeout: float, accept: str | None = None) -> bytes:
    headers = {"User-Agent": "claudex"}
    if accept is not None:
        headers["Accept"] = accept
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()
    except urllib.error.HTTPError as error:
        error.close()
        raise GatewayError(f"下载 {url} 返回状态码 {error.code}") from None
    except (urllib.error.URLError, OSError, http.client.IncompleteRead) as error:
        raise GatewayError(f"下载 {url} 失败：{error}") from None


def _version(text: str) -> str:
    match = _VERSION.fullmatch(text.strip())
    if match is None:
        raise GatewayError(
            f"{text!r} 不是网关的版本号",
            "写成 x.y.z 的形式，例如 claudex gateway install 1.2.3",
        )
    return match.group(1)


def latest_release() -> str:
    """查询网关最新的正式发布，返回不带 `v` 的版本号。

    异常
    ----------
    GatewayError
        查询失败，或者应答里的 `tag_name` 不是版本号。
    """
    raw = _fetch(LATEST_RELEASE_URL, RELEASE_TIMEOUT, "application/vnd.github+json")
    try:
        payload: object = json.loads(raw)
    except json.JSONDecodeError:
        raise GatewayError(f"发布页 {LATEST_RELEASE_URL} 的应答不是 JSON") from None
    tag = (
        cast("dict[str, object]", payload).get("tag_name")
        if isinstance(payload, dict)
        else None
    )
    if not isinstance(tag, str):
        raise GatewayError(f"发布页 {LATEST_RELEASE_URL} 的应答里没有 tag_name")
    return _version(tag)


def _asset(version: str) -> str:
    return f"CLIProxyAPI_{version}_linux_amd64.tar.gz"


def _expected_digest(manifest: str, asset: str) -> str:
    """从 `checksums.txt` 读出这个归档的 SHA-256；必须恰好有一行。"""
    found: list[str] = []
    for line in manifest.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == asset:  # noqa: PLR2004  每行是摘要与文件名两个字段
            found.append(parts[0].lower())
    if len(found) != 1 or not re.fullmatch(r"[0-9a-f]{64}", found[0]):
        raise GatewayError(f"{CHECKSUMS_NAME} 里没有恰好一条 {asset} 的 SHA-256")
    return found[0]


def _binary_member(data: bytes, version: str) -> bytes:
    """检查归档的全部成员，取出网关二进制的内容；有不允许的成员时拒绝。"""
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            members = archive.getmembers()
            binary: bytes | None = None
            for member in members:
                name = PurePosixPath(member.name)
                if name.is_absolute() or ".." in name.parts:
                    raise GatewayError(
                        f"版本 {version} 的归档里有越界的路径 {member.name!r}，"
                        "因此拒绝安装"
                    )
                if not (member.isfile() or member.isdir()):
                    raise GatewayError(
                        f"版本 {version} 的归档里有链接或特殊文件 {member.name!r}，"
                        "因此拒绝安装"
                    )
                if (
                    member.isfile()
                    and name.name == BINARY_NAME
                    and len(name.parts) == 1
                ):
                    stream = archive.extractfile(member)
                    if stream is None:
                        raise GatewayError(f"无法读取版本 {version} 归档中的二进制")
                    binary = stream.read()
    except tarfile.TarError as error:
        raise GatewayError(f"无法解包版本 {version} 的归档：{error}") from None
    if binary is None:
        raise GatewayError(f"版本 {version} 的归档里没有 {BINARY_NAME}")
    return binary


def _place_binary(version: str, content: bytes) -> Path:
    """把二进制写入版本目录：先写同目录的临时文件，再改名。"""
    directory = paths.gateway_versions_dir() / version
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / BINARY_NAME
    descriptor, temporary = tempfile.mkstemp(dir=directory, prefix=f".{BINARY_NAME}.")
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
        Path(temporary).chmod(BINARY_MODE)
        Path(temporary).replace(target)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return target


def _switch_link(target: Path) -> bool:
    """把“网关的链接”改指向 `target`；已经指向它时返回 False。"""
    link = paths.gateway_link()
    if link.is_symlink() and link.readlink() == target:
        return False
    link.parent.mkdir(parents=True, exist_ok=True)
    temporary = link.with_name(f".{link.name}.{os.getpid()}.tmp")
    temporary.unlink(missing_ok=True)
    temporary.symlink_to(target)
    temporary.replace(link)
    return True


def install(version: str | None) -> Installed:
    """安装网关的一个版本并切换链接。

    参数
    ----------
    version : str | None
        版本号，可以带 `v` 前缀；None 时取最新的正式发布。

    返回
    ----------
    Installed
        版本、二进制的路径与链接是否改指了。

    异常
    ----------
    GatewayError
        版本号不正确、下载失败、校验和不符、归档里有越界的路径、链接或特殊文件、
        归档里没有网关的二进制。
    """
    chosen = latest_release() if version is None else _version(version)
    existing = paths.gateway_versions_dir() / chosen / BINARY_NAME
    if existing.is_file():
        return Installed(chosen, existing, _switch_link(existing))
    asset = _asset(chosen)
    base = f"{DOWNLOAD_BASE_URL}/v{chosen}"
    manifest = _fetch(f"{base}/{CHECKSUMS_NAME}", RELEASE_TIMEOUT).decode("utf-8")
    expected = _expected_digest(manifest, asset)
    data = _fetch(f"{base}/{asset}", DOWNLOAD_TIMEOUT)
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected:
        raise GatewayError(
            f"版本 {chosen} 的归档 SHA-256 与 {CHECKSUMS_NAME} 不符，未解包",
            "请稍后重试；如持续不符，不要安装这个版本",
        )
    binary = _place_binary(chosen, _binary_member(data, chosen))
    return Installed(chosen, binary, _switch_link(binary))
