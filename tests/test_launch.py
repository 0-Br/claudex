"""`claudex.launch`：启动设置与记录文件、四个级别的选择、启动的次序与校验。

生成设置的部分在进程之内测（用例名含 settings）；启动以子进程运行 claudex 的入口，
网关与 `claude` 都是假的。每个启动的用例之后断言伪造的主设置没有变化。
"""

import json
import os
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from claudex import cli, config, doctor, launch, paths, profiles, view
from claudex import lineup as lineup_module
from claudex.config import Config, Tier
from claudex.effort import EffortLevel
from claudex.gateway import render
from claudex.gateway.client import GatewayClient
from claudex.lineup import Lineup, Model, Price
from claudex.output import LaunchError, UsageError
from conftest import (
    CLIENT_KEY,
    MANAGEMENT_KEY,
    FakeClaude,
    FakeGateway,
    MainClaude,
    Roots,
    free_port,
    lock_held,
)
from fake_gateway import credential, definition
from fake_services import OPENROUTER_CATALOG, FakeServices

type WriteConfig = Callable[[str], Path]
type WriteKeys = Callable[..., dict[str, str]]
type RunClaudex = Callable[..., subprocess.CompletedProcess[str]]

SETTINGS_CONFIG = """
default_profile = "main"

[gateway]
port = 18600

[sources.sub]
type = "codex"

[sources.or]
type = "openrouter"
models = ["vendor/model-c"]

[sources.plan]
type = "anthropic"
base_url = "https://example.invalid/anthropic"
models = ["model-e"]

[sources.oa]
type = "openai"
base_url = "https://example.invalid/v1"
models = ["model-h", "model-big"]

[models."plan/model-e"]
context = 968000

[models."oa/model-h"]
context = 968000

[models."oa/model-big"]
context = 2000000

[profiles.main]
main = "sub/model-a"
fable = "sub/model-a"
opus = "sub/model-b"
sonnet = "or/vendor/model-c"
haiku = "plan/model-e"
menu = ["sub", "oa/model-h"]

[profiles.lean]
main = "plan/model-e"
fable = "plan/model-e"
opus = "plan/model-e"
sonnet = "plan/model-e"
haiku = "plan/model-e"

# 一个模型占几个位置
[profiles.wide]
main = "or/vendor/model-c"
fable = "or/vendor/model-c"
opus = "plan/model-e"
sonnet = "or/vendor/model-c"
haiku = "plan/model-e"
menu = ["oa", "sub/model-a", "sub/model-gone"]
"""

MAIN_TIERS = {
    "fable": "sub/model-a",
    "opus": "sub/model-b",
    "sonnet": "or/vendor/model-c",
    "haiku": "plan/model-e",
}


def _model(
    ref: str,
    source_type: str,
    gateway_id: str,
    name: str,
    *,
    context: int | None = None,
    efforts: tuple[EffortLevel, ...] | None = None,
    price: Price | None = None,
    behaves_as: str | None = None,
    intelligence: int | None = None,
) -> Model:
    source, upstream = config.parse_ref(ref)
    return Model(
        ref=ref,
        source=source,
        source_type=source_type,
        upstream_id=upstream,
        gateway_id=gateway_id,
        name=name,
        context=context,
        efforts=efforts,
        price=price,
        input=None,
        behaves_as=behaves_as,
        intelligence=intelligence,
    )


LINEUP = Lineup(
    models=(
        _model(
            "sub/model-a",
            "codex",
            "model-a",
            "Model A",
            context=1000000,
            efforts=("low", "medium", "high", "xhigh"),
        ),
        _model("sub/model-b", "codex", "model-b", "Model B", context=968000),
        _model(
            "or/vendor/model-c",
            "openrouter",
            "or/vendor-model-c",
            "Vendor C",
            context=1050000,
            efforts=("low", "high"),
            price=Price(0.000001, 0.000004, 0.0000001, None),
            intelligence=61,
        ),
        _model(
            "plan/model-e",
            "anthropic",
            "plan/model-e",
            "Model E",
            context=968000,
            efforts=(),
        ),
        _model(
            "oa/model-h",
            "openai",
            "oa/model-h",
            "Model H",
            context=968000,
            behaves_as="claude-model-alpha",
        ),
        _model("oa/model-big", "openai", "oa/model-big", "Model Big", context=2000000),
    ),
    origins={"sub": "live", "or": "live", "plan": "none", "oa": "none"},
    missing=(),
)


SAVE_PROOF = replace(
    LINEUP,
    source_proofs={
        model.gateway_id: lineup_module.SourceProof(frozenset({model.source}))
        for model in LINEUP.models
    },
)


@pytest.fixture
def cfg(write_config: WriteConfig) -> Config:
    return config.load_config(write_config(SETTINGS_CONFIG))


def _selection(
    cfg: Config,
    *,
    profile: str | None = None,
    model: str | None = None,
    overrides: Mapping[Tier, str] | None = None,
    all_ref: str | None = None,
) -> launch.Selection:
    return launch.resolve_selection(
        cfg, profile=profile, model=model, overrides=overrides or {}, all_ref=all_ref
    )


def _settings(
    cfg: Config,
    *,
    fast: bool = False,
    model: str | None = None,
    profile: str | None = None,
) -> dict[str, object]:
    return launch.build_settings(
        cfg,
        _selection(cfg, model=model, profile=profile),
        LINEUP,
        fast=fast,
        renderer=None,
    )


def _env(settings: dict[str, object]) -> dict[str, str]:
    env = settings["env"]
    assert isinstance(env, dict)
    return env


# --------------------------------------------------------------------------
# 四个级别的选择


def test_selection_defaults(cfg: Config) -> None:
    selection = _selection(cfg)
    assert selection.profile == "main"
    assert selection.main == "sub/model-a"
    assert selection.main_from == "main"
    assert selection.tiers == MAIN_TIERS


def test_selection_model_tier_and_ref(cfg: Config) -> None:
    by_tier = _selection(cfg, model="opus")
    assert (by_tier.main, by_tier.main_from) == ("sub/model-b", "--model")
    chosen = _selection(cfg, model="oa/model-h")
    assert (chosen.main, chosen.main_from) == ("oa/model-h", "--model")
    assert chosen.tiers == MAIN_TIERS


def test_selection_model_tier_takes_this_launch_slot(cfg: Config) -> None:
    """--model <级别名> 取这一次那个位置上的模型，包括被启动选项替换之后的。"""
    chosen = _selection(cfg, model="opus", overrides={"opus": "oa/model-big"})
    assert chosen.main == "oa/model-big"


def test_selection_model_tier_takes_profile_default(cfg: Config) -> None:
    """--model <级别名> 取所选 profile 那个级别的模型。"""
    for profile, expected in (("main", "model-b"), ("wide", "plan/model-e")):
        selection = _selection(cfg, profile=profile, model="opus")
        record = launch.build_record(
            selection, LINEUP, fast=False, renderer=None, extras="line"
        )
        assert record["main"] == expected, profile


def test_selection_overrides_and_all(cfg: Config) -> None:
    chosen = _selection(cfg, overrides={"opus": "oa/model-h"})
    assert chosen.tiers["opus"] == "oa/model-h"
    assert chosen.tiers["fable"] == "sub/model-a"
    everything = _selection(cfg, all_ref="oa/model-h")
    assert everything.main == "oa/model-h"
    assert everything.main_from == "--all"
    assert everything.profile == "main"
    assert set(everything.tiers.values()) == {"oa/model-h"}


def test_selection_profile_option(cfg: Config) -> None:
    wide = _selection(cfg, profile="wide")
    assert wide.profile == "wide"
    assert wide.tiers == {
        "fable": "or/vendor/model-c",
        "opus": "plan/model-e",
        "sonnet": "or/vendor/model-c",
        "haiku": "plan/model-e",
    }


def test_selection_overridden_tiers_need_no_default(cfg: Config) -> None:
    """被启动选项替换的级别取选项的值，其余级别取 profile 的键。"""
    chosen = _selection(
        cfg,
        profile="lean",
        overrides={
            "fable": "oa/model-h",
            "opus": "sub/model-b",
            "sonnet": "sub/model-a",
        },
        model="haiku",
    )
    assert chosen.tiers == {
        "fable": "oa/model-h",
        "opus": "sub/model-b",
        "sonnet": "sub/model-a",
        "haiku": "plan/model-e",
    }
    assert chosen.main == "plan/model-e"


def test_selection_all_with_profile(cfg: Config) -> None:
    """--all 替换四个级别与主模型，可以与 --profile 同用。"""
    chosen = _selection(cfg, profile="lean", all_ref="oa/model-big")
    assert chosen.profile == "lean"
    assert set(chosen.tiers.values()) == {"oa/model-big"}
    assert chosen.main == "oa/model-big"


def test_selection_untiered_option_model(cfg: Config) -> None:
    """启动选项给出的模型不要求出现在 profile 的任何位置或 menu 里。"""
    chosen = _selection(cfg, overrides={"fable": "oa/model-h"}, model="oa/model-big")
    assert chosen.tiers["fable"] == "oa/model-h"
    assert chosen.main == "oa/model-big"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"model": "nosuch/model-x"},
        {"overrides": {"opus": "nosuch/model-x"}},
        {"all_ref": "nosuch/model-x"},
        {"model": "not-a-ref"},
        {"all_ref": "oa/model-h", "model": "opus"},
        {"profile": "nope"},
    ],
)
def test_selection_usage_errors(cfg: Config, kwargs: dict[str, Any]) -> None:
    with pytest.raises(UsageError):
        _selection(cfg, **kwargs)


def test_selection_unknown_profile_lists_names(cfg: Config) -> None:
    with pytest.raises(UsageError) as caught:
        _selection(cfg, profile="nope")
    text = f"{caught.value.message} {caught.value.fix}"
    for name in ("main", "lean", "wide"):
        assert name in text


# --------------------------------------------------------------------------
# 启动设置（照设计 §6.3 的表逐键）


def test_settings_base_url(cfg: Config) -> None:
    assert _env(_settings(cfg))["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:18600"


def test_settings_tier_variables(cfg: Config) -> None:
    env = _env(_settings(cfg))
    assert env["ANTHROPIC_DEFAULT_FABLE_MODEL"] == "model-a"
    assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "model-b"
    assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "or/vendor-model-c"
    assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "plan/model-e"
    assert env["ANTHROPIC_DEFAULT_SONNET_MODEL_NAME"] == "Vendor C"
    description = env["ANTHROPIC_DEFAULT_SONNET_MODEL_DESCRIPTION"]
    # 说明只写来源名，不写来源类型
    assert description.startswith("or")
    assert "openrouter" not in description


@pytest.mark.parametrize(
    ("model", "expected"),
    [(None, "model-a"), ("opus", "model-b"), ("oa/model-h", "oa/model-h")],
)
def test_settings_main_is_gateway_id(
    cfg: Config, model: str | None, expected: str
) -> None:
    """主模型一律以具体的网关 id 写入启动设置，--model 写级别名时同样如此。"""
    settings = _settings(cfg, model=model)
    assert settings["model"] == expected
    assert _env(settings)["ANTHROPIC_DEFAULT_MODEL"] == expected


def test_settings_model_picker(cfg: Config) -> None:
    """主模型、四个级别、menu 的各项；oa/model-big 不在 menu 里，不列出。"""
    picker = _settings(cfg, model="opus")["modelPicker"]
    assert isinstance(picker, dict)
    assert picker["replaceBuiltInOptions"] is True
    rows = picker["options"]
    assert [row["model"] for row in rows] == [
        "model-b",
        "model-a",
        "or/vendor-model-c",
        "plan/model-e",
        "oa/model-h",
    ]
    assert rows[0]["label"] == "Model B"
    assert "opus" in rows[0]["description"]
    assert "codex" not in rows[0]["description"]
    assert rows[0]["description"].startswith("sub ·")
    assert "主模型" in rows[0]["description"]
    assert "fable" in rows[1]["description"]
    behaves = {row["model"]: row.get("behavesAs") for row in rows}
    assert behaves["oa/model-h"] == "claude-model-alpha"
    assert behaves["model-a"] is None


def test_settings_model_picker_slots_first(cfg: Config) -> None:
    """主模型、四个位置，再按 menu 书写的次序，来源按清单的次序展开；

    一个模型只列一次、写出全部角色；menu 里不在清单的模型不列出。
    """
    picker = _settings(cfg, profile="wide")["modelPicker"]
    assert isinstance(picker, dict)
    rows = picker["options"]
    assert [row["model"] for row in rows] == [
        "or/vendor-model-c",
        "plan/model-e",
        "oa/model-h",
        "oa/model-big",
        "model-a",
    ]
    descriptions = {row["model"]: row["description"] for row in rows}
    first = descriptions["or/vendor-model-c"]
    assert "fable 级别" in first
    assert "sonnet 级别" in first
    assert "主模型" in first
    assert "opus 级别" in descriptions["plan/model-e"]
    assert "haiku 级别" in descriptions["plan/model-e"]
    assert "级" not in descriptions["model-a"]
    assert "档" not in "".join(descriptions.values())


def _descriptions(cfg: Config, selection: launch.Selection) -> dict[str, str]:
    settings = launch.build_settings(cfg, selection, LINEUP, fast=False, renderer=None)
    picker = settings["modelPicker"]
    assert isinstance(picker, dict)
    return {row["model"]: row["description"] for row in picker["options"]}


def test_settings_model_picker_marks_replacements(cfg: Config) -> None:
    """启动选项替换进来的模型写成这一次的替换，profile 的位置不加“这一次的”。"""
    descriptions = _descriptions(cfg, _selection(cfg, overrides={"opus": "oa/model-h"}))
    assert "本次的 opus 级别" in descriptions["oa/model-h"]
    assert "fable 级别" in descriptions["model-a"]
    assert "本次的" not in descriptions["model-a"]
    assert "级" not in descriptions["model-b"]
    everything = _descriptions(cfg, _selection(cfg, all_ref="oa/model-big"))
    big = everything["oa/model-big"]
    assert "本次的 fable 级别" in big
    assert "本次的 haiku 级别" in big
    assert "主模型" in big


def test_settings_model_picker_shows_score(cfg: Config) -> None:
    """有智能指数的模型在说明里写“AA <指数>”，没有的不写。"""
    descriptions = _descriptions(cfg, _selection(cfg))
    assert "AA 61" in descriptions["or/vendor-model-c"]
    assert "AA" not in descriptions["model-a"]


def test_settings_model_picker_option_models_listed(cfg: Config) -> None:
    """启动选项给出的模型不受 menu 限制，照样列在前面。"""
    chosen = _selection(cfg, overrides={"sonnet": "oa/model-big"})
    rows = list(_descriptions(cfg, chosen))
    assert rows[:4] == ["model-a", "model-b", "oa/model-big", "plan/model-e"]


# --------------------------------------------------------------------------
# 记住的主模型（设计 1.5）


def _cache_definitions(channels: Mapping[str, list[str]]) -> None:
    """写一份网关模型定义的缓存，形状同 lineup 写下的那一份。"""
    stored = {
        "channels": {
            channel: {
                "fetched_at": time.time(),
                "models": [
                    {
                        "id": model_id,
                        "name": None,
                        "context": 1000000,
                        "efforts": None,
                        "text": True,
                    }
                    for model_id in ids
                ],
            }
            for channel, ids in channels.items()
        }
    }
    path = paths.ensure_private_dir(paths.cache_dir()) / "model-definitions.json"
    assert path == paths.definitions_cache_file()
    path.write_text(json.dumps(stored), encoding="utf-8")


def _save_in_view(model: str) -> None:
    """扮演会话里 /model 回车保存：先同步出视图目录，再写 model。"""
    if not (view.view_dir() / "settings.json").exists():
        view.sync()
    path = view.view_dir() / "settings.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["model"] = model
    path.write_text(json.dumps(document), encoding="utf-8")


def _view_model() -> object:
    path = view.view_dir() / "settings.json"
    return json.loads(path.read_text(encoding="utf-8")).get("model")


@pytest.mark.parametrize(
    ("saved", "recorded", "noted"),
    [
        ("model-b", {"main": "sub/model-b"}, None),  # 只有 main 含有 sub/model-b
        ("opus", {}, "级别名"),  # 直接输入 /model opus 保存的是级别名
        ("or/vendor-model-c", {}, "main、wide"),  # 两个 profile 都含有
        ("oa/model-zz", {}, "未取得运行中的模型注册证据"),
        ("model-q", {}, "未取得运行中的模型注册证据"),
        (None, {}, None),  # 菜单里选 Default：键被删去，什么都不做
    ],
)
def test_absorb_saved_model(
    cfg: Config,
    capsys: pytest.CaptureFixture[str],
    saved: str | None,
    recorded: dict[str, str],
    noted: str | None,
) -> None:
    _cache_definitions({"codex": ["model-a", "model-b"]})
    launch.absorb_saved_model(cfg, saved, found=SAVE_PROOF)
    assert {name: r.model for name, r in profiles.read().items()} == recorded
    for name in recorded:
        assert profiles.read()[name].main == cfg.profiles[name].main
    err = capsys.readouterr().err
    if noted is None:
        assert err == ""
    else:
        assert noted in err
        assert "未记录" in err


def test_verified_registration_does_not_replace_menu_eligibility(cfg: Config) -> None:
    _cache_definitions({"codex": ["model-b"]})
    found = replace(SAVE_PROOF, models=(), defined={"codex": frozenset({"model-b"})})
    launch.absorb_saved_model(cfg, "model-b", found=found)
    assert profiles.read() == {}


def test_absorb_from_view_records_under_view_lock(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """读出、归属与写记录都在同一次视图目录的锁之内，并发的启动不互相覆盖记录。"""
    _cache_definitions({"codex": ["model-a", "model-b"]})
    _save_in_view("model-b")
    lock = paths.views_root() / f"{view.view_dir().name}.lock"
    held: list[bool] = []
    original = profiles.remember

    def remember(name: str, ref: str, main: str) -> None:
        held.append(lock_held(lock))
        original(name, ref, main)

    monkeypatch.setattr(profiles, "remember", remember)
    launch.absorb_from_view(cfg, found=SAVE_PROOF)
    assert held == [True]
    assert profiles.read()["main"].model == "sub/model-b"


def test_absorb_keeps_record_on_default(cfg: Config) -> None:
    profiles.remember("main", "sub/model-b", "sub/model-a")
    launch.absorb_saved_model(cfg, None, found=SAVE_PROOF)
    assert profiles.read()["main"].model == "sub/model-b"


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


def test_absorb_two_subscriptions(
    write_config: WriteConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    """两个订阅来源、各自 profile 的 menu 列自己的来源：各自的保存记到对的 profile；
    不在任何通道定义里的 id 不记。"""
    two = config.load_config(write_config(TWO_SUBSCRIPTIONS))
    _cache_definitions({"codex": ["model-a", "model-b"], "antigravity": ["model-g"]})
    proof = replace(
        SAVE_PROOF,
        models=(
            _model("cx/model-b", "codex", "model-b", "Model B"),
            _model("ag/model-g", "antigravity", "model-g", "Model G"),
        ),
        source_proofs={
            "model-b": lineup_module.SourceProof(frozenset({"cx"})),
            "model-g": lineup_module.SourceProof(frozenset({"ag"})),
        },
    )
    launch.absorb_saved_model(two, "model-b", found=proof)
    launch.absorb_saved_model(two, "model-g", found=proof)
    assert {name: r.model for name, r in profiles.read().items()} == {
        "cx-p": "cx/model-b",
        "ag-p": "ag/model-g",
    }
    capsys.readouterr()
    launch.absorb_saved_model(two, "opusplan", found=proof)
    assert "未取得运行中的模型注册证据" in capsys.readouterr().err
    assert set(profiles.read()) == {"cx-p", "ag-p"}


def test_absorb_one_profile_two_sources_same_id(
    write_config: WriteConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    """同一个 profile 的 menu 列了两个订阅来源，两边都提供这个 id：不记，
    提示说清是哪个 profile 的几个来源。"""
    text = TWO_SUBSCRIPTIONS.replace('menu = ["cx"]', 'menu = ["cx", "ag"]').replace(
        'menu = ["ag"]\n', ""
    )
    two = config.load_config(write_config(text))
    _cache_definitions({"codex": ["model-x"], "antigravity": ["model-x"]})
    proof = replace(
        SAVE_PROOF,
        source_proofs={
            "model-x": lineup_module.SourceProof(frozenset({"cx", "ag"})),
        },
    )
    launch.absorb_saved_model(two, "model-x", found=proof)
    assert profiles.read() == {}
    assert "来源冲突" in capsys.readouterr().err


def test_use_remembered_subscription_not_in_cache(
    cfg: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """缓存尚未登记菜单来源的模型时，保留候选给实时清单核对。"""
    _cache_definitions({"codex": ["model-a", "model-b"]})
    profiles.remember("main", "sub/model-q", "sub/model-a")
    assert _use(cfg).remembered == "sub/model-q"
    assert capsys.readouterr().err == ""


def _use(
    cfg: Config,
    *,
    profile: str | None = None,
    model: str | None = None,
    all_ref: str | None = None,
) -> launch.Selection:
    selection = _selection(cfg, profile=profile, model=model, all_ref=all_ref)
    return launch.use_remembered(cfg, selection)


def test_use_remembered_candidate(cfg: Config) -> None:
    """记住的主模型只是候选：main 仍是 profile 的 main，等清单核对之后才换上。"""
    profiles.remember("main", "sub/model-b", "sub/model-a")
    chosen = _use(cfg)
    assert (chosen.main, chosen.remembered) == ("sub/model-a", "sub/model-b")
    assert _use(cfg, model="haiku").remembered is None
    assert _use(cfg, all_ref="oa/model-big").remembered is None
    assert _use(cfg, profile="lean").remembered is None


def _lock_is_held() -> bool:
    root = paths.ensure_private_dir(paths.views_root())
    return lock_held(root / f"{view.view_dir().name}.lock")


def test_use_remembered_main_changed_forgets_under_lock(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """main 改了而删去记录时，视图目录的锁被持有。"""
    profiles.remember("main", "sub/model-b", "sub/model-old")
    held: list[bool] = []
    original = profiles._write

    def write(records: dict[str, profiles.Remembered]) -> None:
        held.append(_lock_is_held())
        original(records)

    monkeypatch.setattr(profiles, "_write", write)
    assert _use(cfg).remembered is None
    assert held == [True]
    assert "main" not in profiles.read()


def test_use_remembered_rereads_under_lock(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """锁外读到的记录与 main 不一致，锁内再读时另一个启动已记下有效的记录：
    不删它，并照它继续。"""
    profiles.remember("main", "sub/model-b", "sub/model-a")
    original = profiles.read
    calls: list[int] = []

    def read() -> dict[str, profiles.Remembered]:
        calls.append(1)
        if len(calls) == 1:
            return {"main": profiles.Remembered("sub/model-b", "sub/model-old")}
        return original()

    monkeypatch.setattr(profiles, "read", read)
    chosen = _use(cfg)
    assert len(calls) >= 2
    assert original()["main"] == profiles.Remembered("sub/model-b", "sub/model-a")
    assert chosen.remembered == "sub/model-b"


def test_reset_keeps_pending_save_held_by_several(cfg: Config) -> None:
    """保存的模型同时属于被重置的与别的 profile（不归属）：reset 不去掉它。"""
    _save_in_view("or/vendor-model-c")
    # 未排除订阅同名时拒绝重置；明确排除后，两项共享的通用模型仍不属于单项。
    assert cli.main(["profile", "reset", "main"]) == 1
    assert _view_model() == "or/vendor-model-c"
    path = paths.config_file()
    path.write_text(
        path.read_text().replace('type = "codex"', 'type = "codex"\nexclude = ["or/*"]')
    )
    assert cli.main(["profile", "reset", "main"]) == 0
    assert _view_model() == "or/vendor-model-c"


def test_use_remembered_bad_key_file(
    cfg: Config,
    write_keys: WriteKeys,
    roots: Roots,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """记住的模型所在来源的 key 文件权限不正确（KeyFileError）：回到 main，记录保留。"""
    write_keys("oa")
    (roots.config / "keys" / "oa.key").chmod(0o644)
    profiles.remember("main", "oa/model-h", "sub/model-a")
    assert _use(cfg).remembered is None
    assert profiles.read()["main"].model == "oa/model-h"
    assert "key" in capsys.readouterr().err


def test_use_remembered_unreadable_records(
    cfg: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """记录文件读不出：不中止，这一次从 main 开始，提示文件的位置与删去的办法。"""
    path = paths.ensure_private_dir(paths.state_dir()) / "profiles.json"
    path.write_text("{bad", encoding="utf-8")
    chosen = _use(cfg)
    assert (chosen.main, chosen.remembered) == ("sub/model-a", None)
    err = capsys.readouterr().err
    assert str(path) in err
    assert "删除" in err


def test_reset_without_subscription_evidence_preserves_both_files(
    cfg: Config, capsys: pytest.CaptureFixture[str], fake_gateway: FakeGateway
) -> None:
    del cfg
    profiles.remember("main", "sub/model-b", "sub/model-a")
    _save_in_view("model-b")
    files = (paths.profiles_file(), view.view_dir() / "settings.json")
    original = [path.read_bytes() for path in files]
    assert cli.main(["profile", "reset", "main"]) == 1
    output = capsys.readouterr()
    assert not output.out
    assert "归属" in output.err
    assert [path.read_bytes() for path in files] == original
    assert not fake_gateway.requests()


@pytest.mark.parametrize("name", ["main", "--all"])
@pytest.mark.parametrize("problem", ["json", "read", "invalid-model", "reread"])
def test_reset_requires_readable_view(
    cfg: Config, name: str, problem: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    del cfg
    profiles.remember("main", "sub/model-b", "sub/model-a")
    _cache_definitions({"codex": ["model-b"]})
    _save_in_view("model-b")
    settings = view.view_dir() / "settings.json"
    if problem == "json":
        settings.write_text("{bad")
    elif problem == "invalid-model":
        settings.write_text('{"model": 42}')
    original = settings.read_bytes(), paths.profiles_file().read_bytes()
    read = Path.read_text
    reads = 0

    def observe(
        path: Path, encoding: str | None = None, errors: str | None = None
    ) -> str:
        nonlocal reads
        if path == settings:
            reads += 1
            if problem == "read" or (problem == "reread" and reads == 2):
                raise PermissionError
        return read(path, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", observe)
    assert cli.main(["profile", "reset", name]) == 1
    assert (settings.read_bytes(), paths.profiles_file().read_bytes()) == original


def test_late_absorber_does_not_rewrite_unchanged_selection(cfg: Config) -> None:
    _cache_definitions({"codex": ["model-b"]})
    _save_in_view("model-b")
    assert launch.absorb_from_view(cfg, found=SAVE_PROOF) == "model-b"
    original = paths.profiles_file().stat()
    launch.late_absorber(cfg, "model-b", found=SAVE_PROOF)("model-b")
    assert paths.profiles_file().stat().st_ino == original.st_ino


@pytest.mark.parametrize("name", ["main", "--all"])
@pytest.mark.parametrize("failure", ["shared", "view", "restore"])
def test_reset_commit_failure_preserves_pending(
    cfg: Config,
    name: str,
    failure: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    del cfg
    _cache_definitions({"codex": ["model-b"]})
    profiles.remember("main", "sub/model-b", "sub/model-a")
    _save_in_view("model-b")
    shared, settings = paths.profiles_file(), view.view_dir() / "settings.json"
    saved, original = settings.read_bytes(), shared.read_bytes()
    unlink, replace_file = Path.unlink, Path.replace

    def fail_drop(file: Path, missing_ok: bool = False) -> None:
        if failure == "shared" and file == shared:
            raise PermissionError
        unlink(file, missing_ok=missing_ok)

    def fail_write(file: Path, target: Path) -> Path:
        if (failure != "shared" and target == settings) or (
            failure == "restore" and target == shared
        ):
            raise PermissionError
        return replace_file(file, target)

    monkeypatch.setattr(Path, "unlink", fail_drop)
    monkeypatch.setattr(Path, "replace", fail_write)
    assert cli.main(["profile", "reset", name]) == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert settings.read_bytes() == saved
    if failure == "restore":
        assert not shared.exists()
        assert "恢复失败" in captured.err
        assert "视图" in captured.err
    else:
        assert shared.read_bytes() == original


def test_reset_does_not_promise_other_view_start(
    cfg: Config,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    del cfg
    _save_in_view("model-b")
    other = view.view_dir() / "settings.json"
    before = other.read_bytes()
    monkeypatch.setenv("CLAUDEX_MAIN_CLAUDE_DIR", str(tmp_path / "other"))
    assert cli.main(["profile", "reset", "--all"]) == 0
    assert "下次启动" not in capsys.readouterr().out
    assert other.read_bytes() == before


def test_reset_drops_pending_save_of_that_profile(cfg: Config) -> None:
    """保存之后、下一次启动之前 reset：待读出的保存一并去掉，下一次启动不记回去。"""
    _cache_definitions({"codex": ["model-a", "model-b"]})
    _save_in_view("model-b")
    assert cli.main(["profile", "reset", "main"]) == 0
    assert _view_model() is None
    launch.absorb_from_view(cfg, found=SAVE_PROOF)
    assert profiles.read() == {}


def test_reset_other_profile_keeps_pending_save(cfg: Config) -> None:
    _cache_definitions({"codex": ["model-a", "model-b"]})
    _save_in_view("model-b")
    assert cli.main(["profile", "reset", "lean"]) == 0
    assert _view_model() == "model-b"
    launch.absorb_from_view(cfg, found=SAVE_PROOF)
    assert profiles.read()["main"].model == "sub/model-b"


def test_reset_all_drops_any_pending_save(
    cfg: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    _save_in_view("model-q")
    profiles.remember("main", "sub/model-b", "sub/model-a")
    assert cli.main(["profile", "reset", "--all"]) == 0
    assert _view_model() is None
    assert profiles.read() == {}
    # 与按名字重置时一样，提示去掉了待读出的保存
    assert "已删除会话中尚未读取的已保存主模型 model-q" in capsys.readouterr().out
    del cfg


def test_late_absorber_redoes_same_value_after_reset(
    cfg: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """读出之后 reset 删了记录与保存，会话又以同一个模型保存；
    同步前的再读仍按归属记下它，只是不重复打印提示。"""
    _cache_definitions({"codex": ["model-a", "model-b"]})
    _save_in_view("model-b")
    assert launch.absorb_from_view(cfg, found=SAVE_PROOF) == "model-b"
    assert cli.main(["profile", "reset", "main"]) == 0
    assert profiles.read() == {}
    capsys.readouterr()
    launch.late_absorber(cfg, "model-b", found=SAVE_PROOF)("model-b")
    assert profiles.read()["main"].model == "sub/model-b"
    assert capsys.readouterr().err == ""


def test_late_absorber_records_once_registration_is_verified(
    cfg: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """定义不变，补齐注册证据后重试相同保存值，不重复提示。"""
    _cache_definitions({"codex": ["model-a", "model-b"]})
    launch.absorb_saved_model(
        cfg, "model-b", found=replace(SAVE_PROOF, source_proofs={})
    )
    assert profiles.read() == {}
    assert "未记录" in capsys.readouterr().err
    launch.late_absorber(cfg, "model-b", found=SAVE_PROOF)("model-b")
    assert profiles.read()["main"].model == "sub/model-b"
    assert capsys.readouterr().err == ""


def test_late_absorber_records_only_new_saves(
    cfg: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """同步前在锁内再读一次：与启动开头读到的相同时不重复提示，新的保存按规则记下。"""
    _cache_definitions({"codex": ["model-a", "model-b"]})
    absorb = launch.late_absorber(cfg, "opus", found=SAVE_PROOF)
    absorb("opus")
    assert capsys.readouterr().err == ""
    absorb("model-b")
    assert profiles.read()["main"].model == "sub/model-b"
    absorb(None)
    assert profiles.read()["main"].model == "sub/model-b"


def test_use_remembered_main_changed_forgets(
    cfg: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    profiles.remember("main", "sub/model-b", "sub/model-old")
    assert _use(cfg).remembered is None
    assert "main" not in profiles.read()
    assert "sub/model-b" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("ref", "reason"),
    [("oa/model-big", "五个位置与 menu"), ("oa/model-h", "key")],
)
def test_use_remembered_unusable_keeps_record(
    cfg: Config, capsys: pytest.CaptureFixture[str], ref: str, reason: str
) -> None:
    """不在 profile 里、所在来源缺 key：这一次从 main 开始并提示，记录保留。"""
    profiles.remember("main", ref, "sub/model-a")
    chosen = _use(cfg)
    assert (chosen.main, chosen.remembered) == ("sub/model-a", None)
    assert profiles.read()["main"].model == ref
    err = capsys.readouterr().err
    assert ref in err
    assert reason in err


def test_use_remembered_generic_with_key(cfg: Config, write_keys: WriteKeys) -> None:
    write_keys("oa")
    profiles.remember("main", "oa/model-h", "sub/model-a")
    assert _use(cfg).remembered == "oa/model-h"


def test_settle_remembered_against_lineup(
    cfg: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    profiles.remember("main", "sub/model-b", "sub/model-a")
    settled = launch.settle_remembered(_use(cfg), LINEUP)
    assert (settled.main, settled.main_from, settled.remembered) == (
        "sub/model-b",
        "remembered",
        None,
    )
    descriptions = _descriptions(cfg, settled)
    assert "主模型" in descriptions["model-b"]
    gone = replace(_use(cfg), remembered="sub/model-gone")
    fallback = launch.settle_remembered(gone, LINEUP)
    assert (fallback.main, fallback.main_from) == ("sub/model-a", "main")
    err = capsys.readouterr().err
    assert "sub/model-gone" in err
    assert "main" in err


# --------------------------------------------------------------------------
# 不可用的模型（设计 1.1 第 7 条）


def _with_unusable(*refs: str) -> Lineup:
    """把 LINEUP 里的这几个模型移入不可用：输入上限 200000，出自网关定义。"""
    moved = {
        model.ref: lineup_module.Unusable(
            replace(model, context=200000), "insufficient", 200000, "gateway"
        )
        for model in LINEUP.models
        if model.ref in refs
    }
    kept = tuple(model for model in LINEUP.models if model.ref not in refs)
    return replace(LINEUP, models=kept, unusable=moved)


def test_settle_remembered_unusable_falls_back(
    cfg: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """记住的主模型不可用：这一次从 main 开始，提示写明原因，记录保留。"""
    profiles.remember("main", "sub/model-b", "sub/model-a")
    found = _with_unusable("sub/model-b")
    settled = launch.settle_remembered(_use(cfg), found)
    assert (settled.main, settled.main_from, settled.remembered) == (
        "sub/model-a",
        "main",
        None,
    )
    err = capsys.readouterr().err
    assert "sub/model-b" in err
    assert "不可用" in err
    assert "200000" in err
    assert "不在清单里" not in err
    assert profiles.read()["main"].model == "sub/model-b"


def test_picker_omits_unusable(cfg: Config) -> None:
    """menu 的来源展开与列明的模型都略去不可用的模型。"""
    selection = _selection(cfg)
    found = _with_unusable("oa/model-h")
    rows = launch.build_settings(cfg, selection, found, fast=False, renderer=None)[
        "modelPicker"
    ]
    assert isinstance(rows, dict)
    models = [row["model"] for row in rows["options"]]
    assert "oa/model-h" not in models
    wide = _selection(cfg, profile="wide")
    rows = launch.build_settings(
        cfg, wide, _with_unusable("oa/model-big"), fast=False, renderer=None
    )["modelPicker"]
    assert isinstance(rows, dict)
    assert "oa/model-big" not in [row["model"] for row in rows["options"]]
    assert "oa/model-h" in [row["model"] for row in rows["options"]]


def test_lineup_for_unusable_aborts_without_waiting(cfg: Config) -> None:
    """本次必需位置已知不可用时不等待；报错包含输入上限与应对办法。"""
    selection = _selection(cfg)
    found = replace(_with_unusable("sub/model-b"), routable=frozenset())
    assert not launch._assess_launch(cfg, selection, found).pending
    with pytest.raises(LaunchError) as caught:
        launch._check_lineup(selection, found)
    error = caught.value
    assert "profile main 的 opus 键" in error.message
    assert "sub/model-b" in error.message
    assert "200000" in error.message
    assert "网关" in error.message
    assert "不在清单里" not in error.message
    assert "context" in (error.fix or "")
    assert "--opus" in (error.fix or "")


@pytest.mark.parametrize(
    ("fallback", "tier_pending", "expected"),
    [
        ("missing-key", False, False),
        ("insufficient", False, False),
        ("missing-key", True, True),
        ("insufficient", True, True),
        ("missing-route", False, True),
    ],
)
def test_launch_waits_for_required_tiers_or_recoverable_fallback(
    cfg: Config,
    write_keys: WriteKeys,
    fallback: str,
    tier_pending: bool,
    expected: bool,
) -> None:
    if fallback != "missing-key":
        write_keys("oa")
    selection = replace(_selection(cfg), main="oa/model-h", remembered="sub/model-q")
    found = _with_unusable("oa/model-h") if fallback == "insufficient" else LINEUP
    absent = {"oa/model-h"} if fallback == "missing-route" else set()
    if tier_pending:
        absent.add("sub/model-b")
    models = tuple(model for model in found.models if model.ref not in absent)
    found = replace(
        found,
        models=models,
        routable=frozenset(model.gateway_id for model in models),
        defined={"codex": frozenset({"model-a", "model-b"})},
    )
    assert launch._assess_launch(cfg, selection, found).pending is expected


def test_lineup_for_unknown_input_limit_message(cfg: Config) -> None:
    item = lineup_module.Unusable(
        replace(LINEUP.models[0], context=None), "unknown", None, "none"
    )
    found = replace(LINEUP, models=LINEUP.models[1:], unusable={"sub/model-a": item})
    with pytest.raises(LaunchError) as caught:
        launch._check_lineup(_selection(cfg), found)
    assert "sub/model-a" in caught.value.message
    assert "无法取得" in caught.value.message


class _StubClient(GatewayClient):
    """网关客户端的替身：固定的 `/v1/models` 与 codex 通道的模型定义。"""

    def __init__(self) -> None:
        super().__init__(1, "x" * 64, "y" * 64)

    def models(self) -> list[str]:
        return [
            "model-a",
            "model-b",
            "or/vendor-model-c",
            "plan/model-e",
            "oa/model-h",
            "oa/model-big",
        ]

    def model_definitions(self, channel: str) -> list[dict[str, object]]:
        del channel
        return [
            definition("model-a", display_name="Gateway A"),
            definition("model-b", display_name="Gateway B"),
        ]


def test_settings_display_names_from_catalog(
    cfg: Config, fake_services: FakeServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    """显示名取目录条目的名字、去掉厂商前缀：/model 的标签与 _NAME 变量随之变化。"""
    fake_services.openrouter.reply("GET", "/api/v1/models", OPENROUTER_CATALOG)
    monkeypatch.setattr(
        lineup_module,
        "OPENROUTER_MODELS_URL",
        f"{fake_services.openrouter.url}/api/v1/models",
    )
    found = lineup_module.build_lineup(cfg, _StubClient())
    settings = launch.build_settings(
        cfg, _selection(cfg), found, fast=False, renderer=None
    )
    env = _env(settings)
    assert env["ANTHROPIC_DEFAULT_SONNET_MODEL_NAME"] == "Model C"
    assert env["ANTHROPIC_DEFAULT_FABLE_MODEL_NAME"] == "Gateway A"
    picker = settings["modelPicker"]
    assert isinstance(picker, dict)
    labels = {row["model"]: row["label"] for row in picker["options"]}
    assert labels["or/vendor-model-c"] == "Model C"
    assert labels["model-a"] == "Gateway A"


def test_generated_upper_effort_preserves_other_fields_for_same_model(
    cfg: Config,
) -> None:
    selection = _selection(cfg)
    extra = {
        "env": {"KEEP": "untouched"},
        "modelSettings": {
            "model-a": {
                "effortLevel": "low",
                "autoCompactWindow": 160000,
                "maxEffortLevel": "medium",
            },
            "another": {"effortLevel": "low"},
        },
    }
    original = json.dumps(extra, sort_keys=True)
    settings = launch.build_settings(
        cfg, selection, LINEUP, fast=False, renderer=None, extra=extra
    )
    block = settings["modelSettings"]
    assert isinstance(block, dict)
    assert block["model-a"] == {
        "effortLevel": "low",
        "autoCompactWindow": 160000,
        "maxEffortLevel": "xhigh",
    }
    assert block["another"] == {"effortLevel": "low"}
    assert _env(settings)["KEEP"] == "untouched"
    assert json.dumps(extra, sort_keys=True) == original


@pytest.mark.parametrize("saved", [None, "high"])
def test_empty_effort_message_does_not_promise_subscription_omission(
    saved: str | None,
) -> None:
    subscription = replace(LINEUP.models[0], efforts=())
    generic = replace(LINEUP.models[2], efforts=())
    subscription_text = launch._effort_text(saved, subscription)
    assert "订阅来源" in subscription_text
    assert "无法保证" in subscription_text
    assert "不发送档位" in launch._effort_text(saved, generic)
    assert "关闭推理" not in launch._effort_text(saved, generic)


def test_settings_model_settings(cfg: Config) -> None:
    model_settings = _settings(cfg)["modelSettings"]
    assert isinstance(model_settings, dict)
    assert model_settings["model-a"] == {"maxEffortLevel": "xhigh"}
    assert model_settings["or/vendor-model-c"] == {"maxEffortLevel": "high"}
    # 0.5 起不写逐模型的压缩窗口；档位为空或者取不到时没有条目
    assert set(model_settings) == {"model-a", "or/vendor-model-c"}
    assert "autoCompactWindow" not in json.dumps(model_settings)


def test_settings_helpers_and_statusline(cfg: Config) -> None:
    settings = _settings(cfg)
    helper = settings["apiKeyHelper"]
    assert isinstance(helper, str)
    assert helper.endswith("claudex-client-key")
    assert Path(helper).is_file()
    status_line = settings["statusLine"]
    assert isinstance(status_line, dict)
    assert status_line["type"] == "command"
    assert sys.executable in status_line["command"]
    # -P：不把当前目录放入 sys.path，当前目录里同名的包不会顶替安装的 claudex
    assert status_line["command"].endswith(" -P -m claudex.statusline")


def test_settings_main_claude_variables(cfg: Config, main_claude: MainClaude) -> None:
    env = _env(_settings(cfg))
    assert env["CLAUDEX_MAIN_CLAUDE_DIR"] == str(main_claude.dir.resolve())
    assert env["CLAUDEX_MAIN_CLAUDE_JSON"] == str(main_claude.json.resolve())


def test_settings_session_file_matches_record(cfg: Config) -> None:
    selection = _selection(cfg)
    settings = launch.build_settings(cfg, selection, LINEUP, fast=False, renderer=None)
    record = launch.build_record(
        selection, LINEUP, fast=False, renderer=None, extras=cfg.extras
    )
    settings_path, record_path = launch.write_session(settings, record)
    written = json.loads(settings_path.read_text(encoding="utf-8"))
    assert _env(written)["CLAUDEX_SESSION_FILE"] == str(record_path)


def test_session_epoch_is_passed_only_to_new_client_process(
    cfg: Config,
    roots: Roots,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    name = launch.SESSION_STARTED_ENV
    monkeypatch.setenv(name, "10")
    (roots.config / "claude.extra.json").write_text(
        json.dumps({"env": {name: "20"}}), encoding="utf-8"
    )
    monkeypatch.setattr(launch.time, "time", lambda: 30.0)
    assert launch._session_env(view.view_dir())[name] == "30.0"
    assert name not in _env(_settings(cfg))
    assert name not in launch.build_record(
        _selection(cfg), LINEUP, fast=False, renderer=None, extras=cfg.extras
    )


def test_settings_without_fast_no_tier_header(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-A: 1\nX-Claudex-Tier: fast")
    assert "ANTHROPIC_CUSTOM_HEADERS" not in _env(_settings(cfg))


def test_settings_fast_headers_from_inherited(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-A: 1\nX-Claudex-Tier: slow")
    headers = _env(_settings(cfg, fast=True))["ANTHROPIC_CUSTOM_HEADERS"]
    assert headers == "X-A: 1\nX-Claudex-Tier: fast"


@pytest.mark.parametrize("header", ["Authorization", "x-API-Key"])
@pytest.mark.parametrize("source", ["extra", "inherited"])
def test_auth_headers_rejected_before_start(
    ready: object,
    roots: Roots,
    monkeypatch: pytest.MonkeyPatch,
    fake_claude: FakeClaude,
    fake_gateway: FakeGateway,
    run_claudex: RunClaudex,
    source: str,
    header: str,
) -> None:
    del ready
    value = f"X-Keep: 1\n{header}: private-marker"
    if source == "extra":
        (roots.config / "claude.extra.json").write_text(
            json.dumps({"env": {"ANTHROPIC_CUSTOM_HEADERS": value}}), encoding="utf-8"
        )
    else:
        monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", value)
    result = run_claudex("--fast")
    assert result.returncode == 1
    error = result.stderr
    assert header.lower() in error.lower()
    assert "private-marker" not in error
    assert fake_gateway.requests() == []
    assert fake_claude.runs() == []
    assert not paths.sessions_dir().exists()


def test_settings_fast_headers_from_extra(
    cfg: Config, roots: Roots, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-Inherited: 1")
    (roots.config / "claude.extra.json").write_text(
        json.dumps({"env": {"ANTHROPIC_CUSTOM_HEADERS": "X-Extra: 2"}}), "utf-8"
    )
    headers = _env(_settings(cfg, fast=True))["ANTHROPIC_CUSTOM_HEADERS"]
    assert headers == "X-Extra: 2\nX-Claudex-Tier: fast"


@pytest.mark.parametrize("fast", [False, True])
def test_settings_reserved_fast_header_is_controlled_only_by_option(
    cfg: Config,
    roots: Roots,
    monkeypatch: pytest.MonkeyPatch,
    fast: bool,
) -> None:
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-Inherited: 1")
    (roots.config / "claude.extra.json").write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_CUSTOM_HEADERS": (
                        "X-Extra: 2\nx-claudex-tier: slow\nX-Claudex-Tier: fast"
                    ),
                }
            }
        ),
        encoding="utf-8",
    )
    headers = _env(_settings(cfg, fast=fast))["ANTHROPIC_CUSTOM_HEADERS"]
    assert headers == ("X-Extra: 2\nX-Claudex-Tier: fast" if fast else "X-Extra: 2")


def test_settings_extra_is_base(cfg: Config, roots: Roots) -> None:
    extra = {
        "cleanupPeriodDays": 30,
        "model": "ignored",
        "env": {"FROM_EXTRA": "1", "ANTHROPIC_BASE_URL": "ignored"},
    }
    (roots.config / "claude.extra.json").write_text(json.dumps(extra), "utf-8")
    settings = _settings(cfg)
    assert settings["cleanupPeriodDays"] == 30
    assert settings["model"] == "model-a"
    assert _env(settings)["FROM_EXTRA"] == "1"
    assert _env(settings)["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:18600"


def test_settings_no_available_models_or_overrides(cfg: Config) -> None:
    settings = _settings(cfg)
    assert "availableModels" not in settings
    assert "modelOverrides" not in settings


def test_settings_and_record_contain_no_keys(
    cfg: Config, write_keys: WriteKeys
) -> None:
    values = write_keys("or", "plan", "oa")
    selection = _selection(cfg)
    settings = launch.build_settings(cfg, selection, LINEUP, fast=True, renderer="r")
    record = launch.build_record(
        selection, LINEUP, fast=True, renderer="r", extras=cfg.extras
    )
    files = launch.write_session(settings, record)
    for path in files:
        text = path.read_text(encoding="utf-8")
        for value in values.values():
            assert value not in text


# --------------------------------------------------------------------------
# 记录文件


def test_record_contents(cfg: Config) -> None:
    record = launch.build_record(
        _selection(cfg), LINEUP, fast=True, renderer="my-renderer", extras="slots"
    )
    assert record["main"] == "model-a"
    assert record["fast"] is True
    assert record["renderer"] == "my-renderer"
    assert record["extras"] == "slots"
    assert record["models"]["or/vendor-model-c"] == {
        "name": "Vendor C",
        "source": "or",
        "source_type": "openrouter",
        "input_limit": 1050000,
        "efforts": ["low", "high"],
        "price": {
            "input": 0.000001,
            "output": 0.000004,
            "cache_read": 0.0000001,
            "cache_write": None,
        },
    }
    assert record["models"]["model-b"]["efforts"] is None
    assert record["models"]["plan/model-e"]["efforts"] == []


def test_record_main_by_ref(cfg: Config) -> None:
    record = launch.build_record(
        _selection(cfg, model="oa/model-h"),
        LINEUP,
        fast=False,
        renderer=None,
        extras="line",
    )
    assert record["main"] == "oa/model-h"


def _session_inputs(
    cfg: Config, *, fast: bool = False, renderer: str | None = None
) -> tuple[dict[str, object], launch.SessionRecord]:
    selection = _selection(cfg)
    settings = launch.build_settings(cfg, selection, LINEUP, fast=fast, renderer=None)
    record = launch.build_record(
        selection, LINEUP, fast=fast, renderer=renderer, extras="line"
    )
    return settings, record


def test_write_session_reuses_and_round_trips(cfg: Config) -> None:
    settings, record = _session_inputs(cfg)
    first = launch.write_session(settings, record)
    second = launch.write_session(settings, record)
    assert first == second
    assert sorted(p.name for p in paths.sessions_dir().iterdir()) == sorted(
        p.name for p in first
    )
    for path in first:
        assert path.parent == paths.sessions_dir()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert launch.load_record(first[1]) == record
    written = json.loads(first[0].read_text(encoding="utf-8"))
    del _env(written)["CLAUDEX_SESSION_FILE"]
    assert written == settings


def test_write_session_shared_digest(cfg: Config) -> None:
    settings_path, record_path = launch.write_session(*_session_inputs(cfg))
    digest = record_path.name.removesuffix(".record.json")
    assert len(digest) == 16
    assert record_path.name == f"{digest}.record.json"
    assert settings_path.name == f"{digest}.settings.json"


@pytest.mark.parametrize("change", ["settings", "record"])
def test_write_session_paths_follow_either_side(cfg: Config, change: str) -> None:
    first = launch.write_session(*_session_inputs(cfg))
    if change == "settings":
        settings, record = _session_inputs(cfg)
        settings["cleanupPeriodDays"] = 7
    else:
        settings, record = _session_inputs(cfg, renderer="other-renderer")
    second = launch.write_session(settings, record)
    assert second[0] != first[0]
    assert second[1] != first[1]


def test_settings_path_for(cfg: Config) -> None:
    settings_path, record_path = launch.write_session(*_session_inputs(cfg))
    assert launch.settings_path_for(record_path) == settings_path


def test_settings_path_for_rejects_other_names(tmp_path: Path) -> None:
    with pytest.raises(LaunchError):
        launch.settings_path_for(tmp_path / "record.json")


def test_write_session_removes_stale_files(cfg: Config) -> None:
    sessions = paths.ensure_private_dir(paths.sessions_dir())
    stale = sessions / "0000000000000000.settings.json"
    stale.write_text("{}", encoding="utf-8")
    recent = sessions / "0000000000000000.record.json"
    recent.write_text("{}", encoding="utf-8")
    other = sessions / "keep-me.profile.json"
    other.write_text("{}", encoding="utf-8")
    old_style = sessions / "keep-me.settings.json"
    old_style.write_text("{}", encoding="utf-8")
    stale_cost = sessions / "cost-1111111111111111.json"
    stale_cost.write_text("{}", encoding="utf-8")
    recent_cost = sessions / "cost-2222222222222222.json"
    recent_cost.write_text("{}", encoding="utf-8")
    old = time.time() - 8 * 86400
    for path in (stale, other, old_style, stale_cost):
        os.utime(path, (old, old))
    selection = _selection(cfg)
    launch.write_session(
        launch.build_settings(cfg, selection, LINEUP, fast=False, renderer=None),
        launch.build_record(
            selection, LINEUP, fast=False, renderer=None, extras="line"
        ),
    )
    assert not stale.exists()
    assert recent.exists()
    # 状态栏的费用结算文件同样按各自的修改时间清理
    assert not stale_cost.exists()
    assert recent_cost.exists()
    # 0.1 留下的文件由诊断处理，这里不动
    assert other.exists()
    assert old_style.exists()


@pytest.mark.parametrize("text", ["{bad", "[]", '{"main": 1}'])
def test_load_record_errors(tmp_path: Path, text: str) -> None:
    path = tmp_path / "record.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(LaunchError):
        launch.load_record(path)


def test_resolve_renderer(
    cfg: Config, write_config: WriteConfig, main_claude: MainClaude
) -> None:
    assert launch.resolve_renderer(cfg) is None
    settings_file = main_claude.dir / "settings.json"
    original = settings_file.read_bytes()
    try:
        doc = json.loads(original)
        doc["statusLine"] = {"type": "command", "command": "my-line --x"}
        settings_file.write_text(json.dumps(doc), encoding="utf-8")
        assert launch.resolve_renderer(cfg) == "my-line --x"
        with_renderer = config.load_config(
            write_config(SETTINGS_CONFIG + '[statusline]\nrenderer = "chosen"\n')
        )
        assert launch.resolve_renderer(with_renderer) == "chosen"
        settings_file.write_text("{bad", encoding="utf-8")
        assert launch.resolve_renderer(cfg) is None
    finally:
        settings_file.write_bytes(original)


@pytest.mark.parametrize("mode", [None, 0o600, 0o700])
def test_configured_claude_path_must_be_executable_file(
    mode: int | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate = tmp_path / "invalid-claude"
    if mode == 0o700:
        candidate.mkdir(mode=mode)
    elif mode is not None:
        candidate.touch(mode=mode)
    monkeypatch.setenv("CLAUDEX_CLAUDE_BIN", str(candidate))
    with pytest.raises(LaunchError, match="CLAUDEX_CLAUDE_BIN"):
        launch.claude_binary()


def test_claude_binary_is_fake(fake_claude: FakeClaude) -> None:
    assert launch.claude_binary() == fake_claude.path


def test_claude_binary_missing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("CLAUDEX_CLAUDE_BIN")
    empty = tmp_path / "empty-path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    with pytest.raises(LaunchError):
        launch.claude_binary()


# --------------------------------------------------------------------------
# 启动（子进程）

LAUNCH_CONFIG = """
default_profile = "main"

[gateway]
port = {port}

[sources.sub]
type = "codex"

[sources.oa]
type = "openai"
base_url = "https://example.invalid/v1"
models = ["model-h"]

[sources.spare]
type = "anthropic"
base_url = "https://example.invalid/anthropic"
models = ["model-s"]

[models."oa/model-h"]
context = 1000000

[models."spare/model-s"]
context = 1000000

# spare 只在 menu 里，不占任何位置：它的 key 有问题不拦启动
[profiles.main]
main = "sub/model-a"
fable = "sub/model-a"
opus = "sub/model-b"
sonnet = "sub/model-a"
haiku = "oa/model-h"
menu = ["sub", "oa", "spare"]

[profiles.side]
main = "oa/model-h"
fable = "oa/model-h"
opus = "oa/model-h"
sonnet = "oa/model-h"
haiku = "oa/model-h"
menu = ["spare"]
"""


@pytest.fixture
def ready(
    write_config: WriteConfig,
    write_keys: WriteKeys,
    fake_gateway: FakeGateway,
    roots: Roots,
    main_claude: MainClaude,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """一套可以启动的环境：配置、key、数据目录、假网关的模型定义与继承来的变量。"""
    write_config(LAUNCH_CONFIG.format(port=free_port()))
    write_keys("oa")
    (roots.data / "auth").mkdir(mode=0o700, parents=True)
    fake_gateway.set_data(
        {
            "definitions": {
                "codex": [
                    definition("model-a", context_length=1000000),
                    definition("model-b", context_length=968000),
                ]
            }
        }
    )
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-key-inherited-placeholder")
    monkeypatch.setenv("ANTHROPIC_MODEL", "inherited")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "fake-key-inherited-token-placeholder")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://example.invalid/inherited")
    monkeypatch.setenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "123")
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-Keep: 1\nX-Claudex-Tier: fast")
    monkeypatch.setenv("CLAUDEX_SESSION_FILE", "/nonexistent")
    before = (main_claude.dir / "settings.json").read_bytes()
    yield None
    assert (main_claude.dir / "settings.json").read_bytes() == before


def _run(run_claudex: RunClaudex, *args: str) -> tuple[int, str, str]:
    result = run_claudex(*args)
    return result.returncode, result.stdout, result.stderr


def test_launch_keeps_independent_login_and_splits_old_runtime(
    ready: object,
    run_claudex: RunClaudex,
    fake_claude: FakeClaude,
    main_claude: MainClaude,
) -> None:
    _warm(run_claudex, fake_claude)
    directory = view.view_dir()
    login = directory / view.CREDENTIALS_NAME
    login.unlink()
    login.write_text("synthetic-independent-login", encoding="utf-8")
    login_file = login.stat()
    shared = directory / ".last-update-result.json"
    target = main_claude.dir / shared.name
    target.write_text("synthetic-old-shared-state", encoding="utf-8")
    shared.symlink_to(target)
    snapshot = main_claude.snapshot()
    for _ in range(2):
        code, _out, err = _run(run_claudex)
        assert code == 0, err
        assert not shared.is_symlink()
        assert not login.is_symlink()
        assert login.stat() == login_file
        assert "合并" not in err
    assert len(fake_claude.runs()) == 3
    assert main_claude.snapshot() == snapshot
    del ready


def test_relative_root_survives_child_directory_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CLAUDEX_STATE_DIR", "relative-state")
    env = launch._session_env(tmp_path / "view")
    child = tmp_path / "child"
    child.mkdir()
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            (
                "from claudex.paths import state_dir; import sys; "
                "sys.stdout.write(str(state_dir()))"
            ),
        ],
        cwd=child,
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
    )
    assert result.stdout == str(tmp_path / "relative-state")


def test_launch_execs_claude(
    ready: object,
    run_claudex: RunClaudex,
    fake_claude: FakeClaude,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setenv("CLAUDEX_SESSION_STARTED_AT", "1700000000")
    before = time.time()
    code, _out, err = _run(run_claudex, "--", "--resume", "--model", "x")
    assert code == 0, err
    (run,) = fake_claude.runs()
    argv = run["argv"]
    assert isinstance(argv, list)
    assert argv[0] == "--settings"
    assert argv[2:] == ["--resume", "--model", "x"]
    env = run["env"]
    assert isinstance(env, dict)
    assert env["CLAUDE_CONFIG_DIR"] == str(view.view_dir())
    assert run["cwd"] == str(work)
    started = "CLAUDEX_SESSION_STARTED_AT"
    assert started in env
    assert before <= float(env[started]) <= time.time()
    settings_path = Path(argv[1])
    record_path = Path(
        json.loads(settings_path.read_text())["env"]["CLAUDEX_SESSION_FILE"]
    )
    for file in (settings_path, record_path):
        content = file.read_text()
        assert started not in content
        assert env[started] not in content
    assert run["cleared_env_present"] == []
    # 使用者自己设的压缩窗口照传（设计 1.1 第 11 条）
    assert env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "123"
    assert run["custom_headers_preserved"] is True
    for name in paths.ROOT_ENVS:
        assert env[name] == os.environ[name]
    settings = run["settings"]
    assert isinstance(settings, dict)
    assert settings["model"] == "model-a"
    assert settings["env"]["CLAUDEX_SESSION_FILE"].startswith(str(paths.sessions_dir()))
    assert (view.view_dir() / "CLAUDE.md").is_symlink()
    del ready


def test_launch_fast(
    ready: object, run_claudex: RunClaudex, fake_claude: FakeClaude
) -> None:
    code, _out, err = _run(run_claudex, "--fast")
    assert code == 0, err
    settings = fake_claude.runs()[0]["settings"]
    assert isinstance(settings, dict)
    assert (
        settings["env"]["ANTHROPIC_CUSTOM_HEADERS"] == "X-Keep: 1\nX-Claudex-Tier: fast"
    )
    assert "--fast 只向" not in err
    assert "已请求 Codex Fast" in err
    del ready


def test_launch_fast_note_when_main_not_codex(
    ready: object, run_claudex: RunClaudex
) -> None:
    code, _out, err = _run(run_claudex, "--fast", "--model", "oa/model-h")
    assert code == 0, err
    assert "--fast" in err
    del ready


def _assert_not_started(fake_claude: FakeClaude) -> None:
    assert fake_claude.runs() == []


def _warm(run_claudex: RunClaudex, fake_claude: FakeClaude) -> None:
    """先成功启动一次，使网关配置已是最新：之后级别的改动不改写网关配置，
    启动不必等待新的模型出现在清单里（那段等待的时限是真实的 10 秒）。"""
    code, _out, err = _run(run_claudex)
    assert code == 0, err
    assert len(fake_claude.runs()) == 1


@pytest.fixture
def failed_launch(monkeypatch: pytest.MonkeyPatch, instant_lineup_clock: None) -> None:
    """错误路径在进程内验证；意外进入 exec 时报告测试失败。"""
    del instant_lineup_clock

    def unexpected_exec(*_args: object) -> None:
        pytest.fail("预期启动失败，却进入了 exec")

    monkeypatch.setattr(launch.os, "execve", unexpected_exec)


@pytest.mark.usefixtures("failed_launch")
def test_launch_tier_missing_from_lineup(
    ready: object,
    run_claudex: RunClaudex,
    fake_claude: FakeClaude,
    roots: Roots,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _warm(run_claudex, fake_claude)
    config_file = roots.config / "claudex.toml"
    text = config_file.read_text(encoding="utf-8")
    config_file.write_text(
        text.replace('opus = "sub/model-b"', 'opus = "sub/model-bb"'), "utf-8"
    )
    assert cli.main([]) == 1
    err = capsys.readouterr().err
    assert "opus" in err
    assert "sub/model-bb" in err
    assert "sub/model-b" in err.replace("sub/model-bb", "")
    assert "--opus" in err
    assert len(fake_claude.runs()) == 1
    del ready


def test_launch_unusable_slot_aborts_without_waiting(
    ready: object,
    run_claudex: RunClaudex,
    fake_claude: FakeClaude,
    roots: Roots,
    fake_gateway: FakeGateway,
) -> None:
    """haiku 的直连模型没有 context：启动中止，不为这个位置轮询。"""
    _warm(run_claudex, fake_claude)
    config_file = roots.config / "claudex.toml"
    text = config_file.read_text(encoding="utf-8")
    config_file.write_text(
        text.replace('[models."oa/model-h"]\ncontext = 1000000\n', ""), "utf-8"
    )
    before = len(fake_gateway.requests())
    code, _out, err = _run(run_claudex)
    assert code == 1
    assert [e.get("path") for e in fake_gateway.requests()[before:]].count(
        "/v1/models"
    ) == 2
    assert "profile main 的 haiku 键" in err
    assert "oa/model-h" in err
    assert "无法取得" in err
    assert "context" in err
    assert "不在清单里" not in err
    assert len(fake_claude.runs()) == 1
    del ready


def test_insufficient_limit_never_waits_for_empty_competitor(
    ready: object, failed_launch: None, fake_gateway: FakeGateway
) -> None:
    del ready, failed_launch
    path = paths.config_file()
    path.write_text(path.read_text().replace("context = 1000000", "context = 800000"))
    fake_gateway.set_data(
        {
            "definitions": {"codex": [definition("oa/model-h")]},
            "startup": {"/v8/management/credentials/models": [{"models": []}]},
        }
    )
    assert cli.main(["--all", "oa/model-h"]) == 1
    assert (
        sum(
            e.get("path") == "/v8/management/credentials"
            for e in fake_gateway.requests()
        )
        == 1
    )


def test_launch_waits_for_model_after_rewrite(
    ready: object,
    run_claudex: RunClaudex,
    fake_claude: FakeClaude,
    roots: Roots,
) -> None:
    _warm(run_claudex, fake_claude)
    config_file = roots.config / "claudex.toml"
    text = config_file.read_text(encoding="utf-8")
    text = text.replace('models = ["model-h"]', 'models = ["model-h", "model-new"]')
    text = text.replace('haiku = "oa/model-h"', 'haiku = "oa/model-new"', 1)
    text += '\n[models."oa/model-new"]\ncontext = 1000000\n'
    config_file.write_text(text, encoding="utf-8")
    code, _out, err = _run(run_claudex)
    assert code == 0, err
    settings = fake_claude.runs()[1]["settings"]
    assert isinstance(settings, dict)
    assert settings["env"]["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "oa/model-new"
    del ready


@pytest.mark.usefixtures("failed_launch")
def test_launch_model_option_missing_from_lineup(
    ready: object,
    run_claudex: RunClaudex,
    fake_claude: FakeClaude,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _warm(run_claudex, fake_claude)
    assert cli.main(["--model", "sub/model-zz"]) == 1
    err = capsys.readouterr().err
    assert "sub/model-zz" in err
    assert "--model" in err
    assert len(fake_claude.runs()) == 1
    del ready


def _save_in_session(model: str) -> None:
    """扮演会话里 /model 回车保存：把 model 写入视图目录的用户设置。"""
    path = view.view_dir() / "settings.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["model"] = model
    path.write_text(json.dumps(document), encoding="utf-8")


def _main_of(fake_claude: FakeClaude, index: int) -> object:
    settings = fake_claude.runs()[index]["settings"]
    assert isinstance(settings, dict)
    return settings["model"]


def test_launch_saved_main_used_next_time(
    ready: object, run_claudex: RunClaudex, fake_claude: FakeClaude
) -> None:
    """刚保存的选择在紧接着的下一次启动就生效，此后一直生效；读出之后视图里不再有它。"""
    _warm(run_claudex, fake_claude)
    assert _main_of(fake_claude, 0) == "model-a"
    _save_in_session("model-b")
    code, _out, err = _run(run_claudex)
    assert code == 0, err
    assert _main_of(fake_claude, 1) == "model-b"
    assert profiles.read()["main"] == profiles.Remembered("sub/model-b", "sub/model-a")
    saved = json.loads((view.view_dir() / "settings.json").read_text(encoding="utf-8"))
    assert "model" not in saved
    code, _out, err = _run(run_claudex)
    assert code == 0, err
    assert _main_of(fake_claude, 2) == "model-b"
    code, _out, err = _run(run_claudex, "--model", "haiku")
    assert code == 0, err
    assert _main_of(fake_claude, 3) == "oa/model-h"
    del ready


def test_cold_launch_waits_for_required_slots_and_recovers_saved_candidate(
    ready: object,
    run_claudex: RunClaudex,
    fake_claude: FakeClaude,
    fake_gateway: FakeGateway,
) -> None:
    del ready
    cfg = config.load_config(paths.config_file())
    render.sync(cfg, lineup_module.static_metadata(cfg))
    profiles.remember("main", "sub/model-c", "sub/model-a")
    early = {"data": [{"id": "oa/model-h"}]}
    fake_gateway.set_data(
        {
            "startup": {"/v1/models": [early, early]},
            "definitions": {
                "codex": [
                    definition("model-a"),
                    definition("model-b"),
                    definition("model-c"),
                ]
            },
        }
    )
    assert not paths.definitions_cache_file().exists()
    code, _out, err = _run(run_claudex)
    assert code == 0, err
    assert _main_of(fake_claude, 0) == "model-c"
    assert "取自上次保存" in err


def test_launch_checks_late_collision_before_exec(
    ready: object,
    run_claudex: RunClaudex,
    fake_claude: FakeClaude,
    fake_gateway: FakeGateway,
) -> None:
    del ready
    endpoint = "/v8/management/credentials/models"
    fake_gateway.set_data(
        {
            "startup": {endpoint: [{"models": []}]},
            "definitions": {"codex": [definition("oa/model-h")]},
        }
    )
    code, _, err = _run(run_claudex, "--all", "oa/model-h")
    assert (code, fake_claude.runs()) == (1, [])
    assert "来源冲突" in err
    assert sum(e.get("path") == endpoint for e in fake_gateway.requests()) == 2


def test_menu_omits_prefixed_id_shared_by_unconfigured_subscription(
    ready: object,
    run_claudex: RunClaudex,
    fake_claude: FakeClaude,
    fake_gateway: FakeGateway,
) -> None:
    del ready
    file = paths.config_file()
    text = file.read_text(encoding="utf-8")
    file.write_text(
        text.replace('models = ["model-h"]', 'models = ["model-h", "model-new"]')
        + '\n[models."oa/model-new"]\ncontext = 1000000\n',
        encoding="utf-8",
    )
    fake_gateway.set_data(
        {
            "definitions": {
                "codex": [definition("model-a"), definition("model-b")],
                "antigravity": [definition("oa/model-new")],
            }
        }
    )
    code, _out, err = _run(run_claudex)
    assert code == 0, err
    settings = fake_claude.runs()[0]["settings"]
    assert isinstance(settings, dict)
    picker = settings["modelPicker"]
    assert "oa/model-new" not in str(picker)
    assert "oa/model-h" in str(picker)


def test_sign_in_required_blocks_only_the_registered_target(
    ready: object,
    run_claudex: RunClaudex,
    fake_claude: FakeClaude,
    fake_gateway: FakeGateway,
) -> None:
    del ready
    path = paths.config_file()
    text = path.read_text(encoding="utf-8").replace(
        'opus = "sub/model-b"', 'opus = "sub/model-a"'
    )
    path.write_text(text, encoding="utf-8")
    _warm(run_claudex, fake_claude)
    _save_in_session("model-b")
    unavailable = credential("codex", "1", "a@example.invalid", requires_sign_in=True)
    healthy = credential("codex", "2", "b@example.invalid")
    fake_gateway.set_data(
        {
            "definitions": {"codex": [definition("model-a"), definition("model-b")]},
            "credentials": [unavailable, healthy],
            "registrations": {
                str(unavailable["name"]): ["model-b"],
                str(healthy["name"]): ["model-a"],
            },
        }
    )
    code, out, err = _run(run_claudex, "models", "sub", "--json")
    assert code == 0, err
    assert [item["ref"] for item in json.loads(out)["models"]] == ["sub/model-a"]
    code, _, err = _run(run_claudex, "--all", "sub/model-b")
    assert code == 1
    assert "凭据" in err
    assert len(fake_claude.runs()) == 1
    code, _, err = _run(run_claudex)
    assert code == 0, err
    assert profiles.read() == {}
    assert _main_of(fake_claude, 1) == "model-a"
    settings = fake_claude.runs()[1]["settings"]
    assert isinstance(settings, dict)
    assert "model-b" not in str(settings["modelPicker"])
    profiles.remember("main", "sub/model-b", "sub/model-a")
    code, _, err = _run(run_claudex)
    assert code == 0, err
    assert _main_of(fake_claude, 2) == "model-a"
    assert profiles.read()["main"].model == "sub/model-b"


def test_saved_model_from_colliding_registration_is_not_recorded(
    ready: object,
    run_claudex: RunClaudex,
    fake_claude: FakeClaude,
    fake_gateway: FakeGateway,
) -> None:
    del ready
    file = paths.config_file()
    text = file.read_text(encoding="utf-8")
    file.write_text(
        text.replace('opus = "sub/model-b"', 'opus = "sub/model-a"'), encoding="utf-8"
    )
    _warm(run_claudex, fake_claude)
    _save_in_session("model-b")
    fake_gateway.set_data(
        {
            "definitions": {
                "codex": [definition("model-a"), definition("model-b")],
                "antigravity": [definition("model-b")],
            }
        }
    )
    code, _out, err = _run(run_claudex)
    assert code == 0, err
    assert profiles.read() == {}
    assert "来源冲突" in err
    assert _main_of(fake_claude, 1) == "model-a"
    settings = fake_claude.runs()[1]["settings"]
    assert isinstance(settings, dict)
    assert "model-b" not in str(settings["modelPicker"])


def test_launch_saved_tier_name_not_remembered(
    ready: object, run_claudex: RunClaudex, fake_claude: FakeClaude
) -> None:
    _warm(run_claudex, fake_claude)
    _save_in_session("opus")
    code, _out, err = _run(run_claudex)
    assert code == 0, err
    assert "级别名" in err
    assert profiles.read() == {}
    assert _main_of(fake_claude, 1) == "model-a"
    del ready


def test_launch_remembered_missing_from_lineup_falls_back(
    ready: object,
    run_claudex: RunClaudex,
    fake_claude: FakeClaude,
    roots: Roots,
    fake_gateway: FakeGateway,
) -> None:
    """配置已改写时，也不为唯一缺失的可选主模型额外轮询。"""
    _warm(run_claudex, fake_claude)
    config_file = roots.config / "claudex.toml"
    text = config_file.read_text(encoding="utf-8")
    text = text.replace('models = ["model-h"]', 'models = ["model-h", "model-new"]')
    text += '\n[models."oa/model-new"]\ncontext = 1000000\n'
    config_file.write_text(text, encoding="utf-8")
    # model-zz 在定义的缓存里（于是 menu 的 sub 含有它），但不在网关的 /v1/models 里
    _cache_definitions({"codex": ["model-a", "model-b", "model-zz"]})
    profiles.remember("main", "sub/model-zz", "sub/model-a")
    before = len(fake_gateway.requests())
    code, _out, err = _run(run_claudex)
    assert code == 0, err
    # 新增带前缀的模型要先核对旧路由。改写后只检查一次健康状态、取一轮清单。
    assert [e.get("path") for e in fake_gateway.requests()[before:]] == [
        "/v1/models",
        "/v8/management/credentials",
        "/v8/management/credentials/models",
        "/v1/models",
        "/v1/models",
        "/v8/management/routing/model-definitions/codex",
        "/v8/management/credentials",
        "/v8/management/credentials/models",
    ]
    assert "sub/model-zz" in err
    assert _main_of(fake_claude, 1) == "model-a"
    assert profiles.read()["main"].model == "sub/model-zz"
    assert "当前不在清单里" in err
    del ready


def _launch_line(err: str) -> str:
    return next(line for line in err.splitlines() if "claudex：本次启动使用 " in line)


def test_launch_prints_one_line(
    ready: object, run_claudex: RunClaudex, fake_claude: FakeClaude
) -> None:
    """每次启动打印一行：profile、主模型及来由、为这个主模型保存过的推理强度。"""
    code, _out, err = _run(run_claudex)
    assert code == 0, err
    line = _launch_line(err)
    assert line == (
        "claudex：本次启动使用 profile main，主模型 sub/model-a（取自 main），"
        "推理强度为默认值"
    )
    path = view.view_dir() / "settings.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["modelSettings"] = {"model-b": {"effortLevel": "low"}}
    document["model"] = "model-b"
    path.write_text(json.dumps(document), encoding="utf-8")
    code, _out, err = _run(run_claudex)
    assert code == 0, err
    line = _launch_line(err)
    assert "主模型 sub/model-b（取自上次保存）" in line
    assert line.endswith("，推理强度 low")
    code, _out, err = _run(run_claudex, "--model", "haiku")
    assert code == 0, err
    assert "主模型 oa/model-h（取自启动选项）" in _launch_line(err)
    assert len(fake_claude.runs()) == 3
    del ready


def test_launch_line_states_fast(
    ready: object, run_claudex: RunClaudex, fake_claude: FakeClaude
) -> None:
    """带 --fast 时启动那一行以“已请求 Codex Fast”结尾，不带时不写 Fast。"""
    code, _out, err = _run(run_claudex, "--fast")
    assert code == 0, err
    assert _launch_line(err).endswith("，已请求 Codex Fast")
    code, _out, err = _run(run_claudex)
    assert code == 0, err
    assert "Fast" not in _launch_line(err)
    assert len(fake_claude.runs()) == 2
    del ready


class _Execd(Exception):  # noqa: N818  用例里代替 exec 的信号，不是错误
    """替身 `os.execve` 抛出它，使进程内的启动在 exec 处停下。"""


def test_launch_sync_records_save_made_after_start_read(
    ready: object, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """launch 把同步前的再读接到 view.sync 上。启动开头读出之后、同步之前
    另一场会话保存的模型，在同步时记下（进程内运行启动，exec 换成替身）。"""
    cfg = config.load_config(paths.config_file())
    real_sync = view.sync

    def sync(
        *,
        lock_timeout: float = view.VIEW_LOCK_TIMEOUT,
        before_rewrite: Callable[[str | None], None] | None = None,
    ) -> view.SyncReport:
        # 另一场会话在这次启动读出之后回车保存了 model-b
        if not (view.view_dir() / "settings.json").exists():
            real_sync()
        path = view.view_dir() / "settings.json"
        document = json.loads(path.read_text(encoding="utf-8"))
        document["model"] = "model-b"
        path.write_text(json.dumps(document), encoding="utf-8")
        return real_sync(lock_timeout=lock_timeout, before_rewrite=before_rewrite)

    def execve(*_args: object) -> None:
        raise _Execd

    monkeypatch.setattr(view, "sync", sync)
    monkeypatch.setattr(launch.os, "execve", execve)
    selection = launch.resolve_selection(
        cfg, profile=None, model=None, overrides={}, all_ref=None
    )
    with pytest.raises(_Execd):
        launch.launch(cfg, selection, fast=False, claude_args=[], saved_at_start=None)
    assert profiles.read()["main"].model == "sub/model-b"
    assert _view_model() is None
    capsys.readouterr()
    del ready


def test_launch_line_shows_effort_after_rewrite(
    ready: object, run_claudex: RunClaudex, fake_claude: FakeClaude
) -> None:
    """保存的档位换算之后不同时写成“保存值→实际值”。

    model-b 的定义只支持 low、medium、high，保存的 max 实际发 high。
    """
    _warm(run_claudex, fake_claude)
    path = view.view_dir() / "settings.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["modelSettings"] = {"model-b": {"effortLevel": "max"}}
    path.write_text(json.dumps(document), encoding="utf-8")
    code, _out, err = _run(run_claudex, "--model", "opus")
    assert code == 0, err
    assert "推理强度 max→high" in _launch_line(err)
    del ready


def test_launch_unreadable_records_starts_from_main(
    ready: object, run_claudex: RunClaudex, fake_claude: FakeClaude
) -> None:
    _warm(run_claudex, fake_claude)
    path = paths.profiles_file()
    path.write_text("{bad", encoding="utf-8")
    _save_in_session("model-b")
    code, _out, err = _run(run_claudex)
    assert code == 0, err
    assert str(path) in err
    assert _main_of(fake_claude, 1) == "model-a"
    assert path.read_text(encoding="utf-8") == "{bad"
    del ready


SIDE_SPARE = """
[profiles.spare-main]
main = "spare/model-s"
fable = "sub/model-a"
opus = "sub/model-a"
sonnet = "sub/model-a"
haiku = "sub/model-a"
menu = ["sub"]
"""


def test_launch_remembered_used_while_main_lacks_key(
    ready: object, run_claudex: RunClaudex, fake_claude: FakeClaude, roots: Roots
) -> None:
    """记住的主模型被采用：profile 的 main 所在来源缺 key 也照常启动。"""
    _warm(run_claudex, fake_claude)
    config_file = roots.config / "claudex.toml"
    config_file.write_text(
        config_file.read_text(encoding="utf-8") + SIDE_SPARE, encoding="utf-8"
    )
    profiles.remember("spare-main", "sub/model-b", "spare/model-s")
    code, _out, err = _run(run_claudex, "--profile", "spare-main")
    assert code == 0, err
    assert _main_of(fake_claude, 1) == "model-b"
    del ready


@pytest.mark.usefixtures("failed_launch")
def test_launch_dropped_candidate_and_main_lacks_key_aborts(
    ready: object,
    run_claudex: RunClaudex,
    fake_claude: FakeClaude,
    roots: Roots,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """候选因为不在清单里被丢下、main 所在来源缺 key：中止。"""
    _warm(run_claudex, fake_claude)
    config_file = roots.config / "claudex.toml"
    config_file.write_text(
        config_file.read_text(encoding="utf-8") + SIDE_SPARE, encoding="utf-8"
    )
    _cache_definitions({"codex": ["model-a", "model-b", "model-zz"]})
    profiles.remember("spare-main", "sub/model-zz", "spare/model-s")
    assert cli.main(["--profile", "spare-main"]) == 1
    assert "claudex key set spare" in capsys.readouterr().err
    assert len(fake_claude.runs()) == 1
    del ready


def test_launch_option_unknown_source(
    ready: object, run_claudex: RunClaudex, fake_claude: FakeClaude, roots: Roots
) -> None:
    code, _out, err = _run(run_claudex, "--opus", "nosuch/model-x")
    assert code == 2
    assert "nosuch" in err
    _assert_not_started(fake_claude)
    assert not paths.gateway_config_file().exists()
    del ready, roots


def test_launch_profile_with_all(
    ready: object, run_claudex: RunClaudex, fake_claude: FakeClaude
) -> None:
    code, _out, err = _run(run_claudex, "--profile", "side", "--all", "sub/model-b")
    assert code == 0, err
    settings = fake_claude.runs()[0]["settings"]
    assert isinstance(settings, dict)
    assert settings["env"]["ANTHROPIC_DEFAULT_FABLE_MODEL"] == "model-b"
    del ready


def test_launch_unknown_profile(
    ready: object, run_claudex: RunClaudex, fake_claude: FakeClaude
) -> None:
    code, _out, err = _run(run_claudex, "--profile", "nope")
    assert code == 2
    assert "main" in err
    assert "side" in err
    _assert_not_started(fake_claude)
    del ready


def test_launch_option_source_without_key_aborts(
    ready: object, run_claudex: RunClaudex, fake_claude: FakeClaude
) -> None:
    """启动选项给出的模型所在来源缺少 key 时中止（spare 只在 menu 里时不中止）。"""
    code, _out, err = _run(run_claudex, "--sonnet", "spare/model-s")
    assert code == 1
    assert "claudex key set spare" in err
    _assert_not_started(fake_claude)
    del ready


def test_config_error_before_any_request(
    ready: object,
    run_claudex: RunClaudex,
    fake_claude: FakeClaude,
    fake_gateway: FakeGateway,
    write_config: WriteConfig,
) -> None:
    write_config(LAUNCH_CONFIG.format(port=free_port()) + "colour = 1\n")
    code, _out, err = _run(run_claudex)
    assert code == 1
    assert "colour" in err
    assert fake_gateway.requests() == []
    assert not paths.gateway_config_file().exists()
    _assert_not_started(fake_claude)
    del ready


def _forbid_exec(monkeypatch: pytest.MonkeyPatch) -> None:
    """进程内调用启动时，不让它以 exec 换掉测试进程；走到 exec 就让用例失败。"""

    def refuse(*args: object) -> None:
        del args
        pytest.fail("启动走到了 exec")

    monkeypatch.setattr(os, "execve", refuse)


# 写错的片段：文件名、内容、报错里应有的文字
BAD_FRAGMENTS = [
    ("gateway.extra.yaml", "debug: [unclosed\n", "gateway.extra.yaml"),
    (
        "gateway.extra.yaml",
        "api-keys:\n  openai-compatibility:\n    - name: oa\n",
        "'oa'",
    ),
    ("claude.extra.json", "{not json\n", "claude.extra.json"),
]


@pytest.mark.parametrize(("name", "text", "expected"), BAD_FRAGMENTS)
def test_fragment_checked_before_metadata(
    ready: object,
    roots: Roots,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
    text: str,
    expected: str,
) -> None:
    # 取元数据可能在线取 OpenRouter 目录；片段的错误要在这之前报出
    (roots.config / name).write_text(text, encoding="utf-8")
    called: list[object] = []

    def record_call(*args: object, **kwargs: object) -> dict[str, object]:
        called.append((args, kwargs))
        return {}

    monkeypatch.setattr(lineup_module, "static_metadata", record_call)
    _forbid_exec(monkeypatch)
    assert cli.main([]) == 1
    assert expected in capsys.readouterr().err
    assert called == []
    del ready


@pytest.mark.parametrize(("name", "text", "expected"), BAD_FRAGMENTS)
def test_fragment_error_before_any_request(
    ready: object,
    run_claudex: RunClaudex,
    fake_claude: FakeClaude,
    fake_gateway: FakeGateway,
    roots: Roots,
    name: str,
    text: str,
    expected: str,
) -> None:
    (roots.config / name).write_text(text, encoding="utf-8")
    code, _out, err = _run(run_claudex)
    assert code == 1
    assert expected in err
    assert fake_gateway.requests() == []
    assert not paths.gateway_config_file().exists()
    _assert_not_started(fake_claude)
    del ready


@pytest.mark.parametrize("present_not_executable", [False, True])
def test_client_key_helper_checked(
    ready: object,
    fake_gateway: FakeGateway,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    present_not_executable: bool,
) -> None:
    # 不在（False）或在而不可执行（True）时，会话里的每个请求都取不到 key；启动时就报错
    helper = tmp_path / "helper-dir" / "claudex-client-key"
    if present_not_executable:
        helper.parent.mkdir()
        helper.write_text("#!/bin/sh\n", encoding="utf-8")
        helper.chmod(0o644)
    monkeypatch.setattr(launch, "client_key_helper", lambda: helper)
    _forbid_exec(monkeypatch)
    assert cli.main([]) == 1
    assert str(helper) in capsys.readouterr().err
    assert fake_gateway.requests() == []
    del ready


@pytest.mark.usefixtures("instant_lineup_clock")
@pytest.mark.parametrize("broken", ["mode", "format"])
def test_unused_source_with_bad_key_skipped(
    ready: object,
    run_claudex: RunClaudex,
    fake_claude: FakeClaude,
    roots: Roots,
    broken: str,
) -> None:
    # 这次启动没有用到的来源（spare 只在 profile 的 menu 里）：不中止启动，从网关配置里
    # 略去，由诊断以 warn 报告并给出改正的命令
    spare = roots.config / "keys" / "spare.key"
    if broken == "mode":
        spare.write_text("fake-key-spare-placeholder\n", encoding="utf-8")
        spare.chmod(0o644)
    else:
        spare.write_text("fake-key spare placeholder\n", encoding="utf-8")
        spare.chmod(0o600)
    code, _out, err = _run(run_claudex)
    assert code == 0, err
    assert len(fake_claude.runs()) == 1
    document = yaml.safe_load(paths.gateway_config_file().read_text(encoding="utf-8"))
    names = [
        entry["name"] for group in document["api-keys"].values() for entry in group
    ]
    assert "oa" in names
    assert "spare" not in names
    findings = [
        f for f in doctor.run(paths.config_file(), fix=False) if str(spare) in f.message
    ]
    assert findings
    assert all(f.level == "warn" for f in findings)
    expected = "chmod 600" if broken == "mode" else "claudex key set spare"
    assert any(expected in (f.fix or "") for f in findings)
    assert all("placeholder" not in f"{f.message} {f.fix}" for f in findings)
    del ready


@pytest.mark.parametrize("broken", ["mode", "format"])
def test_used_source_with_bad_key_aborts(
    ready: object,
    run_claudex: RunClaudex,
    fake_claude: FakeClaude,
    fake_gateway: FakeGateway,
    roots: Roots,
    broken: str,
) -> None:
    """haiku 级别的默认在来源 oa 上：key 的权限或格式不正确时，在网关启动之前中止。"""
    used = roots.config / "keys" / "oa.key"
    if broken == "mode":
        used.chmod(0o644)
    else:
        used.write_text("fake-key oa placeholder\n", encoding="utf-8")
    code, _out, err = _run(run_claudex)
    assert code == 1
    assert str(used) in err
    assert fake_gateway.requests() == []
    _assert_not_started(fake_claude)
    del ready


def test_launch_missing_key_of_used_source(
    ready: object, run_claudex: RunClaudex, fake_claude: FakeClaude, roots: Roots
) -> None:
    (roots.config / "keys" / "oa.key").unlink()
    code, _out, err = _run(run_claudex)
    assert code == 1
    assert "claudex key set oa" in err
    _assert_not_started(fake_claude)
    del ready


def test_launch_without_gateway_binary(
    ready: object, run_claudex: RunClaudex, fake_claude: FakeClaude
) -> None:
    paths.gateway_link().unlink()
    code, _out, err = _run(run_claudex)
    assert code == 1
    assert "claudex gateway install" in err
    _assert_not_started(fake_claude)
    del ready


def test_launch_unused_source_without_key_ok(
    ready: object, run_claudex: RunClaudex, fake_claude: FakeClaude
) -> None:
    code, _out, err = _run(run_claudex)
    assert code == 0, err
    assert len(fake_claude.runs()) == 1
    del ready


@pytest.mark.parametrize("missing", ["data", "auth"])
def test_launch_without_data_dir(
    ready: object,
    run_claudex: RunClaudex,
    fake_claude: FakeClaude,
    roots: Roots,
    missing: str,
) -> None:
    (roots.data / "auth").rmdir()
    if missing == "data":
        roots.data.rmdir()
    code, _out, err = _run(run_claudex)
    assert code == 1
    assert "claudex init" in err
    _assert_not_started(fake_claude)
    del ready


def test_launch_without_claude_on_path(
    ready: object,
    run_claudex: RunClaudex,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("CLAUDEX_CLAUDE_BIN")
    empty = tmp_path / "empty-path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    code, _out, err = _run(run_claudex)
    assert code == 1
    assert "claude" in err
    _assert_not_started(fake_claude)
    del ready


def test_launch_main_settings_unparsable(
    ready: object,
    run_claudex: RunClaudex,
    fake_claude: FakeClaude,
    main_claude: MainClaude,
) -> None:
    path = main_claude.dir / "settings.json"
    original = path.read_bytes()
    path.write_text("{not json", encoding="utf-8")
    try:
        code, _out, err = _run(run_claudex)
    finally:
        path.write_bytes(original)
    assert code == 1
    assert str(path) in err
    _assert_not_started(fake_claude)
    del ready


def test_launch_main_dir_missing(
    ready: object,
    run_claudex: RunClaudex,
    fake_claude: FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    missing = tmp_path / "no-claude-config"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(missing))
    code, _out, err = _run(run_claudex)
    assert code == 1
    assert str(missing) in err
    assert not missing.exists()
    _assert_not_started(fake_claude)
    del ready


PLACEHOLDER = "VISIBLE-PLACEHOLDER-VALUE"


def test_launch_notes_for_stranded_and_dropped(
    ready: object,
    run_claudex: RunClaudex,
    main_claude: MainClaude,
) -> None:
    code, _out, err = _run(run_claudex)
    assert code == 0, err
    assert "doctor" not in err
    target = view.view_dir()
    (target / "CLAUDE.md").unlink()
    (target / "CLAUDE.md").write_text("view copy\n", encoding="utf-8")
    doc = json.loads((target / "settings.json").read_text(encoding="utf-8"))
    doc["permissions"] = PLACEHOLDER
    (target / "settings.json").write_text(json.dumps(doc), encoding="utf-8")
    # 使用者在两次启动之间也改了同一个键；用例结束之前改回
    main_file = main_claude.dir / "settings.json"
    original = main_file.read_bytes()
    main_doc = json.loads(original)
    main_doc["permissions"] = {"allow": [f"{PLACEHOLDER}-MAIN"]}
    main_file.write_text(json.dumps(main_doc), encoding="utf-8")
    try:
        code, _out, err = _run(run_claudex)
    finally:
        main_file.write_bytes(original)
    assert code == 0, err
    stranded_lines = [line for line in err.splitlines() if "CLAUDE.md" in line]
    assert stranded_lines
    assert "permissions" in err
    assert PLACEHOLDER not in err
    del ready


def test_launch_note_for_reset(ready: object, run_claudex: RunClaudex) -> None:
    code, _out, err = _run(run_claudex)
    assert code == 0, err
    (view.view_dir() / "settings.synced.json").unlink()
    code, _out, err = _run(run_claudex)
    assert code == 0, err
    assert "doctor" in err
    del ready


def test_launch_keys_not_in_session_files(
    ready: object, run_claudex: RunClaudex
) -> None:
    code, _out, err = _run(run_claudex)
    assert code == 0, err
    for path in paths.sessions_dir().iterdir():
        text = path.read_text(encoding="utf-8")
        for secret in (CLIENT_KEY, MANAGEMENT_KEY, "fake-oa-key"):
            assert secret not in text
    del ready
