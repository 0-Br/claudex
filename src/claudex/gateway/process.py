"""网关进程的启动、复用、身份核对、停止与状态。

网关由 claudex 按需启动，以独立的会话在后台常驻，会话退出时不停止。启动在一把
文件锁之下进行：先看进程记录里的进程是不是网关，再按输入同步网关配置；以状态目录
为当前目录、`umask 077`、`WRITABLE_PATH` 指向状态目录启动，输出写入启动日志，进程
号、端口与二进制的路径写入进程记录；之后轮询健康检查，不通过时结束刚启动的进程。
正在运行的网关的端口与配置不同时报错，不替使用者结束它，因为结束网关会切断正在
经网关工作的会话。

网关经一个中间进程两次派生：中间进程启动网关、写出它的进程号之后立即退出并被
等待，网关于是脱离 claudex 的进程树，由系统收养。这样 claudex 之后 `exec claude`
时网关不成为 `claude` 的子进程，网关退出时不会挂在会话下成为僵尸进程。

身份的核对：进程记录里的进程仍在，可执行文件与记录里启动时“网关的链接”所指的
版本文件解析之后相同，命令行带着 `-config <生成的配置>`。比对启动时的版本文件而
不比对链接现在所指的，因为安装新版本只改指链接，旧版本的网关要到重启时才结束。
记录缺失而端口上有一个接受本机 key 的网关时照常使用；端口被不接受本机 key 的程序
占用时报错。停止时读不到记录，就在 `/proc` 里按可执行文件位于安装目录之下、命令行
带着生成的配置两条找网关（`find_untracked`）；找不到而端口上的网关健康时报错，不
结束它。
"""

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Generator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from claudex import keys, paths
from claudex.config import Config
from claudex.gateway.client import GatewayClient
from claudex.gateway.render import sync
from claudex.lineup import StaticMeta
from claudex.output import GatewayError, KeyFileError

LOCK_TIMEOUT = 10.0
READY_TIMEOUT = 10.0
STOP_TIMEOUT = 10.0
SPAWN_TIMEOUT = 10.0
POLL_SECONDS = 0.05
SPAWN_UMASK = 0o077
RECORD_FILE_MODE = 0o600
# 可执行文件被删去之后，`/proc/<pid>/exe` 的链接目标末尾带的后缀
DELETED_SUFFIX = " (deleted)"
# 中间进程：以独立的会话启动网关，输出追加到启动日志，写出网关的进程号之后退出，
# 不等待网关；参数依次是网关的二进制、生成的配置、启动日志
_LAUNCHER = """\
import subprocess
import sys

binary, config_file, log_file = sys.argv[1:4]
with open(log_file, "ab") as log:
    gateway = subprocess.Popen(
        [binary, "-config", config_file],
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
sys.stdout.write(str(gateway.pid))
"""


@dataclass(frozen=True)
class Running:
    """`ensure_running` 的结果。`pid` 在使用没有记录的现成网关时为 None。"""

    pid: int | None
    port: int
    started: bool
    rewritten: bool


@dataclass(frozen=True)
class Status:
    """网关的现状：进程、端口、二进制、两个版本与健康检查。

    `installed_version` 是网关的链接所指的版本，即下一次启动时运行的版本；
    `running_version` 是正在运行的网关启动时的版本，取自进程记录，网关不在运行、
    没有记录或者记录里的不是版本目录里的文件时为 None。两者不同时，安装的新版本
    要到 `claudex gateway restart` 之后才生效。
    """

    running: bool
    pid: int | None
    port: int
    binary: Path | None
    installed_version: str | None
    running_version: str | None
    healthy: bool


@dataclass(frozen=True)
class _Record:
    """进程记录：进程号、端口，以及启动时网关的链接所指的版本文件。"""

    pid: int
    port: int
    binary: Path


# -----------------------------------------------------------------------------
# 进程记录与身份


def _linked_binary(link: Path) -> Path:
    """网关的链接这时所指的版本文件（只跟一层）；链接不是符号链接时就是它自己。"""
    return link.parent / link.readlink() if link.is_symlink() else link


def _read_record() -> _Record | None:
    """读出进程记录；文件不存在、不能解析或缺少字段时为 None。"""
    try:
        loaded: object = json.loads(
            paths.gateway_pid_file().read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(loaded, dict):
        return None
    pid, port = loaded.get("pid"), loaded.get("port")
    binary = loaded.get("binary")
    if (
        not isinstance(pid, int)
        or not isinstance(port, int)
        or not isinstance(binary, str)
    ):
        return None
    return _Record(pid, port, Path(binary))


def _write_record(pid: int, port: int, binary: Path) -> None:
    directory = paths.ensure_private_dir(paths.state_dir())
    target = paths.gateway_pid_file()
    temporary = directory / f".{target.name}.{os.getpid()}.tmp"
    content = {"pid": pid, "port": port, "binary": str(binary)}
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, RECORD_FILE_MODE
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(content, stream)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def _alive(pid: int) -> bool:
    """进程是否还在；僵尸进程算不在。"""
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return False
    return text.rsplit(")", 1)[1].split()[0] != "Z"


def _is_gateway(record: _Record) -> bool:
    """记录里的进程是不是以生成的配置运行的网关。

    可执行文件与记录里启动时的版本文件比对，不与网关的链接现在所指的比对，因为
    安装新版本改指链接之后，旧版本的网关仍要认得出、停得掉。
    """
    pid = record.pid
    if not _alive(pid):
        return False
    try:
        exe = Path(f"/proc/{pid}/exe").readlink()
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    if exe != record.binary.resolve():
        return False
    return _runs_generated_config(argv)


def _runs_generated_config(argv: list[bytes]) -> bool:
    """命令行里 `-config` 之后是不是生成的网关配置。"""
    config_file = os.fsencode(str(paths.gateway_config_file()))
    return any(
        argv[index] == b"-config" and argv[index + 1] == config_file
        for index in range(len(argv) - 1)
    )


def find_untracked() -> int | None:
    """没有进程记录时，在 `/proc` 里找以生成的配置运行的网关（设计 0.5 1.2）。

    身份相符指两条同时成立：`/proc/<pid>/exe` 去掉“ (deleted)”后缀、解析之后位于
    网关安装目录解析之后的路径之下；命令行里 `-config` 之后正是生成的配置。只读
    `/proc`，不运行外部命令；读到的命令行只用于比较，不写入任何输出、日志与报错。

    返回
    ----------
    int | None
        第一个身份相符的进程号；没有时为 None。
    """
    install_dir = paths.gateway_versions_dir().resolve()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            exe = str((entry / "exe").readlink()).removesuffix(DELETED_SUFFIX)
            argv = (entry / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if not Path(exe).resolve().is_relative_to(install_dir):
            continue
        if _alive(pid) and _runs_generated_config(argv):
            return pid
    return None


def _terminate(pid: int, timeout: float) -> bool:
    """发出终止信号并等待退出；超时之后返回 False。"""
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    deadline = time.monotonic() + timeout
    while _alive(pid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_SECONDS)
    return True


# -----------------------------------------------------------------------------
# 锁、启动与就绪


@contextmanager
def _locked(timeout: float) -> Generator[None]:
    """持有网关的锁；等待超过 `timeout` 秒时抛 `GatewayError`。"""
    paths.ensure_private_dir(paths.state_dir())
    lock_file = paths.gateway_lock_file()
    with lock_file.open("a") as stream:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise GatewayError(
                        f"等待网关的锁 {lock_file} 超过 {timeout:g} 秒，仍未取得",
                        "另一个 claudex 正在启动或停止网关，请稍后重试；一直如此时检查"
                        "有没有卡住的 claudex 进程",
                    ) from None
                time.sleep(POLL_SECONDS)
        try:
            yield
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _spawn(binary: Path) -> int:
    """经中间进程启动网关，返回网关的进程号。

    `binary` 是进程记录里写下的版本文件；直接执行它而不经网关的链接，启动与记录
    之间链接被改指时，运行的仍是记录里的那一个版本。中间进程以状态目录为当前
    目录、`umask 077`、带 `WRITABLE_PATH` 的环境运行，这些都传给它启动的网关。
    启动日志在这里以 0600 建立并截断，中间进程以追加的方式写入。
    """
    state = paths.ensure_private_dir(paths.state_dir())
    log = paths.gateway_boot_log()
    os.close(os.open(log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, RECORD_FILE_MODE))
    try:
        launched = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                _LAUNCHER,
                str(binary),
                str(paths.gateway_config_file()),
                str(log),
            ],
            cwd=state,
            env={**os.environ, "WRITABLE_PATH": str(state)},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            umask=SPAWN_UMASK,
            timeout=SPAWN_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise GatewayError(
            f"启动网关的中间进程在 {SPAWN_TIMEOUT:g} 秒之内没有结束",
            f"查看启动日志 {log}",
        ) from None
    output = launched.stdout.strip()
    if launched.returncode != 0 or not output.isdigit():
        detail = launched.stderr.strip().splitlines()[-1:] or ["没有输出"]
        raise GatewayError(
            f"启动网关失败：{detail[0]}",
            f"查看启动日志 {log}",
        )
    return int(output)


def _wait_ready(client: GatewayClient, pid: int | None, timeout: float) -> bool:
    """在 `timeout` 秒之内轮询健康检查；刚启动的进程提前退出时不再等。"""
    deadline = time.monotonic() + timeout
    while True:
        if client.healthy():
            return True
        if pid is not None and not _alive(pid):
            return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_SECONDS)


def _not_ready(timeout: float) -> GatewayError:
    log = paths.gateway_boot_log()
    return GatewayError(
        f"网关在 {timeout:g} 秒之内没有通过健康检查",
        f"查看启动日志 {log}",
    )


def _client(config: Config) -> GatewayClient:
    return GatewayClient(
        config.port, keys.read_client_key(), keys.read_management_key()
    )


def _require_binary() -> Path:
    link = paths.gateway_link()
    if not link.exists():
        raise GatewayError(
            f"网关的二进制 {link} 不存在",
            "运行 claudex gateway install 安装网关",
        )
    return link


def ensure_running(
    config: Config,
    metadata: Mapping[str, StaticMeta],
    *,
    lock_timeout: float = LOCK_TIMEOUT,
    ready_timeout: float = READY_TIMEOUT,
    extra: Mapping[str, object] | None = None,
) -> Running:
    """同步网关配置，网关没有运行时启动，等到健康检查通过。

    参数
    ----------
    config : Config
        校验之后的配置。
    metadata : Mapping[str, StaticMeta]
        `lineup.static_metadata` 的结果，供网关配置的生成。
    lock_timeout, ready_timeout : float
        等待锁与等待就绪的时限，单位秒；测试经它们缩短。
    extra : Mapping[str, object] | None
        `render.check_extra` 校验过的片段，交给 `render.sync`；为 None 时在生成
        网关配置时读取。

    返回
    ----------
    Running
        网关的进程号与端口，这一次是否启动了网关、是否重写了网关配置。

    异常
    ----------
    GatewayError
        网关的二进制不存在、等锁超时、正在运行的网关的端口与配置不同、端口被
        不接受本机 key 的程序占用、启动失败、就绪超时。
    ConfigError、KeyFileError
        生成网关配置时的错误。
    """
    link = _require_binary()
    with _locked(lock_timeout):
        record = _read_record()
        if record is not None and not _is_gateway(record):
            paths.gateway_pid_file().unlink(missing_ok=True)
            record = None
        if record is not None and record.port != config.port:
            raise GatewayError(
                f"正在运行的网关（进程 {record.pid}）监听端口 {record.port}，"
                f"而配置里的端口是 {config.port}",
                "运行 claudex gateway restart，以新的端口重新启动网关；"
                "这会切断正在经网关工作的会话",
            )
        rewritten = sync(config, metadata, extra=extra).rewritten
        client = _client(config)
        if record is not None:
            if not _wait_ready(client, None, ready_timeout):
                raise _not_ready(ready_timeout)
            return Running(record.pid, config.port, False, rewritten)
        status_code = client.models_status()
        if status_code == 200:  # noqa: PLR2004  HTTP 的成功状态码
            return Running(None, config.port, False, rewritten)
        if status_code is not None:
            raise GatewayError(
                f"端口 {config.port} 被其他程序占用（该程序对本机 key 的应答是 "
                f"{status_code}）",
                "在 claudex.toml 的 [gateway] 里改用另一个 port，"
                "或者结束占用这个端口的程序",
            )
        binary = _linked_binary(link)
        pid = _spawn(binary)
        _write_record(pid, config.port, binary)
        if not _wait_ready(client, pid, ready_timeout):
            if not _terminate(pid, STOP_TIMEOUT):
                with suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
            paths.gateway_pid_file().unlink(missing_ok=True)
            raise _not_ready(ready_timeout)
        return Running(pid, config.port, True, rewritten)


def stop(
    config: Config,
    *,
    lock_timeout: float = LOCK_TIMEOUT,
    stop_timeout: float = STOP_TIMEOUT,
) -> bool:
    """核对身份之后结束网关进程。

    先按进程记录找；读不到记录、或者记录里的进程已经不是网关时删去残留的记录，再
    按 `find_untracked` 的判据在 `/proc` 里找。两处都找不到时看端口：端口上有健康的
    网关，说明它不是 claudex 启动的，报错而不结束任何进程（设计 0.5 1.2）。

    返回
    ----------
    bool
        结束了一个网关进程时为真；没有找到网关、端口上也没有健康的网关时为假。

    异常
    ----------
    GatewayError
        等锁超时；发出终止信号之后在 `stop_timeout` 秒之内没有退出；端口上的网关
        健康而找不到身份相符的进程。
    """
    with _locked(lock_timeout):
        record = _read_record()
        pid: int | None = None
        if record is not None and _is_gateway(record):
            pid = record.pid
        else:
            paths.gateway_pid_file().unlink(missing_ok=True)
            pid = find_untracked()
        if pid is None:
            try:
                foreign = _client(config).healthy()
            except KeyFileError:
                foreign = False
            if foreign:
                raise GatewayError(
                    f"端口 {config.port} 上的网关不是 claudex 启动的",
                    "claudex 不结束它；先结束这个网关的进程，再运行 claudex gateway "
                    "start，或者在 claudex.toml 的 [gateway] 里改用另一个 port",
                )
            return False
        if not _terminate(pid, stop_timeout):
            raise GatewayError(
                f"网关进程 {pid} 在 {stop_timeout:g} 秒之内没有退出",
                f"稍后再运行一次，或者运行 kill -9 {pid}",
            )
        paths.gateway_pid_file().unlink(missing_ok=True)
        return True


def status(config: Config) -> Status:
    """网关的现状；只读，不启动，不改动任何文件。

    已安装的版本取网关的链接现在所指的版本目录；运行中的版本取进程记录里启动时
    的版本文件，因为安装新版本之后、重启之前运行的仍是旧版本。
    """
    link = paths.gateway_link()
    binary = link if link.exists() else None
    installed = link.readlink().parent.name if link.is_symlink() else None
    record = _read_record()
    pid = None
    running_version = None
    if record is not None and _is_gateway(record):
        pid = record.pid
        if record.binary != link:
            running_version = record.binary.parent.name
    try:
        healthy = _client(config).healthy()
    except KeyFileError:
        healthy = False
    return Status(
        running=pid is not None or healthy,
        pid=pid,
        port=config.port,
        binary=binary,
        installed_version=installed,
        running_version=running_version,
        healthy=healthy,
    )
