"""`claudex.keys`：key 文件的生成、读取、权限与格式，以及 `claudex-client-key`。

每个失败的用例都断言 key 的内容不在异常与输出里。
"""

import re
import stat
from pathlib import Path

import pytest

from claudex import keys
from claudex.output import KeyFileError
from conftest import Roots

CLIENT = "a" * 64
UPSTREAM = "fake-key-upstream-placeholder"


def _write(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)


def _assert_hidden(error: KeyFileError, secret: str) -> None:
    assert secret not in error.message
    assert secret not in (error.fix or "")
    assert secret not in str(error)


# --------------------------------------------------------------------------
# 本机的两枚 key


def test_generate_creates_both(roots: Roots) -> None:
    roots.config.mkdir(mode=0o700)
    created = keys.generate_local_keys()
    assert set(created) == {
        roots.config / "client.key",
        roots.config / "management.key",
    }
    for path in created:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert re.fullmatch(r"[0-9a-f]{64}\n", path.read_text(encoding="utf-8"))
    assert keys.read_client_key() != keys.read_management_key()


def test_generate_only_missing(roots: Roots) -> None:
    _write(roots.config / "client.key", CLIENT + "\n")
    created = keys.generate_local_keys()
    assert created == [roots.config / "management.key"]
    assert keys.read_client_key() == CLIENT


def test_generate_needs_config_dir() -> None:
    with pytest.raises(KeyFileError) as caught:
        keys.generate_local_keys()
    assert "claudex init" in (caught.value.fix or "")


@pytest.mark.parametrize("text", [CLIENT, CLIENT + "\n"])
def test_read_client_key(roots: Roots, text: str) -> None:
    _write(roots.config / "client.key", text)
    assert keys.read_client_key() == CLIENT


def test_read_management_key(roots: Roots) -> None:
    _write(roots.config / "management.key", "b" * 64 + "\n")
    assert keys.read_management_key() == "b" * 64


def test_missing_client_key_points_to_init() -> None:
    with pytest.raises(KeyFileError) as caught:
        keys.read_client_key()
    assert "claudex init" in (caught.value.fix or "")


def test_wrong_mode_rejected(roots: Roots) -> None:
    path = roots.config / "client.key"
    _write(path, CLIENT + "\n", mode=0o644)
    with pytest.raises(KeyFileError) as caught:
        keys.read_client_key()
    assert f"chmod 600 {path}" in (caught.value.fix or "")
    _assert_hidden(caught.value, CLIENT)


@pytest.mark.parametrize(
    "text",
    [
        "A" * 64 + "\n",
        "a" * 63 + "\n",
        CLIENT + "\n\n",
        CLIENT + "\nmore\n",
        " " + CLIENT,
        "",
    ],
)
def test_bad_local_format_rejected(roots: Roots, text: str) -> None:
    _write(roots.config / "client.key", text)
    with pytest.raises(KeyFileError) as caught:
        keys.read_client_key()
    _assert_hidden(caught.value, text.strip() or "\x00")


def test_key_must_be_regular_file(roots: Roots) -> None:
    (roots.config / "client.key").mkdir(parents=True)
    with pytest.raises(KeyFileError):
        keys.read_client_key()


# --------------------------------------------------------------------------
# 上游的 key


def test_source_key_missing_is_none() -> None:
    assert keys.read_source_key("or") is None


def test_write_then_read_source_key(roots: Roots) -> None:
    roots.config.mkdir(mode=0o700)
    keys.write_source_key("or", UPSTREAM + "\n")
    path = roots.config / "keys" / "or.key"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert path.read_text(encoding="utf-8") == UPSTREAM + "\n"
    assert keys.read_source_key("or") == UPSTREAM


def test_write_source_key_replaces(roots: Roots) -> None:
    roots.config.mkdir(mode=0o700)
    keys.write_source_key("or", "fake-key-old")
    keys.write_source_key("or", "fake-key-new")
    assert keys.read_source_key("or") == "fake-key-new"
    assert [p.name for p in (roots.config / "keys").iterdir()] == ["or.key"]


def test_write_source_key_needs_config_dir() -> None:
    with pytest.raises(KeyFileError) as caught:
        keys.write_source_key("or", UPSTREAM)
    assert "claudex init" in (caught.value.fix or "")
    _assert_hidden(caught.value, UPSTREAM)


@pytest.mark.parametrize(
    "value", ["", "\n", "two words", "line\nline", "fake-key\n\n", " fake-key"]
)
def test_write_source_key_bad_value(roots: Roots, value: str) -> None:
    roots.config.mkdir(mode=0o700)
    with pytest.raises(KeyFileError) as caught:
        keys.write_source_key("or", value)
    if value.strip():
        _assert_hidden(caught.value, value.strip())
    assert not (roots.config / "keys" / "or.key").exists()


def test_write_source_key_bad_name(roots: Roots) -> None:
    roots.config.mkdir(mode=0o700)
    with pytest.raises(KeyFileError):
        keys.write_source_key("../x", UPSTREAM)


def test_source_key_wrong_mode(roots: Roots) -> None:
    _write(roots.config / "keys" / "or.key", UPSTREAM + "\n", mode=0o640)
    with pytest.raises(KeyFileError) as caught:
        keys.read_source_key("or")
    _assert_hidden(caught.value, UPSTREAM)


def test_source_key_bad_format(roots: Roots) -> None:
    _write(roots.config / "keys" / "or.key", UPSTREAM + "\nextra\n")
    with pytest.raises(KeyFileError) as caught:
        keys.read_source_key("or")
    _assert_hidden(caught.value, UPSTREAM)


# --------------------------------------------------------------------------
# claudex-client-key


def test_main_prints_client_key(
    roots: Roots, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.argv", ["claudex-client-key"])
    _write(roots.config / "client.key", CLIENT + "\n")
    assert keys.main() == 0
    captured = capsys.readouterr()
    assert captured.out == CLIENT + "\n"
    assert captured.err == ""


@pytest.mark.parametrize("mode", [None, 0o644])
def test_main_failure_keeps_stdout_empty(
    roots: Roots,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    mode: int | None,
) -> None:
    monkeypatch.setattr("sys.argv", ["claudex-client-key"])
    if mode is not None:
        _write(roots.config / "client.key", CLIENT + "\n", mode=mode)
    assert keys.main() == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "client.key" in captured.err
    assert CLIENT not in captured.err


def test_main_rejects_arguments(
    roots: Roots, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.argv", ["claudex-client-key", "--x"])
    _write(roots.config / "client.key", CLIENT + "\n")
    assert keys.main() == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert CLIENT not in captured.err
