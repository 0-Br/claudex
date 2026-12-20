"""`claudex.paths`：六个根的取值次序、各文件的位置与私有目录的建立。"""

import os
import pwd
import stat
from pathlib import Path

import pytest

from claudex import paths

# 四个带 XDG 回退的根：函数、环境变量、XDG 变量、相对 HOME 的缺省位置
_XDG_ROOTS = [
    (paths.config_dir, "CLAUDEX_CONFIG_DIR", "XDG_CONFIG_HOME", ".config/claudex"),
    (paths.data_dir, "CLAUDEX_DATA_DIR", "XDG_DATA_HOME", ".local/share/claudex"),
    (paths.state_dir, "CLAUDEX_STATE_DIR", "XDG_STATE_HOME", ".local/state/claudex"),
    (paths.cache_dir, "CLAUDEX_CACHE_DIR", "XDG_CACHE_HOME", ".cache/claudex"),
]
_PLAIN_ROOTS = [
    (paths.gateway_versions_dir, "CLAUDEX_GATEWAY_DIR", ".local/lib/cliproxyapi"),
    (paths.bin_dir, "CLAUDEX_BIN_DIR", ".local/bin"),
]
_ALL_ROOTS = [
    paths.config_dir,
    paths.data_dir,
    paths.state_dir,
    paths.cache_dir,
    paths.gateway_versions_dir,
    paths.bin_dir,
]


def test_relative_state_root_uses_invoking_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CLAUDEX_STATE_DIR", "local-state")
    assert paths.gateway_boot_log() == tmp_path / "local-state" / "gateway-boot.log"


def test_private_writer_keeps_target_on_interrupted_write(tmp_path: Path) -> None:
    path = tmp_path / "target"
    path.write_text("original")
    before = set(tmp_path.iterdir())

    def interrupt() -> None:
        with paths.private_writer(path) as stream:
            stream.write("partial")
            temporary = Path(stream.name)
            assert temporary.parent == tmp_path
            assert stat.S_IMODE(temporary.stat().st_mode) == 0o600
            assert path.read_text() == "original"
            raise OSError("interrupted")

    with pytest.raises(OSError, match="interrupted"):
        interrupt()
    assert path.read_text() == "original"
    assert set(tmp_path.iterdir()) == before
    with paths.private_writer(path) as stream:
        stream.write("replacement")
    assert path.read_text() == "replacement"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_roots_not_under_real_home() -> None:
    real_home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    for root in _ALL_ROOTS:
        resolved = root().resolve()
        assert not resolved.is_relative_to(real_home), root.__name__


@pytest.mark.parametrize(("func", "env", "xdg", "default"), _XDG_ROOTS)
def test_xdg_root_prefers_own_variable(
    func: object,
    env: str,
    xdg: str,
    default: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del default
    assert callable(func)
    monkeypatch.setenv(env, str(tmp_path / "own"))
    monkeypatch.setenv(xdg, str(tmp_path / "xdg"))
    assert func() == tmp_path / "own"


@pytest.mark.parametrize(("func", "env", "xdg", "default"), _XDG_ROOTS)
def test_xdg_root_uses_absolute_xdg(
    func: object,
    env: str,
    xdg: str,
    default: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del default
    assert callable(func)
    monkeypatch.delenv(env)
    monkeypatch.setenv(xdg, str(tmp_path / "xdg"))
    assert func() == tmp_path / "xdg" / "claudex"


@pytest.mark.parametrize(("func", "env", "xdg", "default"), _XDG_ROOTS)
def test_xdg_root_ignores_relative_xdg(
    func: object,
    env: str,
    xdg: str,
    default: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert callable(func)
    monkeypatch.delenv(env)
    monkeypatch.setenv(xdg, "relative/xdg")
    assert func() == Path.home() / default


@pytest.mark.parametrize(("func", "env", "xdg", "default"), _XDG_ROOTS)
def test_xdg_root_default(
    func: object,
    env: str,
    xdg: str,
    default: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert callable(func)
    monkeypatch.delenv(env)
    monkeypatch.delenv(xdg, raising=False)
    assert func() == Path.home() / default


@pytest.mark.parametrize(("func", "env", "default"), _PLAIN_ROOTS)
def test_plain_root_variable_and_default(
    func: object,
    env: str,
    default: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert callable(func)
    monkeypatch.setenv(env, str(tmp_path / "own"))
    assert func() == tmp_path / "own"
    monkeypatch.delenv(env)
    assert func() == Path.home() / default


def test_roots_evaluated_at_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDEX_STATE_DIR", str(tmp_path / "a"))
    first = paths.gateway_config_file()
    monkeypatch.setenv("CLAUDEX_STATE_DIR", str(tmp_path / "b"))
    assert paths.gateway_config_file() != first
    assert paths.gateway_config_file().parent == tmp_path / "b"


def test_file_locations() -> None:
    config = paths.config_dir()
    state = paths.state_dir()
    cache = paths.cache_dir()
    assert paths.config_file() == config / "claudex.toml"
    assert paths.gateway_extra_file() == config / "gateway.extra.yaml"
    assert paths.claude_extra_file() == config / "claude.extra.json"
    assert paths.client_key_file() == config / "client.key"
    assert paths.management_key_file() == config / "management.key"
    assert paths.source_key_file("or") == config / "keys" / "or.key"
    assert paths.auth_dir() == paths.data_dir() / "auth"
    assert paths.views_root() == state / "claude-view"
    assert paths.sessions_dir() == state / "sessions"
    assert paths.gateway_link() == paths.bin_dir() / "cli-proxy-api"
    for func in (
        paths.gateway_config_file,
        paths.gateway_digest_file,
        paths.gateway_pid_file,
        paths.gateway_lock_file,
        paths.gateway_boot_log,
        paths.quota_cache_file,
        paths.quota_lock_file,
        paths.profiles_file,
    ):
        assert func().parent == state, func.__name__
    assert paths.profiles_file().name == "profiles.json"
    for func in (paths.definitions_cache_file, paths.openrouter_cache_file):
        assert func().parent == cache, func.__name__


def test_state_names_avoid_old_files() -> None:
    # 0.1 留下的状态文件由诊断删去，0.2 的文件不能与它们同名
    old = {
        "catalog.json",
        "quota.json",
        "refresh.json",
        "refresh.lock",
        "gateway-release.json",
        "gateway-start.lock",
        "gateway-bootstrap.log",
        "upgrade.lock",
        "gateway.pid",
    }
    for func in (
        paths.gateway_config_file,
        paths.gateway_digest_file,
        paths.gateway_pid_file,
        paths.gateway_lock_file,
        paths.gateway_boot_log,
        paths.quota_cache_file,
        paths.quota_lock_file,
        paths.profiles_file,
    ):
        assert func().name not in old, func.__name__


def test_ensure_private_dir_creates_0700(tmp_path: Path) -> None:
    target = tmp_path / "x" / "y"
    assert paths.ensure_private_dir(target) == target
    for path in (tmp_path / "x", target):
        assert stat.S_IMODE(path.stat().st_mode) == 0o700


def test_ensure_private_dir_tightens_existing(tmp_path: Path) -> None:
    target = tmp_path / "open"
    target.mkdir(mode=0o755)
    target.chmod(0o755)
    paths.ensure_private_dir(target)
    assert stat.S_IMODE(target.stat().st_mode) == 0o700
