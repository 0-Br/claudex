"""`claudex.gateway.process`：网关进程的拉起、复用、身份核对、停止与状态。

以假网关的可执行文件为网关；时限经参数缩短，用例里没有真实的长等待。
"""

import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from claudex import config, paths
from claudex.config import Config
from claudex.gateway import process
from claudex.gateway.client import GatewayClient
from claudex.output import GatewayError
from conftest import CLIENT_KEY, MANAGEMENT_KEY, FakeGateway, Roots, free_port
from fake_gateway import make_env
from fake_services import FakeServices

type WriteConfig = Callable[[str], Path]
type WriteKeys = Callable[..., dict[str, str]]

PROFILE = "[profiles.main]\n" + "".join(
    f'{key} = "sub/model-a"\n' for key in ("main", "fable", "opus", "sonnet", "haiku")
)


def _config_text(port: int) -> str:
    return f'[gateway]\nport = {port}\n[sources.sub]\ntype = "codex"\n' + PROFILE


def _alive(pid: int) -> bool:
    """进程是否还在（僵尸进程算不在）。"""
    stat_file = Path(f"/proc/{pid}/stat")
    try:
        text = stat_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    return text.rsplit(")", 1)[1].split()[0] != "Z"


def _start_pids(fake_gateway: FakeGateway) -> list[int]:
    return [
        int(str(entry["pid"]))
        for entry in fake_gateway.requests()
        if entry.get("event") == "start"
    ]


@pytest.fixture
def cfg(
    write_config: WriteConfig, write_keys: WriteKeys, fake_gateway: FakeGateway
) -> Iterator[Config]:
    """一份只有订阅来源的配置与本机 key；用例结束时结束假网关拉起的全部进程。"""
    write_keys()
    loaded = config.load_config(write_config(_config_text(free_port())))
    try:
        yield loaded
    finally:
        for pid in _start_pids(fake_gateway):
            if _alive(pid):
                os.kill(pid, signal.SIGKILL)


def _client(cfg: Config) -> GatewayClient:
    return GatewayClient(cfg.port, CLIENT_KEY, MANAGEMENT_KEY)


# --------------------------------------------------------------------------
# 拉起与复用


def test_start_and_ready(cfg: Config, fake_gateway: FakeGateway, roots: Roots) -> None:
    running = process.ensure_running(cfg, {})
    assert running.started is True
    assert running.rewritten is True
    assert running.port == cfg.port
    assert isinstance(running.pid, int)
    assert _client(cfg).healthy()
    start = next(e for e in fake_gateway.requests() if e.get("event") == "start")
    assert start["pid"] == running.pid
    assert start["cwd"] == str(roots.state)
    assert start["writable_path"] == str(roots.state)
    assert start["umask"] == "077"
    record = json.loads(paths.gateway_pid_file().read_text(encoding="utf-8"))
    assert record["pid"] == running.pid
    assert record["port"] == cfg.port
    assert paths.gateway_boot_log().is_file()
    assert paths.gateway_pid_file().stat().st_mode & 0o777 == 0o600


def test_gateway_detached_from_caller(cfg: Config) -> None:
    running = process.ensure_running(cfg, {})
    assert running.pid is not None
    fields = Path(f"/proc/{running.pid}/stat").read_text(encoding="utf-8")
    state, ppid, _pgrp, session = fields.rsplit(")", 1)[1].split()[:4]
    assert state != "Z"
    assert int(ppid) != os.getpid()
    assert int(session) == running.pid


def test_port_changed_while_running_is_error(
    cfg: Config, write_config: WriteConfig
) -> None:
    running = process.ensure_running(cfg, {})
    assert running.pid is not None
    before = paths.gateway_config_file().read_bytes()
    new_port = free_port()
    changed = config.load_config(write_config(_config_text(new_port)))
    with pytest.raises(GatewayError) as caught:
        process.ensure_running(changed, {})
    assert str(cfg.port) in caught.value.message
    assert str(new_port) in caught.value.message
    assert "claudex gateway restart" in (caught.value.fix or "")
    assert _alive(running.pid)
    assert paths.gateway_config_file().read_bytes() == before
    assert json.loads(paths.gateway_pid_file().read_text())["pid"] == running.pid


def test_reuse_existing_process(cfg: Config, fake_gateway: FakeGateway) -> None:
    first = process.ensure_running(cfg, {})
    assert "$2a$" in paths.gateway_config_file().read_text(encoding="utf-8")
    second = process.ensure_running(cfg, {})
    assert second.started is False
    assert second.pid == first.pid
    assert second.rewritten is False
    assert len(_start_pids(fake_gateway)) == 1


def test_stale_record_replaced(cfg: Config, fake_gateway: FakeGateway) -> None:
    dead = subprocess.Popen(["true"])
    dead.wait()
    paths.ensure_private_dir(paths.state_dir())
    paths.gateway_pid_file().write_text(
        json.dumps({"pid": dead.pid, "port": cfg.port}), encoding="utf-8"
    )
    running = process.ensure_running(cfg, {})
    assert running.started is True
    assert running.pid != dead.pid
    assert _start_pids(fake_gateway) == [running.pid]


def test_record_of_other_program_not_trusted(cfg: Config) -> None:
    # 记录里的进程号属于一个还活着、却不是网关的程序（测试进程自己）
    paths.ensure_private_dir(paths.state_dir())
    paths.gateway_pid_file().write_text(
        json.dumps({"pid": os.getpid(), "port": cfg.port}), encoding="utf-8"
    )
    running = process.ensure_running(cfg, {})
    assert running.started is True
    assert running.pid != os.getpid()


def test_gateway_without_record_is_used(cfg: Config, fake_gateway: FakeGateway) -> None:
    first = process.ensure_running(cfg, {})
    paths.gateway_pid_file().unlink()
    second = process.ensure_running(cfg, {})
    assert second.started is False
    assert second.pid is None
    assert len(_start_pids(fake_gateway)) == 1
    assert first.pid is not None


def test_two_concurrent_calls_start_one(cfg: Config, fake_gateway: FakeGateway) -> None:
    results: list[process.Running] = []
    errors: list[BaseException] = []

    def run() -> None:
        try:
            results.append(process.ensure_running(cfg, {}))
        except BaseException as error:  # noqa: BLE001  线程里的异常交回主线程断言
            errors.append(error)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert errors == []
    assert sorted(r.started for r in results) == [False, True]
    assert len(_start_pids(fake_gateway)) == 1


# --------------------------------------------------------------------------
# 报错


def test_port_taken_by_other_program(
    write_config: WriteConfig,
    write_keys: WriteKeys,
    fake_gateway: FakeGateway,
    fake_services: FakeServices,
) -> None:
    write_keys()
    port = int(fake_services.openrouter.url.rsplit(":", 1)[1])
    cfg = config.load_config(write_config(_config_text(port)))
    with pytest.raises(GatewayError) as caught:
        process.ensure_running(cfg, {})
    assert str(port) in caught.value.message
    assert caught.value.fix is not None
    assert _start_pids(fake_gateway) == []
    assert CLIENT_KEY not in caught.value.message


def test_binary_missing(write_config: WriteConfig, write_keys: WriteKeys) -> None:
    write_keys()
    cfg = config.load_config(write_config(_config_text(free_port())))
    with pytest.raises(GatewayError) as caught:
        process.ensure_running(cfg, {})
    assert "claudex gateway install" in (caught.value.fix or "")


def test_ready_timeout_kills_new_process(
    cfg: Config, fake_gateway: FakeGateway
) -> None:
    fake_gateway.set_data({"start_delay": 30})
    with pytest.raises(GatewayError) as caught:
        process.ensure_running(cfg, {}, ready_timeout=0.5)
    assert str(paths.gateway_boot_log()) in (caught.value.fix or "")
    pids = _start_pids(fake_gateway)
    assert len(pids) == 1
    assert not _alive(pids[0])
    assert not paths.gateway_pid_file().exists()


def test_lock_timeout(cfg: Config) -> None:
    paths.ensure_private_dir(paths.state_dir())
    with paths.gateway_lock_file().open("w") as holder:
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
        with pytest.raises(GatewayError) as caught:
            process.ensure_running(cfg, {}, lock_timeout=0.2)
    assert caught.value.fix is not None


# --------------------------------------------------------------------------
# 停止与状态


def test_stop(cfg: Config) -> None:
    running = process.ensure_running(cfg, {})
    assert running.pid is not None
    assert process.stop(cfg) is True
    assert not _alive(running.pid)
    assert not paths.gateway_pid_file().exists()
    assert process.stop(cfg) is False


def _copied_version(roots: Roots, version: str) -> Path:
    """在版本目录里放一份解释器的副本，末尾追加版本名，使各版本的内容不同。"""
    executable = roots.gateway_versions / version / paths.GATEWAY_BINARY_NAME
    executable.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(Path(sys.executable).resolve(), executable)
    with executable.open("ab") as stream:
        stream.write(version.encode("ascii"))
    make_env(executable.parent)
    return executable


def _argv0(pid: int) -> str:
    """进程的命令行里第一个参数，即实际执行的路径。"""
    return Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[0].decode()


def _point_link(target: Path) -> None:
    """像 `gateway install` 一样把网关的链接改指 `target`。"""
    link = paths.gateway_link()
    temporary = link.with_name(f".{link.name}.switch")
    temporary.symlink_to(target)
    temporary.replace(link)


def test_restart_after_upgrade_runs_new_version(
    cfg: Config, fake_gateway: FakeGateway, roots: Roots
) -> None:
    del fake_gateway
    old = _copied_version(roots, "0.0.1-old")
    new = _copied_version(roots, "0.0.2-new")
    _point_link(old)
    first = process.ensure_running(cfg, {})
    assert first.pid is not None
    assert Path(f"/proc/{first.pid}/exe").readlink() == old
    # 直接执行记下的版本文件，记录与实际进程之间没有链接改指的窗口
    assert _argv0(first.pid) == str(old)
    _point_link(new)
    upgraded = process.status(cfg)
    assert (upgraded.installed_version, upgraded.running_version) == (
        "0.0.2-new",
        "0.0.1-old",
    )
    assert process.stop(cfg) is True
    assert not _alive(first.pid)
    assert process.status(cfg).running_version is None
    second = process.ensure_running(cfg, {})
    assert second.started is True
    assert second.pid is not None
    assert Path(f"/proc/{second.pid}/exe").readlink() == new
    restarted = process.status(cfg)
    assert (restarted.installed_version, restarted.running_version) == (
        "0.0.2-new",
        "0.0.2-new",
    )


def test_stop_without_gateway(cfg: Config) -> None:
    assert process.stop(cfg) is False


def test_status_running(cfg: Config, fake_gateway: FakeGateway) -> None:
    running = process.ensure_running(cfg, {})
    current = process.status(cfg)
    assert current.running is True
    assert current.pid == running.pid
    assert current.port == cfg.port
    assert current.binary == paths.gateway_link()
    assert current.installed_version == fake_gateway.version
    assert current.running_version == fake_gateway.version
    assert current.healthy is True


def test_status_stopped(cfg: Config, fake_gateway: FakeGateway) -> None:
    current = process.status(cfg)
    assert (current.running, current.pid, current.healthy) == (False, None, False)
    assert current.installed_version == fake_gateway.version
    assert current.running_version is None


def test_status_without_binary(
    write_config: WriteConfig, write_keys: WriteKeys
) -> None:
    write_keys()
    cfg = config.load_config(write_config(_config_text(free_port())))
    current = process.status(cfg)
    assert (current.binary, current.installed_version, current.running) == (
        None,
        None,
        False,
    )
