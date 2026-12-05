"""`claudex.lineup`：模型的清单与元数据，两份缓存与三层的回退。

网关一侧用 `GatewayClient` 的替身给出 `/v1/models` 与模型定义（网关是外部的依赖），
OpenRouter 目录由进程内的假服务给出。
"""

import copy
import json
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import cast

import pytest

from claudex import config, lineup, paths
from claudex.gateway.client import GatewayClient
from claudex.lineup import Price
from claudex.output import GatewayError
from fake_gateway import definition, image_definition
from fake_services import OPENROUTER_CATALOG, FakeServices

type WriteConfig = Callable[[str], Path]

PROFILE = """
[profiles.main]
main = "sub/model-a"
fable = "sub/model-a"
opus = "sub/model-a"
sonnet = "sub/model-a"
haiku = "sub/model-a"
"""

CODEX_DEFINITIONS = [
    definition(
        "model-a",
        display_name="Model A",
        context_length=400000,
        levels=["none", "low", "medium", "high", "xhigh"],
    ),
    definition("model-b", context_length=None, thinking=None),
    definition("model-x-1", thinking={"levels": []}),
    definition("model-x-2"),
    image_definition("model-image"),
    definition("model-mixed", outputs=["text", "image"], context_length=None),
]


class StubClient(GatewayClient):
    """网关客户端的替身：固定的 `/v1/models` 与模型定义，可以让定义的请求失败。"""

    def __init__(
        self,
        models: list[str],
        definitions: Mapping[str, list[dict[str, object]]],
        *,
        fail_definitions: bool = False,
    ) -> None:
        super().__init__(1, "x" * 64, "y" * 64)
        self._models = models
        self._definitions = definitions
        self._fail = fail_definitions
        self.definition_calls = 0

    def models(self) -> list[str]:
        return list(self._models)

    def model_definitions(self, channel: str) -> list[dict[str, object]]:
        self.definition_calls += 1
        if self._fail:
            raise GatewayError("模拟的失败")
        return list(self._definitions.get(channel, []))


ALL_CODEX_IDS = [
    "model-a",
    "model-b",
    "model-x-1",
    "model-x-2",
    "model-image",
    "model-mixed",
]


@pytest.fixture
def catalog(
    fake_services: FakeServices, monkeypatch: pytest.MonkeyPatch
) -> FakeServices:
    """让 OpenRouter 目录指到假服务，并登记一份目录。"""
    fake_services.openrouter.reply("GET", "/api/v1/models", OPENROUTER_CATALOG)
    monkeypatch.setattr(
        lineup, "OPENROUTER_MODELS_URL", f"{fake_services.openrouter.url}/api/v1/models"
    )
    return fake_services


def _catalog_requests(services: FakeServices) -> int:
    return sum(1 for r in services.openrouter.requests if r.path == "/api/v1/models")


def _config(write_config: WriteConfig, sources: str, extra: str = "") -> config.Config:
    return config.load_config(write_config(sources + extra + PROFILE))


def _refs(result: lineup.Lineup) -> list[str]:
    return [model.ref for model in result.models]


# --------------------------------------------------------------------------
# 订阅来源


def test_subscription_text_models_only(write_config: WriteConfig) -> None:
    cfg = _config(write_config, '[sources.sub]\ntype = "codex"\n')
    client = StubClient(ALL_CODEX_IDS, {"codex": CODEX_DEFINITIONS})
    result = lineup.build_lineup(cfg, client)
    assert _refs(result) == [
        "sub/model-a",
        "sub/model-b",
        "sub/model-x-1",
        "sub/model-x-2",
    ]
    assert result.origins["sub"] == "live"


def test_subscription_metadata_from_definitions(write_config: WriteConfig) -> None:
    cfg = _config(write_config, '[sources.sub]\ntype = "codex"\n')
    client = StubClient(ALL_CODEX_IDS, {"codex": CODEX_DEFINITIONS})
    result = lineup.build_lineup(cfg, client)
    model = result.get("sub/model-a")
    assert model is not None
    assert model.name == "Model A"
    assert model.context == 400000
    assert model.efforts == ("low", "medium", "high", "xhigh")
    assert model.gateway_id == "model-a"
    assert model.upstream_id == "model-a"
    assert model.source == "sub"
    assert model.source_type == "codex"
    assert model.price is None
    assert model.input is None
    assert model.behaves_as is None


def test_subscription_price_from_config(
    write_config: WriteConfig, catalog: FakeServices
) -> None:
    del catalog
    extra = '[models."sub/model-a"]\ncatalog = "vendor/model-f"\n'
    cfg = _config(write_config, '[sources.sub]\ntype = "codex"\n', extra)
    client = StubClient(ALL_CODEX_IDS, {"codex": CODEX_DEFINITIONS})
    model = lineup.build_lineup(cfg, client).get("sub/model-a")
    assert model is not None
    assert model.price == Price(0.000001, 0.000004, 0.0000001, 0.00000125)
    # 分数与单价取自同一个目录条目
    assert model.intelligence == 55


def test_subscription_missing_metadata(write_config: WriteConfig) -> None:
    cfg = _config(write_config, '[sources.sub]\ntype = "codex"\n')
    client = StubClient(ALL_CODEX_IDS, {"codex": CODEX_DEFINITIONS})
    result = lineup.build_lineup(cfg, client)
    plain = result.get("sub/model-b")
    assert plain is not None
    assert (plain.context, plain.efforts) == (None, None)
    empty_levels = result.get("sub/model-x-1")
    assert empty_levels is not None
    assert empty_levels.efforts is None


def test_subscription_explicit_models(write_config: WriteConfig) -> None:
    cfg = _config(
        write_config, '[sources.sub]\ntype = "codex"\nmodels = ["model-b", "model-a"]\n'
    )
    client = StubClient(ALL_CODEX_IDS, {"codex": CODEX_DEFINITIONS})
    assert _refs(lineup.build_lineup(cfg, client)) == ["sub/model-b", "sub/model-a"]


def test_subscription_exclude_wildcard(write_config: WriteConfig) -> None:
    cfg = _config(
        write_config, '[sources.sub]\ntype = "codex"\nexclude = ["model-x-*"]\n'
    )
    client = StubClient(ALL_CODEX_IDS, {"codex": CODEX_DEFINITIONS})
    assert _refs(lineup.build_lineup(cfg, client)) == ["sub/model-a", "sub/model-b"]


def test_intersection_with_gateway_models(write_config: WriteConfig) -> None:
    cfg = _config(
        write_config,
        '[sources.sub]\ntype = "codex"\nmodels = ["model-a", "model-gone"]\n',
    )
    client = StubClient(["model-a"], {"codex": CODEX_DEFINITIONS})
    result = lineup.build_lineup(cfg, client)
    assert _refs(result) == ["sub/model-a"]
    assert result.missing == ("sub/model-gone",)


def test_definitions_fall_back_to_cache(write_config: WriteConfig) -> None:
    cfg = _config(write_config, '[sources.sub]\ntype = "codex"\n')
    lineup.build_lineup(cfg, StubClient(ALL_CODEX_IDS, {"codex": CODEX_DEFINITIONS}))
    failing = StubClient(ALL_CODEX_IDS, {}, fail_definitions=True)
    result = lineup.build_lineup(cfg, failing, refresh=True)
    assert result.origins["sub"] == "cache"
    model = result.get("sub/model-a")
    assert model is not None
    assert model.context == 400000


def test_definitions_old_cache_still_used(write_config: WriteConfig) -> None:
    cfg = _config(write_config, '[sources.sub]\ntype = "codex"\n')
    lineup.build_lineup(cfg, StubClient(ALL_CODEX_IDS, {"codex": CODEX_DEFINITIONS}))
    _age_cache(paths.definitions_cache_file(), days=30)
    failing = StubClient(ALL_CODEX_IDS, {}, fail_definitions=True)
    result = lineup.build_lineup(cfg, failing)
    assert result.origins["sub"] == "cache"
    assert "sub/model-a" in _refs(result)


def test_definitions_no_cache_is_none(write_config: WriteConfig) -> None:
    cfg = _config(write_config, '[sources.sub]\ntype = "codex"\n')
    failing = StubClient(ALL_CODEX_IDS, {}, fail_definitions=True)
    result = lineup.build_lineup(cfg, failing)
    assert result.origins["sub"] == "none"
    assert result.models == ()


def test_definitions_fresh_cache_not_refetched(write_config: WriteConfig) -> None:
    cfg = _config(write_config, '[sources.sub]\ntype = "codex"\n')
    client = StubClient(ALL_CODEX_IDS, {"codex": CODEX_DEFINITIONS})
    lineup.build_lineup(cfg, client)
    lineup.build_lineup(cfg, client)
    assert client.definition_calls == 1
    second = lineup.build_lineup(cfg, client)
    assert second.origins["sub"] == "cache"
    lineup.build_lineup(cfg, client, refresh=True)
    assert client.definition_calls == 2


def test_definitions_stale_cache_refetched(write_config: WriteConfig) -> None:
    cfg = _config(write_config, '[sources.sub]\ntype = "codex"\n')
    client = StubClient(ALL_CODEX_IDS, {"codex": CODEX_DEFINITIONS})
    lineup.build_lineup(cfg, client)
    _age_cache(paths.definitions_cache_file(), days=2)
    result = lineup.build_lineup(cfg, client)
    assert client.definition_calls == 2
    assert result.origins["sub"] == "live"


def test_without_client_uses_cache_only(write_config: WriteConfig) -> None:
    cfg = _config(
        write_config, '[sources.sub]\ntype = "codex"\nmodels = ["model-a", "model-q"]\n'
    )
    lineup.build_lineup(cfg, StubClient(ALL_CODEX_IDS, {"codex": CODEX_DEFINITIONS}))
    result = lineup.build_lineup(cfg, None)
    assert result.origins["sub"] == "cache"
    assert _refs(result) == ["sub/model-a", "sub/model-q"]
    assert result.missing == ()


# --------------------------------------------------------------------------
# 通用来源与 OpenRouter 目录


OR_SOURCE = """
[sources.sub]
type = "codex"

[sources.or]
type = "openrouter"
models = [
    "vendor/model-c",
    "vendor/model-d:floor",
    "vendor/model-n",
    "vendor/model-m",
    "vendor/model-z",
    "vendor/model-unknown",
]
"""

OR_IDS = [
    "or/vendor-model-c",
    "or/vendor-model-d:floor",
    "or/vendor-model-n",
    "or/vendor-model-m",
    "or/vendor-model-z",
    "or/vendor-model-unknown",
]


def _or_lineup(
    write_config: WriteConfig, extra: str = "", *, refresh: bool = False
) -> lineup.Lineup:
    cfg = _config(write_config, OR_SOURCE, extra)
    client = StubClient(OR_IDS, {})
    return lineup.build_lineup(cfg, client, refresh=refresh)


def test_openrouter_metadata(write_config: WriteConfig, catalog: FakeServices) -> None:
    result = _or_lineup(write_config)
    assert result.origins["or"] == "live"
    model = result.get("or/vendor/model-c")
    assert model is not None
    assert model.gateway_id == "or/vendor-model-c"
    assert model.name == "Vendor: Model C"
    assert model.context == 200000
    assert model.efforts == ("low", "medium", "high")
    assert model.price == Price(0.000001, 0.000004, 0.0000001, 0.00000125)
    assert model.intelligence == 61
    del catalog


def test_openrouter_variant_price_and_missing_cache_prices(
    write_config: WriteConfig, catalog: FakeServices
) -> None:
    model = _or_lineup(write_config).get("or/vendor/model-d:floor")
    assert model is not None
    assert model.gateway_id == "or/vendor-model-d:floor"
    assert model.price == Price(0.000002, 0.00001, None, None)
    assert model.efforts == ("low", "medium", "high", "xhigh", "max")
    # 条目带 benchmarks 而智能指数是 null：没有分数
    assert model.intelligence is None
    del catalog


@pytest.mark.parametrize(
    "ref", ["or/vendor/model-n", "or/vendor/model-m", "or/vendor/model-z"]
)
def test_openrouter_unknown_efforts(
    write_config: WriteConfig, catalog: FakeServices, ref: str
) -> None:
    model = _or_lineup(write_config).get(ref)
    assert model is not None
    assert model.efforts is None
    del catalog


def test_openrouter_entry_not_in_catalog(
    write_config: WriteConfig, catalog: FakeServices
) -> None:
    model = _or_lineup(write_config).get("or/vendor/model-unknown")
    assert model is not None
    assert model.name == "vendor/model-unknown"
    assert (model.context, model.efforts, model.price) == (None, None, None)
    del catalog


def test_catalog_fresh_cache_not_refetched(
    write_config: WriteConfig, catalog: FakeServices
) -> None:
    _or_lineup(write_config)
    second = _or_lineup(write_config)
    assert _catalog_requests(catalog) == 1
    assert second.origins["or"] == "cache"
    _or_lineup(write_config, refresh=True)
    assert _catalog_requests(catalog) == 2


def test_catalog_stale_cache_refetched(
    write_config: WriteConfig, catalog: FakeServices
) -> None:
    _or_lineup(write_config)
    _age_cache(paths.openrouter_cache_file(), days=2)
    assert _or_lineup(write_config).origins["or"] == "live"
    assert _catalog_requests(catalog) == 2


def test_readonly_writes_no_cache_and_skips_catalog(
    write_config: WriteConfig, catalog: FakeServices
) -> None:
    cfg = _config(write_config, OR_SOURCE)
    client = StubClient([*OR_IDS, *ALL_CODEX_IDS], {"codex": CODEX_DEFINITIONS})
    lineup.build_lineup(cfg, client)
    _age_cache(paths.openrouter_cache_file(), days=2)
    _age_cache(paths.definitions_cache_file(), days=2)
    before = {
        path: path.read_bytes()
        for path in (paths.openrouter_cache_file(), paths.definitions_cache_file())
    }
    result = lineup.build_lineup(cfg, client, readonly=True)
    lineup.static_metadata(cfg, readonly=True)
    # 目录不在线取，旧的缓存照用；模型定义照常向网关查询，但不写缓存
    assert _catalog_requests(catalog) == 1
    assert client.definition_calls == 2
    assert {path: path.read_bytes() for path in before} == before
    assert (result.origins["or"], result.origins["sub"]) == ("cache", "live")
    model = result.get("or/vendor/model-c")
    assert model is not None
    assert model.price is not None


def test_catalog_failure_uses_cache(
    write_config: WriteConfig, catalog: FakeServices
) -> None:
    _or_lineup(write_config)
    _age_cache(paths.openrouter_cache_file(), days=30)
    catalog.openrouter.reply("GET", "/api/v1/models", {"error": "down"}, status=500)
    result = _or_lineup(write_config)
    assert result.origins["or"] == "cache"
    model = result.get("or/vendor/model-c")
    assert model is not None
    assert model.context == 200000


def test_catalog_failure_without_cache(
    write_config: WriteConfig, catalog: FakeServices
) -> None:
    catalog.openrouter.reply("GET", "/api/v1/models", {"error": "down"}, status=500)
    result = _or_lineup(write_config)
    assert result.origins["or"] == "none"
    model = result.get("or/vendor/model-c")
    assert model is not None
    assert (model.name, model.context, model.efforts, model.price) == (
        "vendor/model-c",
        None,
        None,
        None,
    )


def test_catalog_cache_keeps_only_used_fields(
    write_config: WriteConfig, catalog: FakeServices
) -> None:
    _or_lineup(write_config)
    stored = json.loads(paths.openrouter_cache_file().read_text(encoding="utf-8"))
    entry = stored["models"]["vendor/model-c"]
    assert set(entry) == {"name", "context", "efforts", "price", "intelligence"}
    assert entry["intelligence"] == 61
    assert stored["models"]["vendor/model-n"]["intelligence"] is None
    assert "description" not in json.dumps(stored)
    assert not [p.name for p in paths.cache_dir().iterdir() if p.name.startswith(".")]
    del catalog


def _strip_scores(path: Path) -> None:
    """把目录的缓存改写成没有分数字段的旧格式，抓取时间保持新鲜。"""
    stored = json.loads(path.read_text(encoding="utf-8"))
    for entry in stored["models"].values():
        del entry["intelligence"]
    stored["fetched_at"] = time.time()
    path.write_text(json.dumps(stored), encoding="utf-8")


def test_old_format_catalog_cache_is_stale(
    write_config: WriteConfig, catalog: FakeServices
) -> None:
    """没有分数字段的旧格式缓存当作过期：即使抓取时间新鲜也在线重取。"""
    _or_lineup(write_config)
    _strip_scores(paths.openrouter_cache_file())
    result = _or_lineup(write_config)
    assert _catalog_requests(catalog) == 2
    assert result.origins["or"] == "live"
    model = result.get("or/vendor/model-c")
    assert model is not None
    assert model.intelligence == 61


def test_old_format_catalog_cache_used_offline(
    write_config: WriteConfig, catalog: FakeServices
) -> None:
    """在线取不到时旧格式的缓存仍可使用，只是没有分数。"""
    _or_lineup(write_config)
    _strip_scores(paths.openrouter_cache_file())
    catalog.openrouter.reply("GET", "/api/v1/models", {"error": "down"}, status=500)
    result = _or_lineup(write_config)
    assert result.origins["or"] == "cache"
    model = result.get("or/vendor/model-c")
    assert model is not None
    assert model.price is not None
    assert model.intelligence is None


def test_scores_only_from_integer_index(
    write_config: WriteConfig, catalog: FakeServices
) -> None:
    """缺 artificial_analysis 一组、组不是对象、指数是字符串或浮点：都没有分数。"""
    payload = copy.deepcopy(OPENROUTER_CATALOG)
    entries = {
        cast("dict[str, object]", e)["id"]: cast("dict[str, object]", e)
        for e in cast("list[object]", payload["data"])
    }
    entries["vendor/model-c"]["benchmarks"] = {"artificial_analysis": [61]}
    entries["vendor/model-n"]["benchmarks"] = {"design_arena": []}
    entries["vendor/model-m"]["benchmarks"] = {
        "artificial_analysis": {"intelligence_index": "61"}
    }
    entries["vendor/model-z"]["benchmarks"] = {
        "artificial_analysis": {"intelligence_index": 61.5}
    }
    catalog.openrouter.reply("GET", "/api/v1/models", payload)
    result = _or_lineup(write_config)
    for ref in ("or/vendor/model-c", "or/vendor/model-n", "or/vendor/model-m"):
        model = result.get(ref)
        assert model is not None
        assert model.intelligence is None, ref
    model_z = result.get("or/vendor/model-z")
    assert model_z is not None
    assert model_z.intelligence is None


def test_cached_definition_ids(write_config: WriteConfig) -> None:
    """定义缓存里各订阅通道的 id；只读缓存，没有缓存时为空。"""
    assert lineup.cached_definition_ids() == {}
    assert not paths.definitions_cache_file().exists()
    cfg = _config(write_config, '[sources.sub]\ntype = "codex"\n')
    lineup.build_lineup(cfg, StubClient(ALL_CODEX_IDS, {"codex": CODEX_DEFINITIONS}))
    before = paths.definitions_cache_file().read_bytes()
    ids = lineup.cached_definition_ids()
    assert set(ids) == {"codex"}
    # C4R-4：与清单同一口径，只收文本模型（不收 model-image 与 model-mixed）
    assert ids["codex"] == frozenset({"model-a", "model-b", "model-x-1", "model-x-2"})
    assert paths.definitions_cache_file().read_bytes() == before


def test_no_catalog_request_when_not_needed(
    write_config: WriteConfig, catalog: FakeServices
) -> None:
    cfg = _config(write_config, '[sources.sub]\ntype = "codex"\n')
    lineup.build_lineup(cfg, StubClient(ALL_CODEX_IDS, {"codex": CODEX_DEFINITIONS}))
    assert _catalog_requests(catalog) == 0


GENERIC = """
[sources.sub]
type = "codex"

[sources.oa]
type = "openai"
base_url = "https://example.invalid/v1"
models = ["model-h", "team/model-i"]

[sources.plan]
type = "anthropic"
base_url = "https://example.invalid/anthropic"
models = ["model-e"]
"""


def test_generic_without_external_data(write_config: WriteConfig) -> None:
    cfg = _config(write_config, GENERIC)
    client = StubClient(["oa/model-h", "oa/team-model-i", "plan/model-e"], {})
    result = lineup.build_lineup(cfg, client)
    assert _refs(result) == ["oa/model-h", "oa/team/model-i", "plan/model-e"]
    model = result.get("oa/team/model-i")
    assert model is not None
    assert model.gateway_id == "oa/team-model-i"
    assert (model.name, model.context, model.efforts, model.price) == (
        "team/model-i",
        None,
        None,
        None,
    )
    # 直连来源不写 catalog 就没有目录条目：没有费用，也没有分数
    assert model.intelligence is None
    assert result.origins["oa"] == "none"
    assert result.by_gateway_id("plan/model-e") == result.get("plan/model-e")
    assert result.get("oa/nothing") is None
    assert result.by_gateway_id("nothing") is None


# --------------------------------------------------------------------------
# 配置里的例外


OVERRIDES = """
[models."or/vendor/model-c"]
name = "Custom C"
context = 32000
efforts = []

[models."oa/model-h"]
efforts = ["high", "low"]
catalog = "vendor/model-f"
input = ["text", "image"]
behaves_as = "claude-model-alpha"

[models."sub/model-a"]
context = 100000
efforts = ["medium"]
name = "Sub A"
"""


def test_overrides_take_precedence(
    write_config: WriteConfig, catalog: FakeServices
) -> None:
    sources = OR_SOURCE + GENERIC.replace('[sources.sub]\ntype = "codex"\n', "")
    cfg = _config(write_config, sources, OVERRIDES)
    client = StubClient(
        [*OR_IDS, "oa/model-h", "oa/team-model-i", "plan/model-e", *ALL_CODEX_IDS],
        {"codex": CODEX_DEFINITIONS},
    )
    result = lineup.build_lineup(cfg, client)
    model_c = result.get("or/vendor/model-c")
    assert model_c is not None
    assert (model_c.name, model_c.context, model_c.efforts) == ("Custom C", 32000, ())
    model_h = result.get("oa/model-h")
    assert model_h is not None
    assert model_h.efforts == ("low", "high")
    assert model_h.price == Price(0.000001, 0.000004, 0.0000001, 0.00000125)
    assert model_h.input == ("text", "image")
    assert model_h.behaves_as == "claude-model-alpha"
    model_a = result.get("sub/model-a")
    assert model_a is not None
    assert (model_a.name, model_a.context, model_a.efforts) == (
        "Sub A",
        100000,
        ("medium",),
    )
    del catalog


def test_static_metadata(write_config: WriteConfig, catalog: FakeServices) -> None:
    sources = OR_SOURCE + GENERIC.replace('[sources.sub]\ntype = "codex"\n', "")
    cfg = _config(write_config, sources, OVERRIDES)
    meta = lineup.static_metadata(cfg)
    assert set(meta) == {
        "or/vendor/model-c",
        "or/vendor/model-d:floor",
        "or/vendor/model-n",
        "or/vendor/model-m",
        "or/vendor/model-z",
        "or/vendor/model-unknown",
        "oa/model-h",
        "oa/team/model-i",
        "plan/model-e",
    }
    assert meta["or/vendor/model-c"] == lineup.StaticMeta("Custom C", 32000, (), None)
    assert meta["or/vendor/model-d:floor"].efforts == (
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    )
    assert meta["or/vendor/model-d:floor"].context == 1000000
    assert meta["oa/model-h"] == lineup.StaticMeta(
        None, None, ("low", "high"), ("text", "image")
    )
    assert meta["plan/model-e"] == lineup.StaticMeta(None, None, None, None)
    del catalog


def test_gateway_id_for(write_config: WriteConfig) -> None:
    cfg = _config(write_config, GENERIC)
    assert lineup.gateway_id_for(cfg.sources["oa"], "team/model-i") == "oa/team-model-i"
    assert lineup.gateway_id_for(cfg.sources["sub"], "model-a") == "model-a"


# --------------------------------------------------------------------------
# 缓存的写入


def test_cache_writes_are_atomic_and_private(
    write_config: WriteConfig, catalog: FakeServices
) -> None:
    sources = OR_SOURCE
    cfg = _config(write_config, sources)
    lineup.build_lineup(
        cfg, StubClient([*OR_IDS, *ALL_CODEX_IDS], {"codex": CODEX_DEFINITIONS})
    )
    names = sorted(p.name for p in paths.cache_dir().iterdir())
    assert names == ["model-definitions.json", "openrouter-models.json"]
    assert paths.cache_dir().stat().st_mode & 0o777 == 0o700
    del catalog


def _age_cache(path: Path, *, days: float) -> None:
    """把缓存里记下的取得时刻往前推。"""
    stored = json.loads(path.read_text(encoding="utf-8"))
    past = time.time() - days * 86400
    if "fetched_at" in stored:
        stored["fetched_at"] = past
    for channel in stored.get("channels", {}).values():
        channel["fetched_at"] = past
    path.write_text(json.dumps(stored), encoding="utf-8")
