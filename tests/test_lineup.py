"""`claudex.lineup`：模型的清单与元数据，两份缓存与三层的回退。

网关一侧用 `GatewayClient` 的替身给出 `/v1/models` 与模型定义（网关是外部的依赖），
OpenRouter 目录由进程内的假服务给出。
"""

import copy
import json
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from types import SimpleNamespace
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
        context_length=1000000,
        levels=["none", "low", "medium", "high", "xhigh"],
    ),
    definition("model-b", thinking=None),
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


def test_registration_keeps_empty_sibling_and_skips_disabled() -> None:
    calls: list[str] = []

    class Client(StubClient):
        def registered_model_ids(self, name: str) -> frozenset[str]:
            calls.append(name)
            return frozenset() if name == "empty" else frozenset({"model-a"})

    client = Client([], {})
    files = [
        {"provider": "codex", "id": "empty"},
        {"provider": "codex", "name": "full", "quota_blocked": True},
        {"provider": "antigravity", "name": "off", "status": "disabled"},
    ]
    result = lineup.registered_providers(client, files)
    assert calls == ["empty", "full"]
    assert result != lineup.registered_providers(client, files[1:])
    assert result.empty_providers == {"codex"}
    assert result.providers == {"model-a": {"codex": True}}
    assert not lineup.registered_providers(client, []).empty_providers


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
    assert model.context == 1000000 - lineup.RESERVE_DEFAULT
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
    assert plain.efforts is None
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
    assert model.context == 1000000 - lineup.RESERVE_DEFAULT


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


def test_definitions_fresh_cache_is_replaced_by_live_result(
    write_config: WriteConfig,
) -> None:
    cfg = _config(write_config, '[sources.sub]\ntype = "codex"\n')
    lineup.build_lineup(cfg, StubClient(ALL_CODEX_IDS, {"codex": CODEX_DEFINITIONS}))
    client = StubClient(
        ["model-a"], {"codex": [definition("model-a", display_name="Live")]}
    )
    second = lineup.build_lineup(cfg, client)
    assert client.definition_calls == 1
    assert second.origins["sub"] == "live"
    (model,) = second.models
    assert model.name == "Live"
    assert lineup.cached_definition_ids() == {"codex": frozenset({"model-a"})}


def test_first_round_protects_only_incomplete_channel(
    write_config: WriteConfig,
) -> None:
    cfg = _config(
        write_config,
        '[sources.sub]\ntype = "codex"\n[sources.ag]\ntype = "antigravity"\n',
    )
    routes = ["model-a", "model-b", "model-g"]
    lineup.build_lineup(
        cfg,
        StubClient(
            routes,
            {
                "codex": [definition("model-a"), definition("model-b")],
                "antigravity": [definition("model-g", display_name="Old")],
            },
        ),
    )
    seen: list[lineup.Lineup] = []

    def assess(found: lineup.Lineup) -> lineup.WaitDecision:
        seen.append(found)
        return lineup.WaitDecision(False, frozenset({"codex"}))

    found = lineup.wait_for_lineup(
        cfg,
        StubClient(
            routes,
            {
                "codex": [],
                "antigravity": [definition("model-g", display_name="New")],
            },
        ),
        deadline=time.monotonic() + 1,
        assess=assess,
    )
    assert seen == [found]
    assert found.defined == {
        "codex": frozenset(),
        "antigravity": frozenset({"model-g"}),
    }
    assert found.origins["sub"] == "live"
    assert found.get("sub/model-a") is None
    cached = lineup.build_lineup(cfg, None)
    assert cached.get("sub/model-a") is not None
    antigravity = cached.get("ag/model-g")
    assert antigravity is not None
    assert antigravity.name == "New"


def test_wait_timeout_preserves_definition_still_routed(
    write_config: WriteConfig,
    monkeypatch: pytest.MonkeyPatch,
    catalog: FakeServices,
) -> None:
    cfg = _config(write_config, OR_SOURCE)
    routes = [*OR_IDS, "model-a", "model-b"]
    lineup.build_lineup(
        cfg,
        StubClient(routes, {"codex": [definition("model-a"), definition("model-b")]}),
    )
    clock = [0.0]

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    monkeypatch.setattr(
        lineup,
        "time",
        SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep, time=time.time),
    )
    client = StubClient(routes, {"codex": [definition("model-a")]})
    rounds: list[lineup.Lineup] = []

    def assess(found: lineup.Lineup) -> lineup.WaitDecision:
        rounds.append(found)
        return lineup.WaitDecision(True, frozenset())

    found = lineup.wait_for_lineup(
        cfg, client, deadline=0.3, assess=assess, refresh=True
    )
    assert client.definition_calls == len(rounds) == 2
    assert rounds[-1] is found
    assert found.get("sub/model-b") is None
    assert lineup.cached_definition_ids()["codex"] == frozenset({"model-a", "model-b"})
    assert _catalog_requests(catalog) == 2


@pytest.mark.usefixtures("instant_lineup_clock")
@pytest.mark.parametrize("other_missing", [False, True])
def test_wait_does_not_retry_a_failed_management_endpoint(
    write_config: WriteConfig,
    other_missing: bool,
) -> None:
    cfg = _config(
        write_config,
        '[sources.sub]\ntype = "codex"\n[sources.ag]\ntype = "antigravity"\n',
    )
    requests: list[str] = []

    class Client(StubClient):
        """一个管理端点返回失败，另一个成功并可逐步登记。"""

        def model_definitions(self, channel: str) -> list[dict[str, object]]:
            requests.append(channel)
            if channel == "codex":
                raise GatewayError("模拟的 HTTP 401")
            if other_missing and requests.count(channel) == 1:
                return []
            return [definition("model-g")]

    wanted = ("sub/model-a", "ag/model-g")
    found = lineup.wait_for_lineup(
        cfg,
        Client(["model-a", "model-g"], {}),
        deadline=lineup.time.monotonic() + 2 * lineup.LINEUP_POLL,
        assess=lambda current: lineup.assess_registration(cfg, current, wanted),
    )
    assert requests == ["codex", *(["antigravity"] * (2 if other_missing else 1))]
    assert found.origins["sub"] == "none"
    assert found.get("ag/model-g") is not None


@pytest.mark.usefixtures("instant_lineup_clock")
def test_wait_writes_identical_channel_cache_only_once(
    write_config: WriteConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _config(write_config, '[sources.sub]\ntype = "codex"\n')
    routes = iter([[], ["model-a"]])
    writes: list[Path] = []
    actual_write = lineup._write_json

    class Client(StubClient):
        """定义已齐全，目标路由在第二轮出现。"""

        def models(self) -> list[str]:
            return next(routes)

    def record(path: Path, content: Mapping[str, object]) -> None:
        writes.append(path)
        actual_write(path, content)

    monkeypatch.setattr(lineup, "_write_json", record)
    client = Client([], {"codex": [definition("model-a")]})
    found = lineup.wait_for_lineup(
        cfg,
        client,
        deadline=time.monotonic() + 1,
        assess=lambda current: lineup.assess_registration(
            cfg, current, ("sub/model-a",)
        ),
    )
    assert found.get("sub/model-a") is not None
    assert client.definition_calls == 2
    assert writes == [paths.definitions_cache_file()]


def test_stable_empty_definitions_replace_cache(write_config: WriteConfig) -> None:
    cfg = _config(write_config, '[sources.sub]\ntype = "codex"\n')
    lineup.build_lineup(
        cfg, StubClient(["model-a"], {"codex": [definition("model-a")]})
    )
    found = lineup.build_lineup(cfg, StubClient([], {"codex": []}))
    assert found.defined == {"codex": frozenset()}
    assert lineup.cached_definition_ids() == {"codex": frozenset()}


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
        write_config,
        '[sources.sub]\ntype = "codex"\nmodels = ["model-a", "model-q"]\n',
        '[models."sub/model-q"]\ncontext = 1000000\n',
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
    assert model.name == "Model C"
    assert model.context == 1050000 - lineup.RESERVE_DEFAULT
    assert model.efforts == ("low", "medium", "high")
    assert model.price == Price(0.000001, 0.000004, 0.0000001, 0.00000125)
    assert model.intelligence == 61
    del catalog


def test_directory_and_cache_preserve_independent_valid_prices(
    write_config: WriteConfig,
    catalog: FakeServices,
) -> None:
    catalog.openrouter.reply(
        "GET",
        "/api/v1/models",
        {
            "data": [
                {
                    "id": "vendor/model-c",
                    "context_length": 1000000,
                    "pricing": {
                        "prompt": "0",
                        "completion": "NaN",
                        "input_cache_read": "-0.001",
                        "input_cache_write": "0.000002",
                    },
                }
            ]
        },
    )
    for origin in ("live", "cache"):
        found = _or_lineup(write_config)
        assert found.origins["or"] == origin
        model = found.get("or/vendor/model-c")
        assert model is not None
        assert model.price == Price(0.0, None, None, 0.000002)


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
    """目录里没有条目：上下文取不到，模型不可用，元数据留在不可用的记录里。"""
    result = _or_lineup(write_config)
    assert result.get("or/vendor/model-unknown") is None
    item = result.unusable["or/vendor/model-unknown"]
    assert (item.reason, item.input_limit, item.origin) == ("unknown", None, "none")
    model = item.model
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


def test_catalog_truncated_body_falls_back_without_retry(
    write_config: WriteConfig, catalog: FakeServices
) -> None:
    original = _or_lineup(write_config)
    cached = paths.openrouter_cache_file().read_bytes()
    catalog.openrouter.reply_truncated("GET", "/api/v1/models", b'{"data": [')
    fallback = _or_lineup(write_config, refresh=True)
    assert fallback.origins == {**original.origins, "or": "cache"}
    assert fallback.models == original.models
    assert paths.openrouter_cache_file().read_bytes() == cached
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
    assert model.context == 1050000 - lineup.RESERVE_DEFAULT


def test_catalog_failure_without_cache(
    write_config: WriteConfig, catalog: FakeServices
) -> None:
    catalog.openrouter.reply("GET", "/api/v1/models", {"error": "down"}, status=500)
    result = _or_lineup(write_config)
    assert result.origins["or"] == "none"
    assert result.models == ()
    # 目录一份也没有取到：这一次的数据源缺席
    assert result.unusable["or/vendor/model-c"].source_absent is True
    model = result.unusable["or/vendor/model-c"].model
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
    # 与清单同一口径，只收文本模型（不收 model-image 与 model-mixed）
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

# 直连来源没有外部数据，上下文只能写在配置里
GENERIC_CONTEXTS = """
[models."oa/model-h"]
context = 1000000

[models."oa/team/model-i"]
context = 990000

[models."plan/model-e"]
context = 1000000
"""


def test_generic_without_external_data(write_config: WriteConfig) -> None:
    cfg = _config(write_config, GENERIC, GENERIC_CONTEXTS)
    client = StubClient(["oa/model-h", "oa/team-model-i", "plan/model-e"], {})
    result = lineup.build_lineup(cfg, client)
    assert _refs(result) == ["oa/model-h", "oa/team/model-i", "plan/model-e"]
    model = result.get("oa/team/model-i")
    assert model is not None
    assert model.gateway_id == "oa/team-model-i"
    assert (model.name, model.context, model.efforts, model.price) == (
        "team/model-i",
        990000,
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
context = 960000
efforts = []

[models."oa/model-h"]
context = 970000
efforts = ["high", "low"]
catalog = "vendor/model-f"
input = ["text", "image"]
behaves_as = "claude-model-alpha"

[models."sub/model-a"]
context = 990000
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
    assert (model_c.name, model_c.context, model_c.efforts) == ("Custom C", 960000, ())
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
        990000,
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
    assert meta["or/vendor/model-c"] == lineup.StaticMeta("Custom C", 960000, (), None)
    assert meta["or/vendor/model-d:floor"].efforts == (
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    )
    assert meta["or/vendor/model-d:floor"].context == 1000000
    assert meta["oa/model-h"] == lineup.StaticMeta(
        None, 970000, ("low", "high"), ("text", "image")
    )
    assert meta["plan/model-e"] == lineup.StaticMeta(None, None, None, None)
    del catalog


def test_gateway_id_for(write_config: WriteConfig) -> None:
    cfg = _config(write_config, GENERIC)
    assert config.gateway_id_for(cfg.sources["oa"], "team/model-i") == "oa/team-model-i"
    assert config.gateway_id_for(cfg.sources["sub"], "model-a") == "model-a"


# --------------------------------------------------------------------------
# 输入上限与可用性（设计 1.1）


def test_input_limit_constants() -> None:
    assert lineup.MIN_INPUT == 900_000
    assert (lineup.RESERVE_DEFAULT, lineup.RESERVE_BEHAVES) == (32_000, 128_000)


def test_input_limit_config_taken_as_is(write_config: WriteConfig) -> None:
    """配置的 context 就是输入上限，照用，不减预留；写了 behaves_as 也一样。"""
    extra = (
        '[models."sub/model-a"]\ncontext = 900000\nbehaves_as = "claude-model-alpha"\n'
    )
    cfg = _config(write_config, '[sources.sub]\ntype = "codex"\n', extra)
    result = lineup.build_lineup(
        cfg, StubClient(ALL_CODEX_IDS, {"codex": CODEX_DEFINITIONS})
    )
    model = result.get("sub/model-a")
    assert model is not None
    assert model.context == 900000
    assert result.unusable == {}


def test_input_limit_definition_minus_default_reserve(
    write_config: WriteConfig,
) -> None:
    cfg = _config(write_config, '[sources.sub]\ntype = "codex"\n')
    result = lineup.build_lineup(
        cfg, StubClient(ALL_CODEX_IDS, {"codex": CODEX_DEFINITIONS})
    )
    model = result.get("sub/model-a")
    assert model is not None
    assert model.context == 1000000 - 32000


def test_input_limit_behaves_as_reserve(write_config: WriteConfig) -> None:
    extra = '[models."sub/model-a"]\nbehaves_as = "claude-model-alpha"\n'
    cfg = _config(write_config, '[sources.sub]\ntype = "codex"\n', extra)
    defs = [definition("model-a", context_length=1100000)]
    result = lineup.build_lineup(cfg, StubClient(["model-a"], {"codex": defs}))
    model = result.get("sub/model-a")
    assert model is not None
    assert model.context == 1100000 - 128000


def test_input_limit_catalog_minus_reserve_ignores_completion_limit(
    write_config: WriteConfig, catalog: FakeServices
) -> None:
    """目录的 context_length 减去预留；回答上限（max_completion_tokens）不参与。"""
    payload = copy.deepcopy(OPENROUTER_CATALOG)
    entry = next(
        cast("dict[str, object]", e)
        for e in cast("list[object]", payload["data"])
        if cast("dict[str, object]", e)["id"] == "vendor/model-c"
    )
    entry["top_provider"] = {"context_length": 1050000, "max_completion_tokens": 400000}
    catalog.openrouter.reply("GET", "/api/v1/models", payload)
    model = _or_lineup(write_config).get("or/vendor/model-c")
    assert model is not None
    assert model.context == 1050000 - 32000


@pytest.mark.parametrize(
    ("context_length", "usable"), [(932000, True), (931999, False)]
)
def test_input_limit_threshold(
    write_config: WriteConfig, context_length: int, usable: bool
) -> None:
    cfg = _config(write_config, '[sources.sub]\ntype = "codex"\n')
    defs = [definition("model-a", context_length=context_length)]
    result = lineup.build_lineup(cfg, StubClient(["model-a"], {"codex": defs}))
    assert (result.get("sub/model-a") is not None) is usable
    if usable:
        assert result.unusable == {}
        return
    item = result.unusable["sub/model-a"]
    assert (item.reason, item.input_limit, item.origin) == (
        "insufficient",
        931999 - 32000,
        "gateway",
    )
    assert item.model.ref == "sub/model-a"
    assert _refs(result) == []


def test_input_limit_unknown_is_unusable(write_config: WriteConfig) -> None:
    cfg = _config(write_config, '[sources.sub]\ntype = "codex"\n')
    defs = [definition("model-a"), definition("model-b", context_length=None)]
    result = lineup.build_lineup(
        cfg, StubClient(["model-a", "model-b"], {"codex": defs})
    )
    assert _refs(result) == ["sub/model-a"]
    assert result.get("sub/model-b") is None
    item = result.unusable["sub/model-b"]
    assert (item.reason, item.input_limit, item.origin) == ("unknown", None, "none")
    assert item.model.gateway_id == "model-b"


def test_input_limit_config_below_threshold(write_config: WriteConfig) -> None:
    extra = '[models."sub/model-a"]\ncontext = 200000\n'
    cfg = _config(write_config, '[sources.sub]\ntype = "codex"\n', extra)
    result = lineup.build_lineup(
        cfg, StubClient(ALL_CODEX_IDS, {"codex": CODEX_DEFINITIONS})
    )
    item = result.unusable["sub/model-a"]
    assert (item.reason, item.input_limit, item.origin) == (
        "insufficient",
        200000,
        "config",
    )


def test_unusable_listed_generic_not_counted_missing(write_config: WriteConfig) -> None:
    """配置列出、网关里还没有的直连模型：上下文取不到就记为不可用，不记为缺失。"""
    cfg = _config(write_config, GENERIC)
    result = lineup.build_lineup(cfg, StubClient([], {}))
    assert set(result.unusable) == {"oa/model-h", "oa/team/model-i", "plan/model-e"}
    assert result.missing == ()
    # 直连来源没有外部数据，取不到就是配置里没写，不算数据源缺席
    assert not any(item.source_absent for item in result.unusable.values())


def test_source_absent_cache_has_id_without_context(write_config: WriteConfig) -> None:
    """网关没有运行、缓存里有这个 id 而没有上下文：数据源在场，不算缺席。"""
    defs = [definition("model-a"), definition("model-b", context_length=None)]
    cfg = _config(write_config, '[sources.sub]\ntype = "codex"\n')
    lineup.build_lineup(cfg, StubClient(["model-a", "model-b"], {"codex": defs}))
    item = lineup.build_lineup(cfg, None).unusable["sub/model-b"]
    assert (item.reason, item.source_absent) == ("unknown", False)


def test_source_absent_cache_lacks_id(write_config: WriteConfig) -> None:
    """网关没有运行、缓存在而其中没有这个 id：这一次的数据源缺席。"""
    cfg = _config(
        write_config,
        '[sources.sub]\ntype = "codex"\nmodels = ["model-a", "model-q"]\n',
    )
    defs = [definition("model-a")]
    lineup.build_lineup(cfg, StubClient(["model-a"], {"codex": defs}))
    assert paths.definitions_cache_file().exists()
    item = lineup.build_lineup(cfg, None).unusable["sub/model-q"]
    assert (item.reason, item.source_absent) == ("unknown", True)


def test_source_absent_live_definitions_lack_id(write_config: WriteConfig) -> None:
    """网关在运行、定义在线取得而缺这个 id、模型在 /v1/models 里：不算缺席。"""
    cfg = _config(
        write_config,
        '[sources.sub]\ntype = "codex"\nmodels = ["model-a", "model-q"]\n',
    )
    client = StubClient(["model-a", "model-q"], {"codex": [definition("model-a")]})
    item = lineup.build_lineup(cfg, client).unusable["sub/model-q"]
    assert (item.reason, item.source_absent) == ("unknown", False)


def test_catalog_key_gives_no_context(
    write_config: WriteConfig, catalog: FakeServices
) -> None:
    """写了 catalog 的直连模型从目录取名字与单价，不取上下文。"""
    extra = '[models."oa/model-h"]\ncatalog = "vendor/model-c"\n'
    cfg = _config(write_config, GENERIC, extra)
    client = StubClient(["oa/model-h", "oa/team-model-i", "plan/model-e"], {})
    item = lineup.build_lineup(cfg, client).unusable["oa/model-h"]
    assert (item.reason, item.origin) == ("unknown", "none")
    assert item.model.price is not None
    del catalog


def test_catalog_origin_for_openrouter(
    write_config: WriteConfig, catalog: FakeServices
) -> None:
    payload = copy.deepcopy(OPENROUTER_CATALOG)
    for e in cast("list[object]", payload["data"]):
        cast("dict[str, object]", e)["context_length"] = 400000
    catalog.openrouter.reply("GET", "/api/v1/models", payload)
    item = _or_lineup(write_config).unusable["or/vendor/model-c"]
    assert (item.reason, item.input_limit, item.origin) == (
        "insufficient",
        400000 - 32000,
        "catalog",
    )


# --------------------------------------------------------------------------
# 显示名（设计 1.5）


def test_display_name_catalog_before_definition(
    write_config: WriteConfig, catalog: FakeServices
) -> None:
    """写了 catalog 的订阅模型：目录条目的名字去掉厂商前缀，先于网关定义的名字。"""
    extra = '[models."sub/model-a"]\ncatalog = "vendor/model-c"\n'
    cfg = _config(write_config, '[sources.sub]\ntype = "codex"\n', extra)
    client = StubClient(ALL_CODEX_IDS, {"codex": CODEX_DEFINITIONS})
    result = lineup.build_lineup(cfg, client)
    model_a = result.get("sub/model-a")
    assert model_a is not None
    assert model_a.name == "Model C"
    # 没有目录条目时取网关定义的名字，再退到上游 id
    model_b = result.get("sub/model-b")
    assert model_b is not None
    assert model_b.name == "model-b"
    del catalog


def test_display_name_config_first(
    write_config: WriteConfig, catalog: FakeServices
) -> None:
    extra = '[models."sub/model-a"]\ncatalog = "vendor/model-c"\nname = "Mine"\n'
    cfg = _config(write_config, '[sources.sub]\ntype = "codex"\n', extra)
    client = StubClient(ALL_CODEX_IDS, {"codex": CODEX_DEFINITIONS})
    model = lineup.build_lineup(cfg, client).get("sub/model-a")
    assert model is not None
    assert model.name == "Mine"
    del catalog


def test_display_name_openrouter_and_direct(
    write_config: WriteConfig, catalog: FakeServices
) -> None:
    """openrouter 类来源自身的条目与直连来源写的 catalog 都去掉“<厂商>: ”。"""
    extra = GENERIC_CONTEXTS.replace(
        '[models."oa/model-h"]\n', '[models."oa/model-h"]\ncatalog = "vendor/model-f"\n'
    )
    sources = OR_SOURCE + GENERIC.replace('[sources.sub]\ntype = "codex"\n', "")
    cfg = _config(write_config, sources, extra)
    client = StubClient([*OR_IDS, "oa/model-h", "oa/team-model-i", "plan/model-e"], {})
    result = lineup.build_lineup(cfg, client)
    names = {
        ref: model.name
        for ref in ("or/vendor/model-c", "or/vendor/model-d:floor", "oa/model-h")
        if (model := result.get(ref)) is not None
    }
    assert names == {
        "or/vendor/model-c": "Model C",
        "or/vendor/model-d:floor": "Model D",
        "oa/model-h": "Model F",
    }
    del catalog


def test_display_name_without_vendor_prefix(
    write_config: WriteConfig, catalog: FakeServices
) -> None:
    payload = copy.deepcopy(OPENROUTER_CATALOG)
    for e in cast("list[object]", payload["data"]):
        entry = cast("dict[str, object]", e)
        if entry["id"] == "vendor/model-c":
            entry["name"] = "Plain Name"
    catalog.openrouter.reply("GET", "/api/v1/models", payload)
    model = _or_lineup(write_config).get("or/vendor/model-c")
    assert model is not None
    assert model.name == "Plain Name"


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
    for name in names:
        path = paths.cache_dir() / name
        assert path.stat().st_mode & 0o777 == 0o600
        before = path.read_bytes()
        with pytest.raises(TypeError):
            lineup._write_json(path, {"invalid": object()})
        assert path.read_bytes() == before
        assert sorted(p.name for p in paths.cache_dir().iterdir()) == names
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
