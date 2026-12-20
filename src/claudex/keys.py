"""key 文件的生成、读取、权限与格式校验；`claudex-client-key` 的入口。

`client.key`（网关的下游 key）与 `management.key`（管理密钥）各是一行 64 位的小写
十六进制，由 `claudex init` 生成；通用来源的上游 key 写在 `keys/<来源名>.key`。
key 文件的权限都是 0600，`keys/` 是 0700。key 的内容是一行，至多带一个结尾的
换行；读取时权限或格式不正确即报错。key 的内容不进入任何异常与输出。
"""

import os
import re
import secrets
import stat
import sys
from pathlib import Path

from claudex import paths
from claudex.output import KeyFileError, emit, note, report

KEY_FILE_MODE = 0o600
LOCAL_KEY_BYTES = 32
_LOCAL_KEY = re.compile(r"[0-9a-f]{64}")
_SOURCE_KEY = re.compile(r"[!-~]+")
_SOURCE_NAME = re.compile(r"[a-z0-9-]+")


def _body(text: str) -> str:
    """去掉至多一个结尾的换行。"""
    return text.removesuffix("\n")


def _read(
    path: Path,
    pattern: re.Pattern[str],
    missing_fix: str | None,
    rewrite_fix: str = "重新生成或写入这个 key",
) -> str | None:
    """读取一个 key 文件并校验；文件不存在时，`missing_fix` 为 None 则返回 None。

    `rewrite_fix` 是文件不是普通文件或者格式不正确时给出的办法。
    """
    try:
        info = path.stat()
    except FileNotFoundError:
        if missing_fix is None:
            return None
        raise KeyFileError(f"key 文件 {path} 不存在", missing_fix) from None
    if not stat.S_ISREG(info.st_mode):
        raise KeyFileError(f"{path} 不是普通文件", f"删除这个文件，然后{rewrite_fix}")
    mode = stat.S_IMODE(info.st_mode)
    if mode != KEY_FILE_MODE:
        raise KeyFileError(
            f"key 文件 {path} 的权限是 {mode:04o}，应当是 0600",
            f"运行 chmod 600 {path}",
        )
    body = _body(path.read_text(encoding="utf-8"))
    if not pattern.fullmatch(body):
        raise KeyFileError(
            f"key 文件 {path} 的格式不正确：应当只有一行 key，至多带一个结尾的换行",
            rewrite_fix,
        )
    return body


def read_client_key() -> str:
    """读取网关的下游 key。

    异常
    ----------
    KeyFileError
        文件不存在、不是普通文件、权限不是 0600，或者不是一行 64 位小写十六进制。
    """
    key = _read(paths.client_key_file(), _LOCAL_KEY, "运行 claudex init 生成这个 key")
    assert key is not None
    return key


def read_management_key() -> str:
    """读取网关的管理密钥；失败的情形同 `read_client_key`。"""
    key = _read(
        paths.management_key_file(), _LOCAL_KEY, "运行 claudex init 生成这个 key"
    )
    assert key is not None
    return key


def _check_source_name(name: str) -> None:
    if not _SOURCE_NAME.fullmatch(name):
        raise KeyFileError(
            f"来源名 {name!r} 不符合规则", "来源名只使用小写字母、数字与连字符"
        )


def read_source_key(name: str) -> str | None:
    """读取来源 `name` 的上游 key。

    返回
    ----------
    str | None
        key 的内容；文件不存在时为 None。

    异常
    ----------
    KeyFileError
        文件存在而不是普通文件、权限不是 0600，或者不是一行不含空白的 key。
    """
    _check_source_name(name)
    return _read(
        paths.source_key_file(name),
        _SOURCE_KEY,
        None,
        f"运行 claudex key set {'-- ' if name.startswith('-') else ''}{name}，"
        "从标准输入重新提供这个来源的 key",
    )


def _require_config_dir() -> None:
    directory = paths.config_dir()
    if not directory.is_dir():
        raise KeyFileError(f"配置目录 {directory} 不存在", "先运行 claudex init")


def write_source_key(name: str, value: str) -> None:
    """把来源 `name` 的上游 key 写到 `keys/<name>.key`，替换已有的一份。

    参数
    ----------
    name : str
        来源名。
    value : str
        key 的内容，至多带一个结尾的换行。

    异常
    ----------
    KeyFileError
        来源名不合规则、key 为空或含空白与换行、配置目录不存在。

    说明
    ----------
    `keys/` 按需以 0700 建立；写入以同目录的临时文件加改名进行，权限 0600。
    """
    _check_source_name(name)
    body = _body(value)
    if not _SOURCE_KEY.fullmatch(body):
        raise KeyFileError(
            "key 的格式不正确：应当是一行不含空白的文本",
            "从标准输入只给出 key 本身",
        )
    _require_config_dir()
    directory = paths.ensure_private_dir(paths.keys_dir())
    target = paths.source_key_file(name)
    temporary = directory / f".{name}.key.{os.getpid()}.tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, KEY_FILE_MODE)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), KEY_FILE_MODE)
            stream.write(f"{body}\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def generate_local_keys() -> list[Path]:
    """生成缺失的 `client.key` 与 `management.key`，已有的不动。

    返回
    ----------
    list[Path]
        这一次新生成的文件。

    异常
    ----------
    KeyFileError
        配置目录不存在。
    """
    _require_config_dir()
    created: list[Path] = []
    for path in (paths.client_key_file(), paths.management_key_file()):
        try:
            descriptor = os.open(
                path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, KEY_FILE_MODE
            )
        except FileExistsError:
            continue
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), KEY_FILE_MODE)
            stream.write(f"{secrets.token_hex(LOCAL_KEY_BYTES)}\n")
        created.append(path)
    return created


def main() -> int:
    """`claudex-client-key` 的入口：向标准输出写一行下游 key。

    返回
    ----------
    int
        0 成功；1 key 文件缺失、权限或格式不正确；2 带了参数。失败时标准输出为空，
        原因写在标准错误。
    """
    if sys.argv[1:]:
        note("claudex-client-key：不接受参数，请不带参数运行")
        return 2
    try:
        key = read_client_key()
    except KeyFileError as error:
        return report(error)
    emit(key)
    return 0
