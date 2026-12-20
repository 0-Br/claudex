"""claudex 读写的全部位置：六个根与由它们派生的文件路径。

每个根各认一个环境变量；配置、数据、状态与缓存四个根在没有设置自己的变量时，取
对应的 `XDG_*_HOME`（设置了并且是绝对路径时）下的 `claudex`，再退到主目录下的缺省
位置。全部路径都在调用时求值，环境变量或主目录变化之后立即生效。
"""

import os
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import IO

CONFIG_DIR_ENV = "CLAUDEX_CONFIG_DIR"
DATA_DIR_ENV = "CLAUDEX_DATA_DIR"
STATE_DIR_ENV = "CLAUDEX_STATE_DIR"
CACHE_DIR_ENV = "CLAUDEX_CACHE_DIR"
GATEWAY_DIR_ENV = "CLAUDEX_GATEWAY_DIR"
BIN_DIR_ENV = "CLAUDEX_BIN_DIR"
ROOT_ENVS = (
    CONFIG_DIR_ENV,
    DATA_DIR_ENV,
    STATE_DIR_ENV,
    CACHE_DIR_ENV,
    GATEWAY_DIR_ENV,
    BIN_DIR_ENV,
)
PRIVATE_DIR_MODE = 0o700
GATEWAY_BINARY_NAME = "cli-proxy-api"


def _root(env: str, xdg: str | None, default: str) -> Path:
    """按“自己的变量、XDG 变量下的 claudex、主目录下的缺省”的次序取一个根。"""
    own = os.environ.get(env)
    if own:
        return Path(own).absolute()
    if xdg is not None:
        base = os.environ.get(xdg)
        if base and Path(base).is_absolute():
            return Path(base) / "claudex"
    return Path.home() / default


def config_dir() -> Path:
    """配置目录：`claudex.toml`、两份片段与 key 文件。"""
    return _root(CONFIG_DIR_ENV, "XDG_CONFIG_HOME", ".config/claudex")


def data_dir() -> Path:
    """数据目录：网关的 OAuth 凭据目录。"""
    return _root(DATA_DIR_ENV, "XDG_DATA_HOME", ".local/share/claudex")


def state_dir() -> Path:
    """状态目录：网关配置、进程记录、启动设置、额度缓存与各个视图目录。"""
    return _root(STATE_DIR_ENV, "XDG_STATE_HOME", ".local/state/claudex")


def cache_dir() -> Path:
    """缓存目录：模型定义与 OpenRouter 目录的缓存。"""
    return _root(CACHE_DIR_ENV, "XDG_CACHE_HOME", ".cache/claudex")


def gateway_versions_dir() -> Path:
    """网关的各个版本：每个版本一个子目录，其中是网关的二进制。"""
    return _root(GATEWAY_DIR_ENV, None, ".local/lib/cliproxyapi")


def bin_dir() -> Path:
    """网关链接所在的目录。"""
    return _root(BIN_DIR_ENV, None, ".local/bin")


def config_file() -> Path:
    """`claudex.toml`。"""
    return config_dir() / "claudex.toml"


def gateway_extra_file() -> Path:
    """可选的网关片段 `gateway.extra.yaml`。"""
    return config_dir() / "gateway.extra.yaml"


def claude_extra_file() -> Path:
    """可选的 Claude Code 片段 `claude.extra.json`。"""
    return config_dir() / "claude.extra.json"


def client_key_file() -> Path:
    """网关的下游 key。"""
    return config_dir() / "client.key"


def management_key_file() -> Path:
    """网关的管理密钥。"""
    return config_dir() / "management.key"


def keys_dir() -> Path:
    """通用来源的上游 key 所在的目录 `keys/`。"""
    return config_dir() / "keys"


def source_key_file(name: str) -> Path:
    """来源 `name` 的上游 key：`keys/<name>.key`。"""
    return keys_dir() / f"{name}.key"


def auth_dir() -> Path:
    """网关的 OAuth 凭据目录 `auth/`（数据目录下）。"""
    return data_dir() / "auth"


def views_root() -> Path:
    """各个视图目录的根 `claude-view/`（状态目录下）。"""
    return state_dir() / "claude-view"


def gateway_config_file() -> Path:
    """生成的网关配置 `gateway.yaml`。"""
    return state_dir() / "gateway.yaml"


def gateway_kv_file() -> Path:
    """网关的缓存库 `gateway-kv.db`（网关配置的 `server.kv-store.path`）。"""
    return state_dir() / "gateway-kv.db"


def gateway_digest_file() -> Path:
    """网关配置输入的摘要 `gateway.digest`，用于判定是否重写。"""
    return state_dir() / "gateway.digest"


def gateway_pid_file() -> Path:
    """网关的进程记录 `gateway-process.json`：进程号、端口与二进制的路径。"""
    return state_dir() / "gateway-process.json"


def gateway_lock_file() -> Path:
    """启动网关时持有的锁 `gateway.lock`。"""
    return state_dir() / "gateway.lock"


def gateway_boot_log() -> Path:
    """启动网关时网关进程的输出 `gateway-boot.log`。"""
    return state_dir() / "gateway-boot.log"


def sessions_dir() -> Path:
    """启动设置、记录文件与费用结算状态所在的目录 `sessions/`。"""
    return state_dir() / "sessions"


def quota_cache_file() -> Path:
    """额度与余额的缓存 `quota-cache.json`。"""
    return state_dir() / "quota-cache.json"


def quota_lock_file() -> Path:
    """额度刷新的锁 `quota-refresh.lock`。"""
    return state_dir() / "quota-refresh.lock"


def profiles_file() -> Path:
    """各 profile 记住的主模型 `profiles.json`。"""
    return state_dir() / "profiles.json"


def definitions_cache_file() -> Path:
    """网关模型定义的缓存 `model-definitions.json`。"""
    return cache_dir() / "model-definitions.json"


def openrouter_cache_file() -> Path:
    """OpenRouter 目录的缓存 `openrouter-models.json`。"""
    return cache_dir() / "openrouter-models.json"


def gateway_link() -> Path:
    """指向当前版本网关二进制的链接 `cli-proxy-api`。"""
    return bin_dir() / GATEWAY_BINARY_NAME


@contextmanager
def private_writer(path: Path) -> Generator[IO[str]]:
    """在目标目录创建 0600 的 UTF-8 临时文件，正常关闭后才原子替换目标。

    调用方负责准备目录、持锁，以及在退出前按需刷盘和回读。
    """
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            os.fchmod(stream.fileno(), 0o600)
            yield stream.file
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def ensure_private_dir(path: Path) -> Path:
    """按需建立目录并设为 0700，返回这个目录。

    参数
    ----------
    path : Path
        要建立的目录。

    返回
    ----------
    Path
        `path` 本身。

    说明
    ----------
    途中缺失的上级目录同样以 0700 建立；已经存在的上级目录不改动，`path` 本身
    已经存在时把权限收紧到 0700。用于状态与缓存目录及其下的子目录。
    """
    missing: list[Path] = []
    current = path
    while not current.exists():
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        directory.mkdir(mode=PRIVATE_DIR_MODE, exist_ok=True)
    path.chmod(PRIVATE_DIR_MODE)
    return path
