"""全部测试共用的隔离与辅助夹具。

自动生效的夹具 `roots` 把六个可写的根与 HOME 指到本用例的临时目录，在临时的
HOME 下伪造一份使用者的 Claude 配置（`~/.claude/` 与 `~/.claude.json`），并清掉
继承来的 `ANTHROPIC_*`、`CLAUDE_CONFIG_DIR`、`CLAUDEX_*`、`XDG_*_HOME`、`NO_COLOR`
与代理变量。配置目录与数据目录不预先建立，因为它们只由 `claudex init` 建立；状态、
缓存、网关的两个目录同样不预先建立。

另一个自动生效的夹具 `fake_claude` 把 `CLAUDEX_CLAUDE_BIN` 指向假的 `claude`，使任何
用例都不会运行真实的 `claude`。

其余的夹具：`main_claude`（伪造的主配置与取快照的函数），`write_config`（写
`claudex.toml`），`write_keys`（写本机的两枚 key 与上游的 key），`fake_gateway`（装好
假网关，用例结束时结束它启动过的进程），`fake_services`（进程内的假 HTTP 服务），
`run_claudex`（以子进程运行 claudex 的入口）。
"""

import fcntl
import hashlib
import importlib
import json
import os
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from fake_claude import RECORD_ENV
from fake_gateway import BINARY_NAME as GATEWAY_BINARY_NAME
from fake_gateway import DATA_NAME, LOG_NAME, install, make_env
from fake_services import FakeServices, running_service

# 伪造的本机 key：一眼可见的占位值，格式合乎要求
CLIENT_KEY = "a" * 64
MANAGEMENT_KEY = "b" * 64
FAKE_GATEWAY_VERSION = "0.0.1-test"
# 子进程的代理：不可达的本机端口，经它的请求立即失败
BLOCKED_PROXY = "http://127.0.0.1:9"
_CLEARED_PREFIXES = ("ANTHROPIC_", "CLAUDEX_")
_CLEARED_NAMES = (
    "CLAUDE_CONFIG_DIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "XDG_CACHE_HOME",
    "NO_COLOR",
    "BASH_ENV",
    "ENV",
    "PYTHONPATH",
    "PYTHONHOME",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
)
# 伪造的主配置：相对 HOME 的路径与内容；目录以 / 结尾
_MAIN_CLAUDE: dict[str, str] = {
    ".claude/CLAUDE.md": "# 伪造的使用者 CLAUDE.md\n",
    ".claude/rules/": "",
    ".claude/rules/sample.md": "# 伪造的规则\n",
    ".claude/skills/": "",
    ".claude/skills/sample/": "",
    ".claude/skills/sample/SKILL.md": "---\nname: sample\n---\n伪造的 skill\n",
    ".claude/projects/": "",
    ".claude/settings.json": json.dumps(
        {
            "model": "opus",
            "permissions": {"allow": ["Bash(ls:*)"]},
            "hooks": {"UserPromptSubmit": []},
            "env": {"ANTHROPIC_SAMPLE": "placeholder", "OTHER": "1"},
        },
        indent=2,
    ),
    ".claude/.credentials.json": json.dumps(
        {"placeholder": "不是真实的登录凭据"}, ensure_ascii=False
    ),
    ".claude.json": json.dumps({"projects": {}, "numStartups": 1}),
}

type Snapshot = dict[str, str]


@dataclass(frozen=True)
class Roots:
    """本用例的六个根与临时的主目录。"""

    home: Path
    config: Path
    data: Path
    state: Path
    cache: Path
    gateway_versions: Path
    bin: Path


@dataclass(frozen=True)
class MainClaude:
    """伪造的使用者 Claude 配置：配置目录、配套的 `.claude.json` 与取快照的函数。"""

    dir: Path
    json: Path
    snapshot: Callable[[], Snapshot]


@dataclass(frozen=True)
class FakeGateway:
    """装好的假网关。

    `binary` 是“网关的链接”，`version` 是版本目录的名字。`set_data` 写配置文件旁边
    的夹具数据，`requests` 读出假网关记下的事件与请求。
    """

    binary: Path
    version: str
    data_file: Path
    log_file: Path

    def set_data(self, data: Mapping[str, object]) -> None:
        """写入夹具数据；假网关在下一个通过鉴权的请求时读到。

        可选键 `startup` 的值是从请求路径到 JSON 对象列表的映射。假网关对各路径
        按序返回 HTTP 200 和相应对象。序列耗尽后改用常规应答；再次写入夹具数据
        不重置正在运行的子进程里的序列进度。
        """
        self.data_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.data_file.write_text(json.dumps(data, ensure_ascii=False), "utf-8")

    @staticmethod
    def bound_port(process: subprocess.Popen[bytes]) -> int:
        """假网关自行绑定端口 0 后，通过管道返回实际监听端口。"""
        assert process.stdout is not None
        with process.stdout as stream:
            assert select.select([stream], [], [], 10)[0], "未取得假网关监听端口"
            line = stream.readline()
        assert line.strip().isdigit(), "假网关未成功监听"
        return int(line)

    def requests(self) -> list[dict[str, object]]:
        """按写入顺序读取全部事件与请求，包括健康检查及随后同路径的读取。"""
        if not self.log_file.exists():
            return []
        lines = self.log_file.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line]


def free_port() -> int:
    """取一个此刻空闲的本机端口。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def subprocess_env() -> dict[str, str]:
    """子进程用的环境：本用例的环境，代理变量指向不可达的本机端口。

    子进程不受 `no_external_urls` 的改指，所以发往外部的请求一律经这个代理而
    立即失败，不会联网；`NO_PROXY` 只放过本机，使本机的假服务照常可达。
    """
    env = {
        name: value
        for name, value in os.environ.items()
        if name.startswith(("CLAUDEX_", "ANTHROPIC_"))
        or name
        in (
            "PATH",
            "HOME",
            "TMPDIR",
            "LANG",
            "NO_COLOR",
            "CLAUDE_CONFIG_DIR",
            "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
            RECORD_ENV,
        )
    }
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        env[name] = env[name.lower()] = BLOCKED_PROXY
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost"
    return env


def install_version(versions_dir: Path, link: Path, version: str) -> Path:
    """再装一个假网关的版本并把网关的链接改指它，像 `gateway install` 那样。

    新版本的文件同样指向解释器，所以已经在运行的旧版本照样认得出；返回版本文件。
    """
    executable = versions_dir / version / link.name
    executable.parent.mkdir(parents=True, exist_ok=True)
    executable.symlink_to(Path(sys.executable).resolve())
    make_env(executable.parent)
    temporary = link.with_name(f".{link.name}.switch")
    temporary.symlink_to(executable)
    temporary.replace(link)
    return executable


def copied_version(versions_dir: Path, version: str) -> Path:
    """在版本目录里放一份解释器的副本，末尾追加版本名，使各版本的内容不同。

    副本不是指向解释器的链接，所以运行它的进程的 `/proc/<pid>/exe` 落在版本目录
    之下，没有进程记录时按身份找得到；返回版本文件。网关的链接不改指。
    """
    executable = versions_dir / version / GATEWAY_BINARY_NAME
    executable.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(Path(sys.executable).resolve(), executable)
    with executable.open("ab") as stream:
        stream.write(version.encode("ascii"))
    make_env(executable.parent)
    return executable


def point_link(link: Path, target: Path) -> None:
    """像 `gateway install` 一样把网关的链接改指 `target`。"""
    temporary = link.with_name(f".{link.name}.switch")
    temporary.symlink_to(target)
    temporary.replace(link)


def _build_main_claude(home: Path) -> None:
    for relative, content in _MAIN_CLAUDE.items():
        path = home / relative
        if relative.endswith("/"):
            path.mkdir(parents=True, exist_ok=True)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    (home / ".claude" / ".credentials.json").chmod(0o600)


def _snapshot(directory: Path, json_file: Path) -> Snapshot:
    """记下目录树里每个条目的类型与内容摘要，以及 `.claude.json` 的内容摘要。"""
    result: Snapshot = {}
    for path in sorted([directory, *directory.rglob("*")]):
        key = str(path.relative_to(directory.parent))
        if path.is_symlink():
            result[key] = f"link:{path.readlink()}"
        elif path.is_dir():
            result[key] = "dir"
        else:
            result[key] = "file:" + hashlib.sha256(path.read_bytes()).hexdigest()
    if json_file.exists():
        digest = hashlib.sha256(json_file.read_bytes()).hexdigest()
        result[str(json_file)] = f"file:{digest}"
    return result


@pytest.fixture(autouse=True)
def roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Roots:
    """把六个根与 HOME 指到临时目录，伪造主配置，清掉继承来的变量。"""
    for name in list(os.environ):
        if name.startswith(_CLEARED_PREFIXES) or name in _CLEARED_NAMES:
            monkeypatch.delenv(name)
    result = Roots(
        home=tmp_path / "home",
        config=tmp_path / "config",
        data=tmp_path / "data",
        state=tmp_path / "state",
        cache=tmp_path / "cache",
        gateway_versions=tmp_path / "gateway-versions",
        bin=tmp_path / "gateway-env" / "bin",
    )
    result.home.mkdir()
    (tmp_path / "tmp").mkdir()
    monkeypatch.setenv("HOME", str(result.home))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    for env, path in (
        ("CLAUDEX_CONFIG_DIR", result.config),
        ("CLAUDEX_DATA_DIR", result.data),
        ("CLAUDEX_STATE_DIR", result.state),
        ("CLAUDEX_CACHE_DIR", result.cache),
        ("CLAUDEX_GATEWAY_DIR", result.gateway_versions),
        ("CLAUDEX_BIN_DIR", result.bin),
    ):
        monkeypatch.setenv(env, str(path))
    _build_main_claude(result.home)
    return result


# 测试里外部服务的地址一律先指到这个不可达的本机地址；需要外部服务的用例再把它们
# 改指到进程内的假服务
BLOCKED_URL = "http://127.0.0.1:9/blocked-in-tests"


@pytest.fixture(autouse=True)
def no_external_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    """把各模块里外部服务的地址常量改成不可达的本机地址，测试不会联网。"""
    targets = {
        "claudex.lineup": ("OPENROUTER_MODELS_URL",),
        "claudex.gateway.install": ("LATEST_RELEASE_URL", "DOWNLOAD_BASE_URL"),
        # openrouter 类来源的上游地址，`cli` 列出上游的模型时也用它
        "claudex.gateway.render": ("OPENROUTER_BASE_URL",),
        "claudex.quota": (
            "CODEX_USAGE_URL",
            "OPENROUTER_CREDITS_URL",
        ),
    }
    for module_name, names in targets.items():
        module = importlib.import_module(module_name)
        for name in names:
            monkeypatch.setattr(module, name, BLOCKED_URL)
    quota_module = importlib.import_module("claudex.quota")
    monkeypatch.setattr(quota_module, "ANTIGRAVITY_QUOTA_URLS", (BLOCKED_URL,))


@pytest.fixture
def instant_lineup_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """经过等待时只推进清单的单调时钟，不改变 HTTP、进程或缓存时钟。"""
    now = time.monotonic()

    def advance(seconds: float) -> None:
        nonlocal now
        now += seconds

    module = importlib.import_module("claudex.lineup")
    clock = SimpleNamespace(monotonic=lambda: now, sleep=advance, time=time.time)
    monkeypatch.setattr(module, "time", clock)


@pytest.fixture
def main_claude(roots: Roots) -> MainClaude:
    """伪造的主配置目录、配套的 `.claude.json` 与取快照的函数。"""
    directory = roots.home / ".claude"
    json_file = roots.home / ".claude.json"
    return MainClaude(directory, json_file, lambda: _snapshot(directory, json_file))


@pytest.fixture
def write_config(roots: Roots) -> Callable[[str], Path]:
    """返回一个函数：建立配置目录（0700），把文本写成 `claudex.toml`，返回它的路径。"""

    def write(text: str) -> Path:
        roots.config.mkdir(mode=0o700, exist_ok=True)
        path = roots.config / "claudex.toml"
        path.write_text(text, encoding="utf-8")
        return path

    return write


@pytest.fixture
def write_keys(roots: Roots) -> Callable[..., dict[str, str]]:
    """返回一个函数：写本机的两枚 key 与所给来源的上游 key，返回各自的内容。

    返回的字典里 `client` 与 `management` 是本机的两枚 key，其余的键是来源名。
    """

    def write(*sources: str) -> dict[str, str]:
        values = {"client": CLIENT_KEY, "management": MANAGEMENT_KEY}
        values.update({name: f"fake-{name}-key" for name in sources})
        roots.config.mkdir(mode=0o700, exist_ok=True)
        targets = {
            "client": roots.config / "client.key",
            "management": roots.config / "management.key",
        }
        if sources:
            (roots.config / "keys").mkdir(mode=0o700, exist_ok=True)
        for name in sources:
            targets[name] = roots.config / "keys" / f"{name}.key"
        for name, path in targets.items():
            path.write_text(values[name] + "\n", encoding="utf-8")
            path.chmod(0o600)
        return values

    return write


def _cleanup_gateway(entry: dict[str, object], state: Path) -> None:
    """只回收本用例的同一次启动，描述符绑定后再核对启动时刻和临时配置。"""
    pid = entry.get("pid")
    if entry.get("event") != "start" or not isinstance(pid, int):
        return
    try:
        handle = os.pidfd_open(pid)
    except ProcessLookupError:
        return
    try:
        proc = Path(f"/proc/{pid}")
        stat = (proc / "stat").read_bytes().rsplit(b")", 1)[1].split()
        if stat[0] == b"Z" or int(stat[19]) != entry["start_ticks"]:
            return
        args = (proc / "cmdline").read_bytes().split(b"\0")
        if args[1:3] != [b"-config", os.fsencode(state / "gateway.yaml")]:
            return
        signal.pidfd_send_signal(handle, signal.SIGKILL)
        exited = select.poll()
        exited.register(handle, select.POLLIN)
        assert exited.poll(5000), "假网关未在 5 秒内退出"
    except (ProcessLookupError, FileNotFoundError):
        # 检查期间实例已经退出。
        return
    finally:
        os.close(handle)


@pytest.fixture
def fake_gateway(roots: Roots) -> Iterator[FakeGateway]:
    """在“网关的各个版本”与“网关的链接”两个目录里装好假网关。

    claudex 启动的网关脱离测试进程，退出时按启动时刻和配置路径确认后回收。
    """
    link = install(roots.gateway_versions, roots.bin, FAKE_GATEWAY_VERSION)
    gateway = FakeGateway(
        binary=link,
        version=FAKE_GATEWAY_VERSION,
        data_file=roots.state / DATA_NAME,
        log_file=roots.state / LOG_NAME,
    )
    yield gateway
    for entry in gateway.requests():
        _cleanup_gateway(entry, roots.state)


@dataclass(frozen=True)
class FakeClaude:
    """假的 `claude`：可执行脚本的路径与它记下的每一次运行。"""

    path: Path
    record_file: Path

    def runs(self) -> list[dict[str, object]]:
        """每一次运行记下的参数、环境变量、当前目录与设置文件的内容。"""
        if not self.record_file.exists():
            return []
        lines = self.record_file.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line]


@pytest.fixture(autouse=True)
def fake_claude(
    roots: Roots, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> FakeClaude:
    """把 `CLAUDEX_CLAUDE_BIN` 指向假的 `claude`。

    使任何用例都不会运行真实的 `claude`。
    """
    del roots
    directory = tmp_path / "fake-claude-bin"
    directory.mkdir()
    script = directory / "claude"
    tests_dir = Path(__file__).resolve().parent
    script.write_text(
        f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(tests_dir)!r})\n"
        "import fake_claude\nfake_claude.main()\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    record_file = tmp_path / "fake-claude-runs.jsonl"
    monkeypatch.setenv("CLAUDEX_CLAUDE_BIN", str(script))
    monkeypatch.setenv(RECORD_ENV, str(record_file))
    return FakeClaude(script, record_file)


def lock_held(path: Path) -> bool:
    """通过另一个描述符的非阻塞申请判断锁是否已被持有。"""
    with path.open("a") as other:
        try:
            fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def complete(
    tmp_path: Path, script: str, words: list[str], *, models: str = ""
) -> list[str]:
    """在净化的 Bash 中执行实际补全脚本，只替换模型清单的输出。"""
    driver = tmp_path / "completion-driver.sh"
    driver.write_text(
        'claudex() { printf "%s" "$MODEL_OUTPUT"; }\n'
        + script
        + f"\nCOMP_WORDS=({shlex.join(words)})\nCOMP_CWORD={len(words) - 1}\n"
        + '_claudex\nprintf "%s\\n" "${COMPREPLY[@]}"\n',
        encoding="utf-8",
    )
    result = subprocess.run(
        ["bash", str(driver)],
        env={**subprocess_env(), "MODEL_OUTPUT": models},
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    return result.stdout.splitlines() if result.stdout.strip() else []


@pytest.fixture
def run_claudex() -> Callable[..., subprocess.CompletedProcess[str]]:
    """返回一个函数：以子进程运行 `python -m claudex.cli <参数>`，环境是本用例的环境。

    启动会话的路径最后 `exec` 一个程序，只能在子进程里测；`input` 是标准输入的文本。
    环境见 `subprocess_env`。以 `-P` 运行，当前目录里的同名包不会顶替被测的 claudex。
    """

    def run(*args: str, input: str | None = None) -> subprocess.CompletedProcess[str]:  # noqa: A002  与 subprocess.run 的参数同名
        return subprocess.run(
            [sys.executable, "-P", "-m", "claudex.cli", *args],
            env=subprocess_env(),
            input=input,
            stdin=None if input is not None else subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    return run


@pytest.fixture
def fake_services() -> Iterator[FakeServices]:
    """进程内的假服务：OpenRouter 的目录与余额接口、网关的发布页。"""
    with ExitStack() as stack:
        yield FakeServices(
            openrouter=stack.enter_context(running_service()),
            releases=stack.enter_context(running_service()),
        )
