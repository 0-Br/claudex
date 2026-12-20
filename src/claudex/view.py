"""使用者的 Claude 配置的定位，以及视图目录的同步（设计 §12）。

claudex 的会话以 `CLAUDE_CONFIG_DIR` 指向视图目录。用户设置取主设置底稿叠加视图
一侧的改动，其余普通条目以链接共享。独立登录文件和两侧各自维护的运行文件不并入
主配置。并入普通条目不覆盖已有的内容；主设置任何时候都不写。

同步在视图目录的一把文件锁之下进行：并入不是链接的条目，建立、改正与删去链接，
算出设置的差异与冲突，先写 `settings.json`，再写 `settings.synced.json`。设置的三步
算法（`diff`、`reconcile`、`apply`）是不碰文件的纯函数。会话保存的 `model` 不保留，
启动时先经 `pending_save` 在同一把锁之下读出并处理；按模型保存的
`modelSettings` 按条目保留（设计 1.5）。
"""

import copy
import errno
import fcntl
import hashlib
import json
import os
import time
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from claudex import paths
from claudex.output import LaunchError

type ChangeKind = Literal["set", "delete", "add_items", "remove_items", "replace"]
type StrandedReason = Literal[
    "file_exists", "dir_conflict", "cross_device", "link_failed"
]
type Document = dict[str, object]
type _FileKind = Literal["private", "shared", "foreign", "missing"]

MAIN_DIR_ENV = "CLAUDEX_MAIN_CLAUDE_DIR"
MAIN_JSON_ENV = "CLAUDEX_MAIN_CLAUDE_JSON"
CLAUDE_CONFIG_ENV = "CLAUDE_CONFIG_DIR"
VIEW_LOCK_TIMEOUT = 10.0
POLL_SECONDS = 0.05
SETTINGS_NAME = "settings.json"
SYNCED_NAME = "settings.synced.json"
CLAUDE_JSON_NAME = ".claude.json"
SETTINGS_FILE_MODE = 0o600
# 视图目录里由 claudex 自己写的两个文件
OWN_FILES: tuple[str, ...] = (SETTINGS_NAME, SYNCED_NAME)
CREDENTIALS_NAME = ".credentials.json"
_RUNTIME_FILES = (".last-update-result.json", "mcp-needs-auth-cache.json")
_SPECIAL_FILES = (CREDENTIALS_NAME, *_RUNTIME_FILES)
# 主设置的底稿去掉的键（另有 env 里以 ANTHROPIC_ 开头的变量）
DROPPED_KEYS: tuple[str, ...] = (
    "model",
    "availableModels",
    "modelOverrides",
    "modelPicker",
    "apiKeyHelper",
)
# 模型一类的键：不计入 claudex 一侧的差异（另有 env 里以 ANTHROPIC_ 开头的变量）
MODEL_KEYS: tuple[str, ...] = (
    "model",
    "effortLevel",
    *DROPPED_KEYS[1:],
)
# 按条目求差异的顶层键：整块的新增与删去拆成逐个条目，冲突只在同一个条目上判断
ENTRY_KEYS: tuple[str, ...] = ("modelSettings",)
# 一个条目的键路径长度：顶层键加条目名
_ENTRY_DEPTH = 2
DROPPED_ENV_PREFIX = "ANTHROPIC_"
_LIST_KINDS = ("add_items", "remove_items")


@dataclass(frozen=True)
class Change:
    """设置里的一处改动。

    `path` 是键的路径；`kind` 是改动的种类；`value` 对 `set` 与 `replace` 是新的取值，
    对 `add_items` 与 `remove_items` 是元素的元组，对 `delete` 是 None。
    """

    path: tuple[str, ...]
    kind: ChangeKind
    value: object


@dataclass(frozen=True)
class Stranded:
    """视图目录里没能并入主配置的一个顶层条目与原因。"""

    name: str
    reason: StrandedReason


@dataclass(frozen=True)
class SyncReport:
    """一次同步的结果。

    `linked` 是新建与改正的链接；`removed` 是删去的链接；`merged` 是并入主配置的
    条目；`stranded` 是没能并入的条目；`dropped` 是因冲突丢弃的 claudex 一侧改动的
    键路径；`reset` 为真表示两份设置没能比较、照主设置重写。
    """

    linked: tuple[str, ...]
    removed: tuple[str, ...]
    merged: tuple[str, ...]
    stranded: tuple[Stranded, ...]
    dropped: tuple[tuple[str, ...], ...]
    reset: bool


@dataclass(frozen=True)
class ViewState:
    """视图目录的现状（只读取得）。

    `broken` 是缺失或指错的链接，`pending` 是下次正常启动时可以并入的真实条目；
    `stranded` 是不能并入主配置的条目；`changes` 是 claudex 一侧的设置
    相对上一次底稿的差异。`independent_login` 只说明视图里的登录文件是独立条目；
    `shared_runtime` 和 `foreign_runtime` 分别列出仍指向主配置及指向其他位置的运行文件。
    """

    broken: tuple[str, ...]
    stranded: tuple[Stranded, ...]
    changes: tuple[Change, ...]
    independent_login: bool = False
    shared_runtime: tuple[str, ...] = ()
    foreign_runtime: tuple[str, ...] = ()
    pending: tuple[str, ...] = ()


# -----------------------------------------------------------------------------
# 位置


def main_claude_dir() -> Path:
    """使用者的 Claude 配置目录。

    次序：`CLAUDEX_MAIN_CLAUDE_DIR`（claudex 会话里由启动设置写下）、
    `CLAUDE_CONFIG_DIR`、`~/.claude`。
    """
    for env in (MAIN_DIR_ENV, CLAUDE_CONFIG_ENV):
        value = os.environ.get(env)
        if value:
            return Path(value)
    return Path.home() / ".claude"


def main_claude_json() -> Path:
    """与主配置目录配套的 `.claude.json`。

    次序：`CLAUDEX_MAIN_CLAUDE_JSON`；设置了 `CLAUDE_CONFIG_DIR` 时是这个目录之内的
    `.claude.json`；否则是主目录下的 `.claude.json`。
    """
    value = os.environ.get(MAIN_JSON_ENV)
    if value:
        return Path(value)
    config_dir = os.environ.get(CLAUDE_CONFIG_ENV)
    if config_dir:
        return Path(config_dir) / CLAUDE_JSON_NAME
    return Path.home() / CLAUDE_JSON_NAME


def _parse_settings(path: Path) -> Document:
    """读取一份用户设置：不存在或只有空白时为空的设置，有内容而不是对象时抛错。"""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    if not text.strip():
        return {}
    try:
        loaded: object = json.loads(text)
    except json.JSONDecodeError:
        loaded = None
    if not isinstance(loaded, dict):
        raise LaunchError(
            f"Claude Code 的用户设置 {path} 有内容，但无法解析为 JSON 对象",
            "改正这个文件之后再启动；按空的设置启动会使会话缺少权限规则与 hook，"
            "因此 claudex 不启动",
        )
    return cast("Document", loaded)


def main_settings() -> Document:
    """主设置的内容。

    文件不存在或是空文件时为空字典，有内容而不能解析成对象时抛 `LaunchError`。
    """
    return _parse_settings(main_claude_dir() / SETTINGS_NAME)


def view_dir() -> Path:
    """当前主配置的视图目录：`claude-view/` 下以两者解析之后的路径的摘要命名。"""
    key = f"{main_claude_dir().resolve()}\n{main_claude_json().resolve()}"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    return paths.views_root() / digest


# -----------------------------------------------------------------------------
# 设置的三步算法（纯函数）


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def _unique(items: Sequence[object]) -> list[object]:
    seen: set[str] = set()
    result: list[object] = []
    for item in items:
        key = _canonical(item)
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result


def _diff_into(
    base: object, other: object, path: tuple[str, ...], out: list[Change]
) -> None:
    if isinstance(base, dict) and isinstance(other, dict):
        before = cast("Document", base)
        after = cast("Document", other)
        out.extend(
            Change((*path, key), "delete", None) for key in before if key not in after
        )
        for key, value in after.items():
            if key not in before:
                out.append(Change((*path, key), "set", value))
            else:
                _diff_into(before[key], value, (*path, key), out)
        return
    if isinstance(base, list) and isinstance(other, list):
        old = {_canonical(item) for item in cast("list[object]", base)}
        new = {_canonical(item) for item in cast("list[object]", other)}
        added = [
            i for i in _unique(cast("list[object]", other)) if _canonical(i) not in old
        ]
        removed = [
            i for i in _unique(cast("list[object]", base)) if _canonical(i) not in new
        ]
        if added:
            out.append(Change(path, "add_items", tuple(added)))
        if removed:
            out.append(Change(path, "remove_items", tuple(removed)))
        return
    if _canonical(base) != _canonical(other):
        out.append(Change(path, "replace", other))


def diff(base: Document, other: Document) -> tuple[Change, ...]:
    """从 `base` 到 `other` 的改动。

    两边都是映射时逐键比较：新增的键记为 `set`，删去的记为 `delete`；两边都是列表
    时按元素比较，元素以内容判等、相同的只算一个，记为 `add_items` 与
    `remove_items`；其余情形取值不同时记为 `replace`。`ENTRY_KEYS` 里的顶层键在
    两边都是映射或者缺失时按条目比较，缺失当作空的映射，所以整块的新增与删去记为
    逐个条目的 `set` 与 `delete`。
    """
    out: list[Change] = []
    entry_keys = [
        key
        for key in ENTRY_KEYS
        if isinstance(base.get(key, {}), dict) and isinstance(other.get(key, {}), dict)
    ]
    plain_base = {k: v for k, v in base.items() if k not in entry_keys}
    plain_other = {k: v for k, v in other.items() if k not in entry_keys}
    _diff_into(plain_base, plain_other, (), out)
    for key in entry_keys:
        _diff_into(base.get(key, {}), other.get(key, {}), (key,), out)
    return tuple(out)


def _is_prefix(short: tuple[str, ...], long: tuple[str, ...]) -> bool:
    return len(short) < len(long) and long[: len(short)] == short


def _conflicts(mine: Change, theirs: Change) -> bool:
    if _is_prefix(mine.path, theirs.path) or _is_prefix(theirs.path, mine.path):
        return True
    if mine.path != theirs.path:
        return False
    if mine.kind in _LIST_KINDS and theirs.kind in _LIST_KINDS:
        if mine.kind == theirs.kind:
            return False
        mine_items = {_canonical(i) for i in cast("tuple[object, ...]", mine.value)}
        their_items = {_canonical(i) for i in cast("tuple[object, ...]", theirs.value)}
        return bool(mine_items & their_items)
    return (mine.kind, _canonical(mine.value)) != (
        theirs.kind,
        _canonical(theirs.value),
    )


def reconcile(
    mine: Sequence[Change], theirs: Sequence[Change]
) -> tuple[tuple[Change, ...], tuple[Change, ...]]:
    """处理两边的冲突，以主设置为准。

    参数
    ----------
    mine : Sequence[Change]
        claudex 一侧的改动。
    theirs : Sequence[Change]
        主设置自己的改动。

    返回
    ----------
    tuple[tuple[Change, ...], tuple[Change, ...]]
        留下的改动与因冲突丢弃的改动。同一个位置两边改成不同的结果，或者一边的
        位置在另一边的位置之内，都算冲突；列表里两边各自新增或删去的元素，只在
        一边加、另一边删同一个元素时算冲突；两边改成相同的结果不算冲突。
    """
    kept: list[Change] = []
    dropped: list[Change] = []
    for change in mine:
        if any(_conflicts(change, other) for other in theirs):
            dropped.append(change)
        else:
            kept.append(change)
    return tuple(kept), tuple(dropped)


def _apply_one(document: Document, change: Change) -> bool:
    """把一处改动套到 `document` 上；上一级不存在或类型不符时返回 False。

    `ENTRY_KEYS` 里的顶层键缺失时，写入其中一个条目会先建立这个键。
    """
    if (
        len(change.path) == _ENTRY_DEPTH
        and change.path[0] in ENTRY_KEYS
        and change.kind in ("set", "replace")
        and change.path[0] not in document
    ):
        document[change.path[0]] = {}
    parent: object = document
    for key in change.path[:-1]:
        if not isinstance(parent, dict) or key not in parent:
            return False
        parent = cast("Document", parent)[key]
    if not isinstance(parent, dict):
        return False
    container = cast("Document", parent)
    key = change.path[-1]
    if change.kind in ("set", "replace"):
        container[key] = copy.deepcopy(change.value)
        return True
    if change.kind == "delete":
        container.pop(key, None)
        return True
    target = container.get(key)
    if not isinstance(target, list):
        return False
    items = cast("list[object]", target)
    values = cast("tuple[object, ...]", change.value)
    if change.kind == "add_items":
        present = {_canonical(item) for item in items}
        for value in values:
            if _canonical(value) not in present:
                items.append(copy.deepcopy(value))
                present.add(_canonical(value))
        return True
    removed = {_canonical(value) for value in values}
    items[:] = [item for item in items if _canonical(item) not in removed]
    return True


def _apply_all(
    base: Document, changes: Sequence[Change]
) -> tuple[Document, list[Change]]:
    document = copy.deepcopy(base)
    failed = [change for change in changes if not _apply_one(document, change)]
    return document, failed


def apply(base: Document, changes: Sequence[Change]) -> Document:
    """把改动套到 `base` 的副本上，返回结果；`base` 不变。

    新增与改动的键写入，删去的键去掉，列表里新增的元素追加在末尾、已经有的不重复
    追加，删去的元素去掉，被替换的取值整个换上。上一级已经不存在或者类型不符的改动
    跳过。
    """
    document, _failed = _apply_all(base, changes)
    return document


def _strip_dropped(document: Document) -> Document:
    """主设置的底稿：去掉 `DROPPED_KEYS` 与 env 里以 ANTHROPIC_ 开头的变量。"""
    return _strip(document, DROPPED_KEYS)


def _strip_model(document: Document) -> Document:
    """去掉模型一类的键，用于求 claudex 一侧的差异。"""
    return _strip(document, MODEL_KEYS)


def _strip(document: Document, keys: tuple[str, ...]) -> Document:
    result = {k: copy.deepcopy(v) for k, v in document.items() if k not in keys}
    env = result.get("env")
    if isinstance(env, dict):
        result["env"] = {
            k: v
            for k, v in cast("Document", env).items()
            if not k.startswith(DROPPED_ENV_PREFIX)
        }
    return result


# -----------------------------------------------------------------------------
# 并入不是链接的条目


def _reason(error: OSError, default: StrandedReason) -> StrandedReason:
    if error.errno == errno.EXDEV:
        return "cross_device"
    if error.errno == errno.EEXIST:
        return "file_exists" if default != "dir_conflict" else default
    return default


def _dir_mergeable(source: Path, target: Path) -> bool:
    """只读地核对目录 `source` 能否逐层并入已经存在的目录 `target`。"""
    if target.is_symlink() or not target.is_dir():
        return False
    for item in source.iterdir():
        if item.is_symlink():
            return False
        counterpart = target / item.name
        if not os.path.lexists(counterpart):
            continue
        if counterpart.is_symlink():
            return False
        if not (item.is_dir() and counterpart.is_dir()):
            return False
        if not _dir_mergeable(item, counterpart):
            return False
    return True


def _move_file(source: Path, target: Path) -> None:
    """以硬链接加删去原处搬入一个文件；目标已经存在时失败，不覆盖。"""
    os.link(source, target, follow_symlinks=False)
    source.unlink()


def _merge_dir_into(source: Path, target: Path) -> None:
    """把目录 `source` 逐层并入已经存在的目录 `target`，并空之后删去 `source`。"""
    for item in sorted(source.iterdir()):
        counterpart = target / item.name
        if item.is_dir() and not item.is_symlink():
            if os.path.lexists(counterpart):
                _merge_dir_into(item, counterpart)
            else:
                item.rename(counterpart)
        else:
            _move_file(item, counterpart)
    source.rmdir()


def _merge_entry(entry: Path, target: Path) -> StrandedReason | None:
    """把视图目录里一个不是链接的顶层条目并入主配置；返回没能并入的原因。"""
    if entry.is_dir():
        try:
            if not os.path.lexists(target):
                entry.rename(target)
                return None
            if not _dir_mergeable(entry, target):
                return "dir_conflict"
            _merge_dir_into(entry, target)
        except OSError as error:
            return _reason(error, "dir_conflict")
        return None
    if os.path.lexists(target):
        return "file_exists"
    try:
        _move_file(entry, target)
    except OSError as error:
        return _reason(error, "file_exists")
    return None


def _merge_target(name: str, main: Path, companion: Path) -> Path:
    """视图目录里名为 `name` 的条目在主配置里的对应位置。"""
    return companion if name == CLAUDE_JSON_NAME else main / name


# -----------------------------------------------------------------------------
# 链接


def _file_kind(path: Path, main: Path) -> _FileKind:
    """只比较链接所指的目录与文件名，不读取特殊文件的内容。"""
    if not path.is_symlink():
        return "private" if os.path.lexists(path) else "missing"
    try:
        target = path.parent / path.readlink()
        if target.name == path.name and target.parent.resolve(strict=True) == main:
            return "shared"
    except (OSError, RuntimeError):
        # 无法确认的链接保留原状，尤其不能当成应解除的旧共享链接。
        return "foreign"
    return "foreign"


def _special_kinds(view: Path, main: Path) -> dict[str, _FileKind]:
    """同步、检查和修复共用的特殊文件分类。"""
    return {name: _file_kind(view / name, main) for name in _SPECIAL_FILES}


def _desired_links(
    main: Path, companion: Path, special: dict[str, _FileKind]
) -> dict[str, Path]:
    """列出需要通用链接管理的条目；已共享或独立的登录文件不重建。"""
    companion_inside = companion.parent.resolve() == main
    desired: dict[str, Path] = {}
    for item in main.iterdir():
        name = item.name
        if name in OWN_FILES or name in _RUNTIME_FILES:
            continue
        if name == CREDENTIALS_NAME and special[name] in ("private", "shared"):
            continue
        if name == CLAUDE_JSON_NAME and not companion_inside:
            continue
        desired[name] = main / name
    if not companion_inside and os.path.lexists(companion):
        desired[CLAUDE_JSON_NAME] = companion.resolve()
    return desired


def _link_status(path: Path, target: Path) -> Literal["ok", "wrong", "missing", "real"]:
    if path.is_symlink():
        return "ok" if path.readlink() == target else "wrong"
    if os.path.lexists(path):
        return "real"
    return "missing"


def _fix_links(
    view: Path, desired: dict[str, Path], *, remove_stale: bool
) -> tuple[list[str], list[str], list[Stranded]]:
    """建立与改正链接，按需删去多余的链接；返回新建与改正的、删去的与失败的。"""
    linked: list[str] = []
    removed: list[str] = []
    failed: list[Stranded] = []
    for name, target in sorted(desired.items()):
        path = view / name
        status = _link_status(path, target)
        if status in ("ok", "real"):
            continue
        if status == "wrong":
            path.unlink()
        try:
            path.symlink_to(target)
        except OSError:
            failed.append(Stranded(name, "link_failed"))
            continue
        linked.append(name)
    if remove_stale:
        for item in sorted(view.iterdir()):
            if (
                item.is_symlink()
                and item.name not in desired
                and item.name not in _SPECIAL_FILES
            ):
                item.unlink()
                removed.append(item.name)
    return linked, removed, failed


# -----------------------------------------------------------------------------
# 设置的写出


def _write_if_changed(path: Path, document: Document) -> None:
    """内容与现有的不同时，以同目录的临时文件加改名写入，权限 0600。"""
    text = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
    if path.is_file() and not path.is_symlink():
        try:
            if path.read_text(encoding="utf-8") == text:
                return
        except OSError:
            pass
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, SETTINGS_FILE_MODE
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), SETTINGS_FILE_MODE)
            stream.write(text)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _read_optional(path: Path) -> Document | Literal[False] | None:
    """读取视图目录里的一份设置：不存在为 None，不能解析成对象为 False。"""
    try:
        loaded: object = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False if path.is_symlink() else None
    except (OSError, ValueError):
        return False
    return cast("Document", loaded) if isinstance(loaded, dict) else False


def _claudex_changes(view: Path) -> tuple[tuple[Change, ...], bool]:
    """claudex 一侧的改动，以及两份设置是否没能比较。"""
    current = _read_optional(view / SETTINGS_NAME)
    if current is None:
        return (), False
    synced = _read_optional(view / SYNCED_NAME)
    if current is False or synced is None or synced is False:
        return (), True
    return diff(_strip_model(synced), _strip_model(current)), False


def _sync_settings(
    view: Path, base: Document
) -> tuple[tuple[tuple[str, ...], ...], bool]:
    """按三步算法写出视图目录的两份设置；返回丢弃的键路径与是否照主设置重写。"""
    mine, reset = _claudex_changes(view)
    synced = _read_optional(view / SYNCED_NAME)
    previous = synced if isinstance(synced, dict) else base
    theirs = diff(previous, base)
    kept, dropped = reconcile(mine, theirs)
    document, failed = _apply_all(base, kept)
    _write_if_changed(view / SETTINGS_NAME, document)
    _write_if_changed(view / SYNCED_NAME, base)
    return tuple(change.path for change in (*dropped, *failed)), reset


# -----------------------------------------------------------------------------
# 入口


def _check_locations() -> tuple[Path, Path]:
    """核对主配置目录存在，并且与视图目录的根互不重合、互不包含。"""
    main = main_claude_dir()
    if not main.is_dir():
        raise LaunchError(
            f"您的 Claude 配置目录 {main} 不存在",
            "先运行一次 claude 以建立 Claude 配置目录，或者核对 CLAUDE_CONFIG_DIR",
        )
    resolved = main.resolve()
    root = paths.views_root().resolve()
    if (
        resolved == root
        or root.is_relative_to(resolved)
        or resolved.is_relative_to(root)
    ):
        raise LaunchError(
            f"您的 Claude 配置目录 {resolved} 与视图目录的根 {root} 重合或者互相包含",
            "改用另一个 CLAUDE_CONFIG_DIR，或者以 CLAUDEX_STATE_DIR 将状态目录移到别处",
        )
    return resolved, main_claude_json()


@contextmanager
def _locked(view: Path, timeout: float) -> Generator[None]:
    root = paths.ensure_private_dir(paths.views_root())
    lock_file = root / f"{view.name}.lock"
    with lock_file.open("a") as stream:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LaunchError(
                        f"等待视图目录的锁 {lock_file} 超过 {timeout:g} 秒，仍未取得",
                        "另一个 claudex 正在同步视图目录，请稍后重试",
                    ) from None
                time.sleep(POLL_SECONDS)
        try:
            yield
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def sync(
    *,
    lock_timeout: float = VIEW_LOCK_TIMEOUT,
    before_rewrite: Callable[[str | None], None] | None = None,
) -> SyncReport:
    """同步当前主配置的视图目录。

    `before_rewrite` 在锁之内、重写用户设置之前被调用一次，收到此刻视图用户设置里
    还没有读出的 `model`（没有时为 None）；启动以它记下读出之后、同步之前另一场
    会话的保存，使这个保存不因重写而丢失（设计 1.5）。

    异常
    ----------
    LaunchError
        主配置目录不存在、与视图目录的根重合或互相包含、主设置有内容而不能解析成
        对象、等锁超时。
    """
    main, companion = _check_locations()
    base = _strip_dropped(main_settings())
    view = view_dir()
    with _locked(view, lock_timeout):
        paths.ensure_private_dir(view)
        merged: list[str] = []
        stranded: list[Stranded] = []
        for entry in sorted(view.iterdir()):
            if entry.is_symlink() or entry.name in (*OWN_FILES, *_SPECIAL_FILES):
                continue
            reason = _merge_entry(entry, _merge_target(entry.name, main, companion))
            if reason is None:
                merged.append(entry.name)
            else:
                stranded.append(Stranded(entry.name, reason))
        special = _special_kinds(view, main)
        linked, removed, failed = _fix_links(
            view, _desired_links(main, companion, special), remove_stale=True
        )
        for name in _RUNTIME_FILES:
            path = view / name
            if special[name] == "shared" and _file_kind(path, main) == "shared":
                path.unlink(missing_ok=True)
                removed.append(name)
        if before_rewrite is not None:
            before_rewrite(_pending_in(view).model)
        dropped, reset = _sync_settings(view, base)
    return SyncReport(
        linked=tuple(linked),
        removed=tuple(removed),
        merged=tuple(merged),
        stranded=(*stranded, *failed),
        dropped=dropped,
        reset=reset,
    )


def inspect() -> ViewState:
    """视图目录的现状；只读，不改动任何文件。"""
    main, companion = _check_locations()
    view = view_dir()
    special = _special_kinds(view, main)
    desired = _desired_links(main, companion, special)
    broken: list[str] = []
    pending: list[str] = []
    stranded: list[Stranded] = []
    for name, target in sorted(desired.items()):
        if _link_status(view / name, target) in ("missing", "wrong"):
            broken.append(name)
    if view.is_dir():
        for entry in sorted(view.iterdir()):
            if entry.is_symlink() or entry.name in (*OWN_FILES, *_SPECIAL_FILES):
                continue
            target = _merge_target(entry.name, main, companion)
            if entry.is_dir():
                blocked = os.path.lexists(target) and not _dir_mergeable(entry, target)
                reason: StrandedReason = "dir_conflict"
            else:
                blocked = os.path.lexists(target)
                reason = "file_exists"
            if not blocked and entry.stat().st_dev != main.stat().st_dev:
                blocked, reason = True, "cross_device"
            if blocked:
                stranded.append(Stranded(entry.name, reason))
            else:
                pending.append(entry.name)
    changes, _reset = _claudex_changes(view) if view.is_dir() else ((), False)
    return ViewState(
        tuple(broken),
        tuple(stranded),
        changes,
        pending=tuple(pending),
        independent_login=special[CREDENTIALS_NAME] == "private",
        shared_runtime=tuple(
            name for name in _RUNTIME_FILES if special[name] == "shared"
        ),
        foreign_runtime=tuple(
            name for name in _RUNTIME_FILES if special[name] == "foreign"
        ),
    )


def _pending_in(view: Path) -> "PendingSave":
    """区分缺失、有效的保存和无法核实的设置。"""
    document = _read_optional(view / SETTINGS_NAME)
    if not isinstance(document, dict) or "model" not in document:
        return PendingSave(None, view, readable=document is not False)
    value = document["model"]
    if isinstance(value, str) and value:
        return PendingSave(value, view)
    return PendingSave(None, view, readable=False)


def saved_effort(gateway_id: str) -> str | None:
    """视图用户设置里为这个网关模型保存过的推理强度（`modelSettings.<id>.effortLevel`）。

    只读，不取锁；没有保存、视图用户设置不存在或者不能解析时为 None。
    """
    document = _read_optional(view_dir() / SETTINGS_NAME)
    if not isinstance(document, dict):
        return None
    block = document.get("modelSettings")
    if not isinstance(block, dict):
        return None
    entry = cast("Document", block).get(gateway_id)
    if not isinstance(entry, dict):
        return None
    level = cast("Document", entry).get("effortLevel")
    return level if isinstance(level, str) and level else None


@dataclass
class PendingSave:
    """视图用户设置里会话保存、还没有读出的 `model`（设计 1.5）。

    `readable` 为真且 `model` 为 None 表示没有保存；为假时无法核实。
    `view` 是视图目录，不存在时为 None。只在持有视图锁时使用。
    """

    model: str | None
    view: Path | None
    readable: bool = True

    def drop(self) -> None:
        """从视图用户设置里去掉这个保存，其余的键不动；没有保存时什么都不做。

        只在视图里的值仍等于读出的值时删去：仍在运行的会话不受 claudex 的锁约束，
        读出之后它又保存的别的模型是一次新保存，留给下一次启动读出。
        """
        if self.model is None or self.view is None:
            return
        path = self.view / SETTINGS_NAME
        document = _read_optional(path)
        if not isinstance(document, dict) or document.get("model") != self.model:
            return
        del document["model"]
        _write_if_changed(path, document)
        self.model = None


@contextmanager
def pending_save(
    *, lock_timeout: float = VIEW_LOCK_TIMEOUT, create_lock: bool = True
) -> Generator[PendingSave]:
    """在视图目录的锁之下给出会话保存、还没有读出的 `model`。

    会话里 `/model` 回车保存的选择写在视图用户设置里；随后的 `sync` 按底稿重写
    用户设置、不带 `model`。本锁只保护当前视图，跨视图的记录另由共享目录锁保护。
    视图目录或用户设置不存在时没有保存；设置无法读取或 `model` 无效时，
    `readable` 为假，调用方不能据此认定没有保存。

    参数
    ----------
    lock_timeout : float
        等锁的时限，秒。
    create_lock : bool
        为假时，视图目录不存在就不取锁，也不建立任何目录与锁文件（启动开头只读出
        的一方用）；为真时总是取锁（要写记录的一方用）。

    异常
    ----------
    LaunchError
        等锁超时。
    """
    view = view_dir()
    if not view.is_dir() and not create_lock:
        yield PendingSave(None, None)
        return
    with _locked(view, lock_timeout):
        if not view.is_dir():
            yield PendingSave(None, None)
            return
        yield _pending_in(view)


def repair(*, lock_timeout: float = VIEW_LOCK_TIMEOUT) -> tuple[str, ...]:
    """在视图目录的锁之下重建缺失或指错的链接，返回重建的名字。

    不并入不是链接的条目，不删去多余的链接，不碰两份设置。
    """
    main, companion = _check_locations()
    view = view_dir()
    with _locked(view, lock_timeout):
        paths.ensure_private_dir(view)
        special = _special_kinds(view, main)
        linked, _removed, _failed = _fix_links(
            view, _desired_links(main, companion, special), remove_stale=False
        )
    return tuple(linked)
