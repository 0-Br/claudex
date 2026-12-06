"""`claudex.output` 的异常层次、输出的去向、标记与颜色的判定。"""

import io

import pytest

from claudex import output
from claudex.output import (
    ClaudexError,
    ConfigError,
    GatewayError,
    KeyFileError,
    LaunchError,
    UsageError,
)


class _TtyStream(io.StringIO):
    """自称是终端的字符串流。"""

    def isatty(self) -> bool:
        return True


@pytest.mark.parametrize(
    "error_class", [ConfigError, KeyFileError, GatewayError, LaunchError, UsageError]
)
def test_derived_errors_share_base(error_class: type[ClaudexError]) -> None:
    error = error_class("坏了", fix="这样修")
    assert isinstance(error, ClaudexError)
    assert error.message == "坏了"
    assert error.fix == "这样修"


def test_fix_is_optional() -> None:
    assert ClaudexError("坏了").fix is None


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (ConfigError("x"), 1),
        (KeyFileError("x"), 1),
        (GatewayError("x"), 1),
        (LaunchError("x"), 1),
        (UsageError("x"), 2),
    ],
)
def test_exit_codes(error: ClaudexError, code: int) -> None:
    assert error.exit_code == code


def test_emit_writes_stdout(capsys: pytest.CaptureFixture[str]) -> None:
    output.emit("结果")
    captured = capsys.readouterr()
    assert captured.out == "结果\n"
    assert captured.err == ""


def test_note_writes_stderr(capsys: pytest.CaptureFixture[str]) -> None:
    output.note("提示")
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "提示\n"


@pytest.mark.parametrize(
    ("level", "tag"),
    [("ok", "[OK]"), ("warn", "[!]"), ("fail", "[X]"), ("info", "[i]")],
)
def test_mark_tags(
    level: output.Level, tag: str, capsys: pytest.CaptureFixture[str]
) -> None:
    output.mark(level, "一条结果")
    assert capsys.readouterr().out == f"{tag} 一条结果\n"


def test_mark_with_fix_adds_line(capsys: pytest.CaptureFixture[str]) -> None:
    output.mark("fail", "缺 key", fix="运行 claudex init")
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "[X] 缺 key"
    assert len(lines) == 2
    assert "运行 claudex init" in lines[1]


def test_error_text_has_message_and_fix() -> None:
    text = output.error_text(ConfigError("配置坏了", fix="改一改"))
    assert "配置坏了" in text
    assert "改一改" in text


def test_report_returns_exit_code(capsys: pytest.CaptureFixture[str]) -> None:
    assert output.report(UsageError("无法识别的词")) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "无法识别的词" in captured.err


def test_color_needs_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    assert output.use_color(_TtyStream()) is True
    assert output.use_color(io.StringIO()) is False


def test_no_color_disables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    assert output.use_color(_TtyStream()) is False


def test_mark_colors_tag_on_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    stream = _TtyStream()
    monkeypatch.setattr("sys.stdout", stream)
    output.mark("ok", "好")
    assert "\x1b[" in stream.getvalue()


def test_mark_plain_without_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = io.StringIO()
    monkeypatch.setattr("sys.stdout", stream)
    output.mark("ok", "好")
    assert "\x1b[" not in stream.getvalue()
