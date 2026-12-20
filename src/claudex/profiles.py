"""各 profile 记住的主模型：`profiles.json` 的读写、归属、清除与孤儿记录（设计 1.5）。

记录是状态目录里的一份 JSON，每个 profile 一条：记住的模型引用，以及记下时配置里
这个 profile 的 `main`。文件的形状是 `{"<profile>": {"model": "<引用>", "main":
"<引用>"}}`，以临时文件加改名写入，权限 0600。各视图共用状态目录的锁；同时处理
视图设置时先锁视图。离线归属只看配置（五个位置与 `menu`）与网关模型定义的缓存，
不访问网络：订阅来源的网关 id 就是上游 id，只有缓存里确实出现在其通道的 id 才算
这个来源的；`menu` 里的通用来源按自己的 `models` 带来模型，订阅来源按同一份缓存与
自己的 `models`、`exclude` 带来模型。
"""

import fcntl
import json
import os
from collections.abc import Collection, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from claudex import paths
from claudex.config import (
    GENERIC_TYPES,
    TIERS,
    Config,
    Profile,
    Source,
    excluded_by,
    gateway_id_for,
    parse_ref,
)
from claudex.output import ClaudexError, ConfigError, LaunchError, UsageError

# 网关模型定义的缓存里各订阅通道的 id，形状同 `lineup.cached_definition_ids`
type ChannelIds = Mapping[str, Collection[str]]


class RecordsError(LaunchError):
    """`profiles.json` 读不出：不能解析成 JSON，或者形状不正确。"""


@dataclass(frozen=True)
class Remembered:
    """一个 profile 记住的主模型。

    `model` 是记住的模型引用；`main` 是记下时配置里这个 profile 的 `main`，配置里
    的 `main` 后来改了，记录就作废。
    """

    model: str
    main: str


# -----------------------------------------------------------------------------
# 读写


def _bad(path: Path, problem: str) -> RecordsError:
    return RecordsError(
        f"{path} {problem}",
        "删除这个文件；这个文件只记录各 profile 记住的主模型，"
        "删除之后各 profile 从 main 开始",
    )


def read() -> dict[str, Remembered]:
    """读出全部记录；文件不存在时为空字典。

    异常
    ----------
    RecordsError
        文件不能解析成 JSON，或者形状不正确；消息写明文件的位置，fix 写明删去它的办法。
    """
    path = paths.profiles_file()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        loaded: object = json.loads(text)
    except json.JSONDecodeError:
        raise _bad(path, "不是合法的 JSON") from None
    if not isinstance(loaded, dict):
        raise _bad(path, "的顶层应当是一个对象")
    result: dict[str, Remembered] = {}
    for name, entry in cast("dict[str, object]", loaded).items():
        if not isinstance(entry, dict):
            raise _bad(path, f"里 {name!r} 的记录应当是一个对象")
        fields = cast("dict[str, object]", entry)
        model, main = fields.get("model"), fields.get("main")
        if not isinstance(model, str) or not isinstance(main, str):
            raise _bad(path, f"里 {name!r} 的记录缺少 model 或 main")
        try:
            parse_ref(model)
            parse_ref(main)
        except ConfigError:
            raise _bad(path, f"里 {name!r} 的记录不是模型引用") from None
        result[name] = Remembered(model, main)
    return result


def _write(records: dict[str, Remembered]) -> None:
    path = paths.profiles_file()
    if not records:
        path.unlink(missing_ok=True)
        return
    paths.ensure_private_dir(path.parent)
    content = {
        name: {"model": item.model, "main": item.main} for name, item in records.items()
    }
    text = json.dumps(content, indent=2, ensure_ascii=False) + "\n"
    with paths.private_writer(path) as stream:
        stream.write(text)


@contextmanager
def _locked() -> Generator[None]:
    """锁定共享目录，不锁定会被原子替换的记录文件。"""
    root = paths.ensure_private_dir(paths.profiles_file().parent)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


@contextmanager
def edit() -> Generator[dict[str, Remembered]]:
    """持共享锁读取记录，正常退出且有变化才写入。需要视图锁时先取得视图锁。"""
    with _locked():
        original = read()
        records = original.copy()
        yield records
        if records != original:
            _write(records)


def remember(name: str, ref: str, main: str) -> None:
    """记下 profile `name` 记住的主模型 `ref`，以及此刻配置里它的 `main`。"""
    with edit() as records:
        records[name] = Remembered(ref, main)


def forget(name: str | None) -> None:
    """删去一个 profile 的记录；`name` 为 None 时删去全部，包括损坏的文件。"""
    if name is None:
        with _locked():
            paths.profiles_file().unlink(missing_ok=True)
    else:
        with edit() as records:
            records.pop(name, None)


@contextmanager
def resetting(name: str | None, known: Collection[str]) -> Generator[Remembered | None]:
    """先更新共享记忆，清除视图保存失败时在同一把锁内恢复原文件。"""
    path = paths.profiles_file()
    with _locked():
        try:
            records = read() if name is not None else {}
            if name is not None and name not in known and name not in records:
                names = "、".join(dict.fromkeys([*known, *records]))
                raise UsageError(
                    f"配置和记忆中都没有名为 {name!r} 的 profile",
                    f"已有的 profile 与记录是 {names}",
                )
            removed = records.pop(name, None) if name is not None else None
            original = None
            if removed is not None or name is None:
                try:
                    original = path.read_bytes().decode("utf-8")
                except FileNotFoundError:
                    original = None
                if original is not None:
                    _write(records)
        except (OSError, UnicodeError) as error:
            raise RecordsError(
                "共享记忆未能重置，未改动视图保存", f"请检查 {path} 的权限和内容"
            ) from error
        try:
            yield removed
        except (OSError, ClaudexError) as error:
            if original is not None:
                try:
                    with paths.private_writer(path) as stream:
                        stream.write(original)
                except OSError as recovery:
                    raise RecordsError(
                        "视图保存未能清除，共享记忆已修改且恢复失败",
                        f"请检查 {path} 的写入权限和磁盘空间，核对保存的主模型后重试",
                    ) from recovery
            raise RecordsError(
                "视图保存未能清除，共享记忆已保持原状", "请检查视图设置和写入权限后重试"
            ) from error


def orphans(config: Config) -> list[str]:
    """记录里有、配置里已经没有的 profile，按记录的次序。"""
    return [name for name in read() if name not in config.profiles]


# -----------------------------------------------------------------------------
# 归属


def _offers(source: Source, upstream: str, channels: ChannelIds) -> bool:
    """来源是否带来这个上游 id（设计 1.5）。

    先过来源自己的选择（`models` 与 `exclude`）。通用来源与写了 `models` 的订阅
    来源，列出的 id 就算它提供，与清单按 `models` 原样列出同一口径；不写 `models`
    的订阅来源另须这个 id 出现在其通道的定义缓存里。
    """
    if excluded_by(source, upstream) is not None:
        return False
    if source.type in GENERIC_TYPES or source.models is not None:
        return True
    return upstream in channels.get(source.type, ())


def reset_includes(config: Config, name: str, saved: str, channels: ChannelIds) -> bool:
    """离线判定待吸收的保存是否只属于目标。缺少必要的订阅证据时不猜测。"""
    if name not in config.profiles or saved in TIERS:
        return False
    refs = refs_for(config, saved, channels)
    owners = {attribute(config, ref, channels) for ref in refs}
    uncertain: set[str] = set()
    for source in config.sources.values():
        ref = f"{source.name}/{saved}"
        if not missing_from_cache(config, ref, channels):
            continue
        # 未取得定义时，按选择范围判断哪些 profile 可能受影响，不假定该模型已登记。
        possible = [
            profile_name
            for profile_name, profile in config.profiles.items()
            if source.name in profile.menu or contains(config, profile, ref, channels)
        ]
        if len(possible) == 1:
            uncertain.add(possible[0])
    if name not in owners and name not in uncertain:
        return False
    if name in owners and len(refs) == 1 and not uncertain - {name}:
        return True
    raise RecordsError(
        f"无法离线确认已保存模型的归属，未重置 profile {name}",
        "请在网关运行时使用 claudex models 核对订阅模型与同名来源，再重试",
    )


def missing_from_cache(config: Config, ref: str, channels: ChannelIds) -> bool:
    """引用的来源是不写 `models` 的订阅来源、而定义缓存里没有这个 id。

    这时换不出引用、`menu` 的来源也不带来它，真实的原因是缓存还没有建立或者模型已经
    下线，提示要说出这一点（设计 1.5）。
    """
    source_name, upstream = parse_ref(ref)
    source = config.sources.get(source_name)
    if source is None or source.type in GENERIC_TYPES or source.models is not None:
        return False
    if excluded_by(source, upstream) is not None:
        return False
    return upstream not in channels.get(source.type, ())


def contains(config: Config, profile: Profile, ref: str, channels: ChannelIds) -> bool:
    """模型是否在 profile 的五个位置或 `menu` 里。

    五个位置与 `menu` 点名的引用直接比对；`menu` 里的来源名按 `_offers` 带来模型。
    """
    if ref == profile.main or ref in profile.tiers.values() or ref in profile.menu:
        return True
    source_name, upstream = parse_ref(ref)
    if source_name not in profile.menu:
        return False
    return _offers(config.sources[source_name], upstream, channels)


def holders(config: Config, ref: str, channels: ChannelIds) -> list[str]:
    """含有这个模型的 profile，按配置的次序。"""
    if parse_ref(ref)[0] not in config.sources:
        return []
    return [
        name
        for name, profile in config.profiles.items()
        if contains(config, profile, ref, channels)
    ]


def attribute(config: Config, ref: str, channels: ChannelIds) -> str | None:
    """恰好只有一个 profile 含有这个模型时返回它的名字，否则返回 None。"""
    found = holders(config, ref, channels)
    return found[0] if len(found) == 1 else None


def refs_for(config: Config, gateway_id: str, channels: ChannelIds) -> list[str]:
    """网关里的一个 id 对应配置里的哪些模型引用，不访问网络（设计 1.5）。

    优先列出前缀匹配的通用来源。订阅来源的完整 id 也可以带斜杠，仍须按配置
    与定义核对。这里列出的是候选，不能独自证明运行时归属。
    """
    prefix = gateway_id.partition("/")[0]
    source = config.sources.get(prefix)
    generic: list[str] = []
    if source is not None and source.type in GENERIC_TYPES:
        generic = [
            f"{source.name}/{upstream}"
            for upstream in source.models or ()
            if gateway_id_for(source, upstream) == gateway_id
        ]
    return generic + [
        f"{source.name}/{gateway_id}"
        for source in config.sources.values()
        if source.type not in GENERIC_TYPES and _offers(source, gateway_id, channels)
    ]
