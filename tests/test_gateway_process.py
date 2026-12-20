"""`claudex.gateway.process`：网关进程的启动、复用、身份核对、停止与状态。

以假网关的可执行文件为网关；时限经参数缩短，用例里没有真实的长等待。
"""

import fcntl
import json
import os
import signal
import subprocess
import threading
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from claudex import config, paths
from claudex.config import Config
from claudex.gateway import process
from claudex.gateway.client import GatewayClient
from claudex.output import GatewayError
from conftest import (
    CLIENT_KEY,
    MANAGEMENT_KEY,
    FakeGateway,
    Roots,
    copied_version,
    free_port,
    point_link,
)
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
    except (FileNotFoundError, ProcessLookupError):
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
) -> Config:
    """只有订阅来源的配置与本机 key，进程由假网关夹具统一回收。"""
    del fake_gateway
    write_keys()
    return config.load_config(write_config(_config_text(free_port())))


def test_stop_rejects_replacement_before_first_sample(
    write_config: WriteConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current = config.load_config(write_config(_config_text(free_port())))
    file = paths.gateway_pid_file()
    paths.ensure_private_dir(file.parent)
    file.write_text(
        json.dumps(
            {
                "pid": 12345,
                "port": current.port,
                "binary": "synthetic",
                "instance_digest": "0" * 64,
            }
        )
    )
    original = file.read_bytes()
    monkeypatch.setattr(process, "_alive", lambda _pid: True)
    monkeypatch.setattr(process, "_is_gateway", lambda _record: True)
    monkeypatch.setattr(process, "find_untracked", lambda: 12345)
    monkeypatch.setattr(process, "_start_ticks", lambda _pid: 2)
    monkeypatch.setattr(
        process, "_open_handle", lambda _pid: os.open(os.devnull, os.O_RDONLY)
    )
    signals: list[int] = []

    def capture(_fd: int, sig: int) -> None:
        signals.append(sig)
        raise ProcessLookupError

    monkeypatch.setattr(signal, "pidfd_send_signal", capture)
    monkeypatch.setattr(os, "kill", capture)
    with pytest.raises(GatewayError, match="身份"):
        process.stop(current)
    assert not signals
    assert file.read_bytes() == original


@pytest.mark.parametrize("reused", [False, True])
def test_process_handle_identity(
    write_config: WriteConfig, monkeypatch: pytest.MonkeyPatch, reused: bool
) -> None:
    """核对身份后原进程退出，只能询问已经绑定的实例。"""
    current = config.load_config(write_config(_config_text(free_port())))
    record = process._Record(os.getpid(), current.port, Path("synthetic"))
    events: list[str] = []

    def opened(pid: int) -> int:
        assert pid == record.pid
        events.append("open")
        return os.open(os.devnull, os.O_RDONLY)

    def verify(_record: object) -> bool:
        events.append("check")
        return True

    def sent(_fd: int, sig: int) -> None:
        if sig:
            events.append("bound")
            raise ProcessLookupError

    def unbound(*_args: object) -> None:
        pytest.fail("不应根据裸 PID 发送信号")

    monkeypatch.setattr(process, "_read_record", lambda: record)
    monkeypatch.setattr(process, "_is_gateway", verify)
    monkeypatch.setattr(os, "pidfd_open", opened)
    monkeypatch.setattr(os, "kill", unbound)
    monkeypatch.setattr(signal, "pidfd_send_signal", sent)
    monkeypatch.setattr(
        process, "_start_ticks", lambda _pid: 1 + int(reused and "open" in events)
    )
    if reused:
        with pytest.raises(GatewayError, match="身份已经变化"):
            process.stop(current)
        assert "bound" not in events
    else:
        assert process.stop(current)
        assert events == ["open", "check", "bound"]


def _client(cfg: Config) -> GatewayClient:
    return GatewayClient(cfg.port, CLIENT_KEY, MANAGEMENT_KEY)


# --------------------------------------------------------------------------
# 启动与复用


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


@pytest.mark.parametrize("credential_ready", [True, False])
def test_opaque_removal_is_refused_until_gateway_stops(
    cfg: Config,
    fake_gateway: FakeGateway,
    credential_ready: bool,
) -> None:
    data: dict[str, object] = {"definitions": {"codex": [{"id": "model-a"}]}}
    if not credential_ready:
        data["credentials"] = []
    fake_gateway.set_data(data)
    extra = {
        "api-keys": {
            "openai-compatibility": [
                {
                    "name": "legacy",
                    "base-url": "https://example.invalid/v1",
                    "keys": [{"api-key": "fake-legacy-key"}],
                    "models": [{"name": "model-a", "alias": "model-a"}],
                }
            ]
        }
    }
    first = process.ensure_running(cfg, {}, extra=extra)
    assert _client(cfg).models() == ["model-a"]
    document = paths.gateway_config_file().read_bytes()
    digest = paths.gateway_digest_file().read_bytes()
    record = paths.gateway_pid_file().read_bytes()
    for _ in range(2):
        with pytest.raises(GatewayError, match="无法核实"):
            process.ensure_running(cfg, {}, extra={})
        assert paths.gateway_config_file().read_bytes() == document
        assert paths.gateway_digest_file().read_bytes() == digest
        assert paths.gateway_pid_file().read_bytes() == record
        assert _start_pids(fake_gateway) == [first.pid]
        assert _client(cfg).models() == ["model-a"]
    assert all(entry.get("path") != "/v1/messages" for entry in fake_gateway.requests())
    assert process.stop(cfg)
    assert process.ensure_running(cfg, {}, extra={}).started
    assert paths.gateway_digest_file().read_bytes() != digest


@pytest.mark.parametrize(
    "change", ["add-alias", "remove-alias", "add-prefixed", "exclude", "include"]
)
def test_live_subscription_collision_preserves_all_files(
    cfg: Config, fake_gateway: FakeGateway, change: str
) -> None:
    target = "oa/model-a"
    alias = {"codex": [{"name": "model-b", "alias": target}]}
    group = {
        "name": "oa",
        "prefix": "oa",
        "base-url": "https://example.invalid",
        "keys": [{"api-key": "fake-oa"}],
        "models": [{"name": "model-a"}],
    }
    generic = {"api-keys": {"openai-compatibility": [group]}}
    both = {**generic, "oauth": {"model-alias": alias}}
    excluded = {**both, "oauth-excluded-models": {"codex": ["model-b*"]}}
    before, after = {
        "add-alias": (generic, both),
        "remove-alias": (both, generic),
        "add-prefixed": ({}, generic),
        "exclude": (both, excluded),
        "include": (excluded, both),
    }[change]
    active = "model-b" if change in ("add-alias", "include") else target
    fake_gateway.set_data({"definitions": {"codex": [{"id": active}]}})
    first = process.ensure_running(cfg, {}, extra=before)
    files = (
        paths.gateway_config_file(),
        paths.gateway_digest_file(),
        paths.gateway_pid_file(),
    )
    original = [path.read_bytes() for path in files]
    for _ in range(2):
        with pytest.raises(GatewayError, match="无法核实"):
            process.ensure_running(cfg, {}, extra=after)
        assert [path.read_bytes() for path in files] == original
    assert _start_pids(fake_gateway) == [first.pid]


def test_equivalent_oauth_keys_keep_proof(cfg: Config) -> None:
    aliases = {"codex": [{"name": "model-b", "alias": "model-c", "fork": True}]}
    old = {"oauth-model-alias": aliases}
    first = process.ensure_running(cfg, {}, extra=old)
    proof = process.cold_route_proof(cfg, first.pid)
    assert proof is not None
    new = {"oauth": {"model-alias": aliases}}
    assert process.ensure_running(cfg, {}, extra=new).rewritten
    assert process.cold_route_proof(cfg, first.pid) == proof
    assert process.ensure_running(cfg, {}, extra={}).rewritten
    assert process.cold_route_proof(cfg, first.pid) is None


def test_observable_prefix_change_and_unrelated_options_can_reload(
    cfg: Config,
    fake_gateway: FakeGateway,
) -> None:
    fake_gateway.set_data({"definitions": {"codex": [{"id": "model-a"}]}})
    sources = {
        "openai-compatibility": [
            {
                "name": "legacy",
                "prefix": "legacy",
                "base-url": "https://example.invalid/v1",
                "keys": [{"api-key": "fake-legacy-key"}],
                "models": [{"name": "model-a"}, {"name": "witness"}],
            }
        ]
    }
    first = process.ensure_running(
        cfg,
        {},
        extra={
            "api-keys": sources,
            "routing": {"force-model-prefix": False},
        },
    )
    assert {"model-a", "legacy/model-a", "witness", "legacy/witness"} <= set(
        _client(cfg).models()
    )
    synced = process.ensure_running(cfg, {}, extra={"api-keys": sources})
    assert synced.rewritten
    assert not synced.started
    assert synced.pid == first.pid
    updated = process.ensure_running(
        cfg, {}, extra={"api-keys": sources, "debug": True}
    )
    assert updated.rewritten
    assert not updated.started
    assert updated.pid == first.pid
    assert _start_pids(fake_gateway) == [first.pid]


def test_reuse_existing_process(cfg: Config, fake_gateway: FakeGateway) -> None:
    first = process.ensure_running(cfg, {})
    assert "$2a$" in paths.gateway_config_file().read_text(encoding="utf-8")
    second = process.ensure_running(cfg, {})
    assert second.started is False
    assert second.pid == first.pid
    assert second.rewritten is False
    assert len(_start_pids(fake_gateway)) == 1


def test_route_change_and_revert_cannot_restore_startup_proof(cfg: Config) -> None:
    first = process.ensure_running(cfg, {})
    record = paths.gateway_pid_file()
    data = json.loads(record.read_text(encoding="utf-8"))
    assert len(data["routing_digest"]) == 64
    assert process.cold_route_proof(cfg, first.pid) is not None
    extra = {
        "api-keys": {
            "openai-compatibility": [
                {
                    "name": "separate",
                    "prefix": "separate",
                    "base-url": "https://example.invalid/v1",
                    "keys": [{"api-key": "fake-separate-key"}],
                    "models": [{"name": "model-c"}],
                }
            ]
        }
    }
    assert process.ensure_running(cfg, {}, extra=extra).pid == first.pid
    reset = json.loads(record.read_text(encoding="utf-8"))
    assert "routing_digest" not in reset
    assert reset["instance_digest"] == data["instance_digest"]
    assert process.cold_route_proof(cfg, first.pid) is None
    assert process.ensure_running(cfg, {}, extra={}).pid == first.pid
    assert json.loads(record.read_text(encoding="utf-8")) == reset
    assert process.cold_route_proof(cfg, first.pid) is None


def test_old_process_record_is_managed_but_never_backfilled(cfg: Config) -> None:
    first = process.ensure_running(cfg, {})
    record = paths.gateway_pid_file()
    data = json.loads(record.read_text(encoding="utf-8"))
    del data["routing_digest"]
    del data["instance_digest"]
    old = json.dumps(data)
    record.write_text(old, encoding="utf-8")
    assert process.ensure_running(cfg, {}).pid == first.pid
    assert process.cold_route_proof(cfg, first.pid) is None
    assert record.read_text(encoding="utf-8") == old
    assert process.stop(cfg)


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


def test_pidfd_unavailable_prevents_creation(
    cfg: Config, fake_gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(_pid: int) -> int:
        raise PermissionError

    with monkeypatch.context() as blocked:
        blocked.setattr(os, "pidfd_open", refused)
        with pytest.raises(GatewayError, match="进程描述符"):
            process.ensure_running(cfg, {})
        assert not process.status(cfg).running
    assert _start_pids(fake_gateway) == []


def test_failed_handoff_reaps_gateway(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """描述符已发送、启动方未确认时，创建者负责回收。"""
    received: list[int] = []
    receive = process.socket.recv_fds

    def abort(channel: process.socket.socket, size: int, count: int) -> None:
        raw, descriptors, _, _ = receive(channel, size, count)
        received.append(int(raw))
        for fd in descriptors:
            os.close(fd)
        raise TimeoutError

    monkeypatch.setattr(process.socket, "recv_fds", abort)
    with pytest.raises(GatewayError, match="TimeoutError"):
        process.ensure_running(cfg, {})
    (pid,) = received
    assert not _alive(pid)
    assert not paths.gateway_pid_file().exists()


def test_restart_rejects_changed_input_before_stopping(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = process.ensure_running(cfg, {})
    record = paths.gateway_pid_file().read_bytes()
    load = config.load_config

    def change(path: Path) -> Config:
        paths.gateway_extra_file().write_text("debug: true\n", encoding="utf-8")
        return load(path)

    monkeypatch.setattr(process, "load_config", change)
    with pytest.raises(GatewayError, match="启动输入已变化"):
        process.restart(cfg, {})
    assert process.status(cfg).pid == original.pid
    assert paths.gateway_pid_file().read_bytes() == record


def test_record_failure_cleans_new_gateway(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[int] = []

    def fail(record: process._Record) -> None:
        created.append(record.pid)
        raise OSError

    monkeypatch.setattr(process, "_write_record", fail)
    with pytest.raises(GatewayError):
        process.ensure_running(cfg, {})
    (pid,) = created
    assert not _alive(pid)
    assert not paths.gateway_pid_file().exists()


def test_instance_proof_changes_with_process_start(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    running = process.ensure_running(cfg, {})
    assert process.cold_route_proof(cfg, running.pid) is not None
    monkeypatch.setattr(process, "_start_ticks", lambda _pid: 1)
    assert process.cold_route_proof(cfg, running.pid) is None


def test_ready_timeout_kills_new_process(
    cfg: Config, fake_gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_gateway.set_data({"start_delay": 30})
    created: list[int] = []
    write = process._write_record

    def observe(record: process._Record) -> None:
        created.append(record.pid)
        write(record)

    monkeypatch.setattr(process, "_write_record", observe)
    with pytest.raises(GatewayError) as caught:
        process.ensure_running(cfg, {}, ready_timeout=0)
    assert str(paths.gateway_boot_log()) in (caught.value.fix or "")
    (pid,) = created
    assert not _alive(pid)
    assert not paths.gateway_pid_file().exists()


def test_ready_does_not_retry_after_http_error(
    cfg: Config, fake_gateway: FakeGateway
) -> None:
    fake_gateway.set_data({"unhealthy": True})
    with pytest.raises(GatewayError, match="503"):
        process.ensure_running(cfg, {})
    requests = [e for e in fake_gateway.requests() if e.get("path") == "/v1/models"]
    assert len(requests) == 1
    (pid,) = _start_pids(fake_gateway)
    assert not _alive(pid)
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
    """在版本目录里放一份解释器的副本（见 `conftest.copied_version`）。"""
    return copied_version(roots.gateway_versions, version)


def _argv0(pid: int) -> str:
    """进程的命令行里第一个参数，即实际执行的路径。"""
    return Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[0].decode()


def _point_link(target: Path) -> None:
    """像 `gateway install` 一样把网关的链接改指 `target`。"""
    point_link(paths.gateway_link(), target)


def _untracked_copy(cfg: Config, roots: Roots) -> int:
    """以版本目录里的副本启动网关，再删去进程记录；返回网关的进程号。"""
    _point_link(_copied_version(roots, "0.0.3-copy"))
    running = process.ensure_running(cfg, {})
    assert running.pid is not None
    paths.gateway_pid_file().unlink()
    return running.pid


def test_stop_without_record_finds_gateway(
    cfg: Config, fake_gateway: FakeGateway, roots: Roots
) -> None:
    """没有进程记录：从 /proc 找到身份相符的网关并结束它。"""
    del fake_gateway
    pid = _untracked_copy(cfg, roots)
    assert process.find_untracked() == pid
    assert process.stop(cfg) is True
    assert not _alive(pid)
    assert process.stop(cfg) is False


def test_stop_without_record_resolves_install_dir(
    cfg: Config,
    fake_gateway: FakeGateway,
    roots: Roots,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """安装目录经符号链接给出：两侧都解析之后比较，照样找得到。"""
    del fake_gateway
    pid = _untracked_copy(cfg, roots)
    alias = tmp_path / "versions-alias"
    alias.symlink_to(roots.gateway_versions)
    monkeypatch.setenv("CLAUDEX_GATEWAY_DIR", str(alias))
    assert process.find_untracked() == pid
    assert process.stop(cfg) is True
    assert not _alive(pid)


def test_stop_without_record_binary_deleted(
    cfg: Config, fake_gateway: FakeGateway, roots: Roots
) -> None:
    """运行中的版本文件已被删去（exe 带“ (deleted)”后缀）：照样认得出。"""
    del fake_gateway
    pid = _untracked_copy(cfg, roots)
    Path(f"/proc/{pid}/exe").readlink().unlink()
    assert process.stop(cfg) is True
    assert not _alive(pid)


def test_stop_without_record_other_config_not_ours(
    cfg: Config,
    fake_gateway: FakeGateway,
    roots: Roots,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """exe 在安装目录之下，但命令行里的配置不是这一个状态目录生成的：不是我们的网关。

    把 CLAUDEX_STATE_DIR 改到别处，生成的配置随之指向别处，而端口上的网关照样健康；
    这正是共用同一个网关目录的另一个 claudex 启动的网关。
    """
    del fake_gateway
    pid = _untracked_copy(cfg, roots)
    other = tmp_path / "other-state"
    other.mkdir(mode=0o700)
    monkeypatch.setenv("CLAUDEX_STATE_DIR", str(other))
    assert paths.gateway_config_file().parent == other
    assert process.find_untracked() is None
    with pytest.raises(GatewayError) as caught:
        process.stop(cfg)
    assert "不是 claudex 启动的" in caught.value.message
    assert _alive(pid)


def test_stop_foreign_gateway_on_port_is_error(
    cfg: Config, fake_gateway: FakeGateway
) -> None:
    """端口上的网关健康、却找不到身份相符的进程：不结束任何进程，报错。

    缺省安装的假网关的版本文件是指向解释器的链接，进程的 exe 不在安装目录之下。
    """
    running = process.ensure_running(cfg, {})
    assert running.pid is not None
    paths.gateway_pid_file().unlink()
    assert process.find_untracked() is None
    with pytest.raises(GatewayError) as caught:
        process.stop(cfg)
    assert f"端口 {cfg.port} 上的网关不是 claudex 启动的" in caught.value.message
    assert _alive(running.pid)
    # 读到的进程命令行不出现在报错里
    text = f"{caught.value.message}{caught.value.fix}"
    assert "-config" not in text
    assert str(paths.gateway_config_file()) not in text
    assert len(_start_pids(fake_gateway)) == 1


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


def test_query_status_reuses_deadline_only_for_matching_port(
    cfg: Config, fake_gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    running = process.ensure_running(cfg, {})
    pid = running.pid
    assert pid is not None
    stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    started = int(stat.rsplit(")", 1)[1].split()[19]) / os.sysconf("SC_CLK_TCK")
    monkeypatch.setattr(
        process,
        "time",
        SimpleNamespace(
            CLOCK_BOOTTIME=process.time.CLOCK_BOOTTIME,
            monotonic=lambda: 100.0,
            clock_gettime=lambda _: started + 4.0,
        ),
    )
    status, deadline = process.query_status(cfg)
    assert status.pid == pid
    assert status.healthy is True
    assert deadline == pytest.approx(106.0)
    assert process.lineup_deadline(pid, started=True, rewritten=True) == deadline
    assert process.lineup_deadline(pid, rewritten=True) == pytest.approx(110.0)
    other, no_deadline = process.query_status(replace(cfg, port=free_port()))
    assert other.pid == pid
    assert other.healthy is False
    assert no_deadline is None
    assert len(_start_pids(fake_gateway)) == 1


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
