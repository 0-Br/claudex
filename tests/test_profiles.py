"""`claudex.profiles`：各 profile 记住的主模型（设计 1.5）。"""

import fcntl
import json
import stat
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from claudex import config, paths, profiles, view
from claudex.config import Config
from claudex.output import LaunchError

type WriteConfig = Callable[[str], Path]

CONFIG = """
default_profile = "a"

[sources.sub]
type = "codex"
exclude = ["model-x-*"]

[sources.or]
type = "openrouter"
models = ["vendor/model-c", "vendor/model-d"]

[profiles.a]
main = "sub/model-a"
fable = "sub/model-a"
opus = "sub/model-b"
sonnet = "sub/model-b"
haiku = "or/vendor/model-c"
menu = ["or"]

[profiles.b]
main = "sub/model-b"
fable = "sub/model-b"
opus = "sub/model-b"
sonnet = "sub/model-b"
haiku = "sub/model-b"
menu = ["sub/model-e"]

[profiles.c]
main = "sub/model-b"
fable = "sub/model-b"
opus = "sub/model-b"
sonnet = "sub/model-b"
haiku = "sub/model-b"
menu = ["sub"]
"""


@pytest.fixture
def cfg(write_config: WriteConfig) -> Config:
    return config.load_config(write_config(CONFIG))


# --------------------------------------------------------------------------
# 记录的读写


def test_read_without_file_is_empty() -> None:
    assert profiles.read() == {}
    assert not paths.profiles_file().exists()


def test_remember_round_trip_and_mode() -> None:
    profiles.remember("a", "sub/model-b", "sub/model-a")
    path = paths.profiles_file()
    assert path.parent == paths.state_dir()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert profiles.read() == {"a": profiles.Remembered("sub/model-b", "sub/model-a")}


def test_different_views_preserve_both_profiles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_read = threading.Event()
    second_attempt = threading.Event()
    read = profiles.read
    lock = fcntl.flock

    def interleave() -> dict[str, profiles.Remembered]:
        records = read()
        if not first_read.is_set():
            first_read.set()
            assert second_attempt.wait(5)
        return records

    def observe(fd: int, operation: int) -> None:
        if first_read.is_set() and operation == fcntl.LOCK_EX:
            with pytest.raises(BlockingIOError):
                lock(fd, operation | fcntl.LOCK_NB)
            second_attempt.set()
        lock(fd, operation)

    def remember(name: str) -> None:
        with view._locked(paths.views_root() / name, 2):
            profiles.remember(name, f"sub/model-{name}", "sub/model-a")
        # 没有共享锁时，第二次写入会先完成，随后被第一份旧快照覆盖。
        second_attempt.set()

    monkeypatch.setattr(profiles, "read", interleave)
    monkeypatch.setattr(fcntl, "flock", observe)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(remember, "a")
        assert first_read.wait(5)
        second = pool.submit(remember, "b")
        first.result(timeout=5)
        second.result(timeout=5)
    assert set(read()) == {"a", "b"}


def test_remember_replaces_only_that_profile() -> None:
    profiles.remember("a", "sub/model-b", "sub/model-a")
    profiles.remember("b", "sub/model-e", "sub/model-b")
    profiles.remember("a", "or/vendor/model-d", "sub/model-a")
    assert profiles.read() == {
        "a": profiles.Remembered("or/vendor/model-d", "sub/model-a"),
        "b": profiles.Remembered("sub/model-e", "sub/model-b"),
    }


def test_forget_one_and_all() -> None:
    profiles.remember("a", "sub/model-b", "sub/model-a")
    profiles.remember("b", "sub/model-e", "sub/model-b")
    profiles.forget("a")
    assert set(profiles.read()) == {"b"}
    profiles.forget("nope")
    assert set(profiles.read()) == {"b"}
    profiles.forget(None)
    assert profiles.read() == {}
    assert not paths.profiles_file().exists()


@pytest.mark.parametrize(
    "text",
    [
        "{bad",
        "[]",
        '{"a": "sub/model-b"}',
        '{"a": {"model": "sub/model-b"}}',
        '{"a": {"model": 1, "main": "sub/model-a"}}',
        '{"a": {"model": "model-b", "main": "sub/model-a"}}',
    ],
)
def test_read_bad_file(text: str) -> None:
    path = paths.ensure_private_dir(paths.state_dir()) / "profiles.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(LaunchError) as caught:
        profiles.read()
    assert str(path) in caught.value.message
    assert "删除" in (caught.value.fix or "")


def test_file_shape() -> None:
    profiles.remember("a", "sub/model-b", "sub/model-a")
    stored = json.loads(paths.profiles_file().read_text(encoding="utf-8"))
    assert stored == {"a": {"model": "sub/model-b", "main": "sub/model-a"}}


# --------------------------------------------------------------------------
# 归属


# 网关模型定义的缓存里各订阅通道有哪些 id（与 lineup.cached_definition_ids 同形）
CHANNELS = {"codex": frozenset({"model-a", "model-b", "model-e", "model-x-1"})}


@pytest.mark.parametrize(
    ("ref", "holders"),
    [
        ("or/vendor/model-c", ["a"]),  # a 的 haiku 级别
        ("sub/model-a", ["a", "c"]),  # a 的位置上；c 的 menu 含来源 sub
        ("or/vendor/model-d", ["a"]),  # 经 a 的 menu 里的来源名
        ("sub/model-e", ["b", "c"]),  # b 的 menu 点名，c 的 menu 含来源 sub
        ("sub/model-b", ["a", "b", "c"]),
        ("sub/model-x-1", []),  # sub 的 exclude 排除了它，c 的 menu 不带来它
        ("sub/model-q", []),  # 不在 codex 通道的定义里，c 的 menu 不带来它
        ("or/vendor/model-z", []),
    ],
)
def test_holders(cfg: Config, ref: str, holders: list[str]) -> None:
    assert profiles.holders(cfg, ref, CHANNELS) == holders


def test_menu_subscription_source_without_cache(cfg: Config) -> None:
    """没有定义的缓存时，menu 里的订阅来源不带来任何模型；点名的引用照旧算。"""
    assert profiles.holders(cfg, "sub/model-e", {}) == ["b"]


@pytest.mark.parametrize(
    ("ref", "owner"),
    [
        ("or/vendor/model-c", "a"),
        ("or/vendor/model-d", "a"),
        ("sub/model-a", None),
        ("sub/model-e", None),
        ("or/vendor/model-z", None),
    ],
)
def test_attribute_only_single_holder(cfg: Config, ref: str, owner: str | None) -> None:
    assert profiles.attribute(cfg, ref, CHANNELS) == owner


@pytest.mark.parametrize(
    ("gateway_id", "refs"),
    [
        ("or/vendor-model-d", ["or/vendor/model-d"]),
        ("model-a", ["sub/model-a"]),
        ("model-x-1", []),  # 订阅来源排除了它
        ("model-q", []),  # 不在任何订阅通道的定义里
        ("or/vendor-model-z", []),  # 通用来源的 id 形状，但 or 没有列出这个模型
    ],
)
def test_refs_for_gateway_id(cfg: Config, gateway_id: str, refs: list[str]) -> None:
    assert profiles.refs_for(cfg, gateway_id, CHANNELS) == refs


LISTED = """
[sources.cx]
type = "codex"
models = ["model-a", "model-k"]

[profiles.p]
main = "cx/model-a"
fable = "cx/model-a"
opus = "cx/model-a"
sonnet = "cx/model-a"
haiku = "cx/model-a"
menu = ["cx"]
"""


def test_listed_subscription_models_offered_without_cache(
    write_config: WriteConfig,
) -> None:
    """订阅来源写了 models 时，列出的 id 同样算这个来源提供，不必在缓存里。"""
    loaded = config.load_config(write_config(LISTED))
    assert profiles.refs_for(loaded, "model-k", {}) == ["cx/model-k"]
    assert profiles.holders(loaded, "cx/model-k", {}) == ["p"]
    assert profiles.refs_for(loaded, "model-z", {"codex": frozenset({"model-z"})}) == []


TWO_SUBSCRIPTIONS = """
default_profile = "cx-p"

[sources.cx]
type = "codex"

[sources.ag]
type = "antigravity"

[profiles.cx-p]
main = "cx/model-a"
fable = "cx/model-a"
opus = "cx/model-a"
sonnet = "cx/model-a"
haiku = "cx/model-a"
menu = ["cx"]

[profiles.ag-p]
main = "ag/model-g"
fable = "ag/model-g"
opus = "ag/model-g"
sonnet = "ag/model-g"
haiku = "ag/model-g"
menu = ["ag"]
"""

TWO_CHANNELS = {
    "codex": frozenset({"model-a", "model-b"}),
    "antigravity": frozenset({"model-g", "model-h"}),
}


@pytest.mark.parametrize(
    ("gateway_id", "refs", "owner"),
    [
        ("model-b", ["cx/model-b"], "cx-p"),
        ("model-h", ["ag/model-h"], "ag-p"),
        ("opusplan", [], None),  # 不在任何通道的定义里：换不出引用
    ],
)
def test_two_subscriptions_each_to_its_profile(
    write_config: WriteConfig, gateway_id: str, refs: list[str], owner: str | None
) -> None:
    """两个订阅来源、各自 profile 的 menu 列自己的来源：id 按定义的缓存归到对的来源。"""
    loaded = config.load_config(write_config(TWO_SUBSCRIPTIONS))
    assert profiles.refs_for(loaded, gateway_id, TWO_CHANNELS) == refs
    found = [profiles.attribute(loaded, ref, TWO_CHANNELS) for ref in refs]
    assert found == ([owner] if owner is not None else [])


def test_reset_cannot_assign_registered_subscription_by_prefix(cfg: Config) -> None:
    channels = {"codex": ["or/vendor-model-d"]}
    with pytest.raises(profiles.RecordsError, match="归属"):
        profiles.reset_includes(cfg, "a", "or/vendor-model-d", channels)
    assert not profiles.reset_includes(cfg, "b", "or/vendor-model-d", channels)


def test_reset_checks_missing_sibling_even_with_one_known_owner(cfg: Config) -> None:
    # a 明确包含通用模型，c 的订阅菜单没有可供排除同名可能的定义。
    with pytest.raises(profiles.RecordsError, match="归属"):
        profiles.reset_includes(cfg, "a", "or/vendor-model-d", {})
    assert not profiles.reset_includes(cfg, "b", "or/vendor-model-d", {})


def test_orphans(cfg: Config) -> None:
    profiles.remember("gone", "sub/model-b", "sub/model-b")
    profiles.remember("a", "sub/model-b", "sub/model-a")
    profiles.remember("old", "sub/model-b", "sub/model-b")
    assert profiles.orphans(cfg) == ["gone", "old"]
