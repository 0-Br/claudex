"""面向使用者的输出与错误的统一写法。

正式的结果写标准输出，提示与错误写标准错误。claudex 自己的异常都从 `ClaudexError`
派生，程序的入口经 `report` 把它换成一段错误与退出码；没有预料到的异常照常抛出。
颜色只在标准输出是终端、并且没有设置 `NO_COLOR` 时使用。
"""

import os
import sys
from typing import ClassVar, Literal, TextIO

type Level = Literal["ok", "warn", "fail", "info"]

# 四种标记与各自的 ANSI 颜色
_TAGS: dict[Level, str] = {"ok": "[OK]", "warn": "[!]", "fail": "[X]", "info": "[i]"}
_COLORS: dict[Level, str] = {
    "ok": "\x1b[32m",
    "warn": "\x1b[33m",
    "fail": "\x1b[31m",
    "info": "\x1b[36m",
}
_RESET = "\x1b[0m"


class ClaudexError(Exception):
    """claudex 的异常基类。

    参数
    ----------
    message : str
        发生了什么、期望的是什么。
    fix : str | None
        解决的办法，没有时为 None。

    说明
    ----------
    `exit_code` 是入口处换成的退出码，派生类按需改写。
    """

    exit_code: ClassVar[int] = 1

    def __init__(self, message: str, fix: str | None = None) -> None:
        """记下消息与解决的办法。"""
        super().__init__(message)
        self.message = message
        self.fix = fix


class ConfigError(ClaudexError):
    """`claudex.toml` 或两份片段的结构与取值错误。"""


class KeyFileError(ClaudexError):
    """key 文件缺失、权限或格式不正确。"""


class GatewayError(ClaudexError):
    """网关的进程、请求或安装失败。"""


class LaunchError(ClaudexError):
    """启动的校验或准备失败。"""


class UsageError(ClaudexError):
    """命令行的用法错误，退出码 2。"""

    exit_code: ClassVar[int] = 2


def use_color(stream: TextIO) -> bool:
    """判断向 `stream` 写出时是否使用颜色。

    参数
    ----------
    stream : TextIO
        要写出的流。

    返回
    ----------
    bool
        `stream` 是终端并且没有设置 `NO_COLOR` 时为真。
    """
    return stream.isatty() and "NO_COLOR" not in os.environ


def emit(text: str) -> None:
    """向标准输出写一行正式的结果。"""
    sys.stdout.write(f"{text}\n")


def note(text: str) -> None:
    """向标准错误写一行提示。"""
    sys.stderr.write(f"{text}\n")


def mark(level: Level, text: str, fix: str | None = None) -> None:
    """向标准输出写一行带标记的结果，有解决的办法时另起一行写出。

    参数
    ----------
    level : Level
        `ok`、`warn`、`fail`、`info` 之一，分别写成 `[OK]`、`[!]`、`[X]`、`[i]`。
    text : str
        结果的内容。
    fix : str | None
        解决的办法。
    """
    tag = _TAGS[level]
    if use_color(sys.stdout):
        tag = f"{_COLORS[level]}{tag}{_RESET}"
    sys.stdout.write(f"{tag} {text}\n")
    if fix is not None:
        sys.stdout.write(f"    解决的办法：{fix}\n")


def error_text(error: ClaudexError) -> str:
    """把异常写成给使用者看的一段文本：一行错误，有解决的办法时另起一行。"""
    text = f"claudex：{error.message}"
    if error.fix is not None:
        text += f"\n    解决的办法：{error.fix}"
    return text


def report(error: ClaudexError) -> int:
    """把异常写到标准错误，返回它对应的退出码。"""
    note(error_text(error))
    return error.exit_code
