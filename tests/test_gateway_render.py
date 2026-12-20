"""`claudex.gateway.render`：网关配置的生成、合并、重写的判定与写入。"""

import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from claudex import config, paths
from claudex.config import Config
from claudex.gateway import render
from claudex.lineup import StaticMeta
from claudex.output import ConfigError
from conftest import CLIENT_KEY, MANAGEMENT_KEY, Roots
from fake_gateway import fake_hash

type WriteConfig = Callable[[str], Path]
type WriteKeys = Callable[..., dict[str, str]]

FIVE = ["low", "medium", "high", "xhigh", "max"]

SOURCES = """
[gateway]
port = 18555

[sources.sub]
type = "codex"

[sources.oa]
type = "openai"
base_url = "https://example.invalid/v1"
models = ["model-h", "team/model-u", "model-e"]

[sources.plan]
type = "anthropic"
base_url = "https://example.invalid/anthropic"
models = ["model-p", "model-q", "model-r"]

[sources.or]
type = "openrouter"
models = ["vendor/model-c"]

[profiles.main]
main = "sub/model-a"
fable = "sub/model-a"
opus = "sub/model-a"
sonnet = "sub/model-a"
haiku = "sub/model-a"
"""

META: dict[str, StaticMeta] = {
    "oa/model-h": StaticMeta("Model H", 64000, ("low", "high"), ("text", "image")),
    "oa/team/model-u": StaticMeta(None, None, None, None),
    "oa/model-e": StaticMeta(None, None, (), None),
    "plan/model-p": StaticMeta("Model P", 200000, ("low", "high"), None),
    "plan/model-q": StaticMeta(None, None, None, None),
    "plan/model-r": StaticMeta(None, None, (), None),
    "or/vendor/model-c": StaticMeta(
        "Vendor C", 128000, ("low", "medium", "high"), None
    ),
}


@pytest.fixture
def cfg(write_config: WriteConfig, write_keys: WriteKeys) -> Config:
    write_keys("oa", "plan", "or")
    return config.load_config(write_config(SOURCES))


# 生成的文档是层层嵌套的 YAML 结构，测试里按已知的形状直接下标取值
type Node = dict[str, Any]


def _group(document: dict[str, object], group: str) -> list[Node]:
    api_keys = document["api-keys"]
    assert isinstance(api_keys, dict)
    items = cast("Node", api_keys)[group]
    assert isinstance(items, list)
    return cast("list[Node]", items)


def _source(document: dict[str, object], group: str, name: str) -> Node:
    return next(item for item in _group(document, group) if item["name"] == name)


def _rules(document: dict[str, object], kind: str) -> list[Node]:
    requests = cast("Node", document["requests"])
    return cast("list[Node]", requests["payload"][kind])


def _rules_for(document: dict[str, object], kind: str, model: str) -> list[Node]:
    return [
        rule
        for rule in _rules(document, kind)
        if any(entry["name"] == model for entry in rule["models"])
    ]


# --------------------------------------------------------------------------
# 生成的内容


def test_fixed_sections(cfg: Config, roots: Roots) -> None:
    document = render.render(cfg, META).document
    assert document["config-version"] == 8
    assert document["server"] == {
        "host": "127.0.0.1",
        "port": 18555,
        "kv-store": {"path": str(paths.gateway_kv_file())},
    }
    assert paths.gateway_kv_file().parent == roots.state
    assert document["access"] == {"api-keys": [CLIENT_KEY]}
    assert document["management"] == {"secret-key": MANAGEMENT_KEY}
    assert document["oauth"] == {"auth-dir": str(roots.data / "auth")}


def test_force_prefix_and_public_commentary_enabled_by_default(cfg: Config) -> None:
    document = render.render(cfg, META).document
    assert document["routing"] == {"force-model-prefix": True}
    assert document["client"] == {"claude": {"show-codex-commentary": True}}


def test_explicit_disable_and_neighbour_options_are_preserved(cfg: Config) -> None:
    extra = {
        "routing": {"force-model-prefix": False, "strategy": "fill-first"},
        "client": {"claude": {"show-codex-commentary": False, "other": "placeholder"}},
    }
    document = render.render(cfg, META, extra=extra).document
    assert document["routing"] == extra["routing"]
    assert document["client"] == extra["client"]
    assert document["management"] == {"secret-key": MANAGEMENT_KEY}


def test_generic_sources_layout(cfg: Config) -> None:
    document = render.render(cfg, META).document
    assert [s["name"] for s in _group(document, "openai-compatibility")] == ["oa", "or"]
    assert [s["name"] for s in _group(document, "claude")] == ["plan"]
    oa = _source(document, "openai-compatibility", "oa")
    assert oa["prefix"] == "oa"
    assert oa["base-url"] == "https://example.invalid/v1"
    assert oa["keys"] == [{"api-key": "fake-oa-key"}]
    models = oa["models"]
    assert isinstance(models, list)
    assert models[0] == {
        "name": "model-h",
        "alias": "model-h",
        "display-name": "Model H",
        "max-context-length": 64000,
        "input-modalities": ["text", "image"],
        "thinking": {"levels": FIVE},
    }
    assert models[1] == {
        "name": "team/model-u",
        "alias": "team-model-u",
        "thinking": {"levels": FIVE},
    }
    orouter = _source(document, "openai-compatibility", "or")
    assert orouter["base-url"] == render.OPENROUTER_BASE_URL
    assert orouter["models"][0]["alias"] == "vendor-model-c"


def test_claude_group_has_no_input_modalities(cfg: Config) -> None:
    meta = dict(META)
    meta["plan/model-p"] = StaticMeta("Model P", 200000, ("low", "high"), ("text",))
    plan = _source(render.render(cfg, meta).document, "claude", "plan")
    models = plan["models"]
    assert isinstance(models, list)
    assert models[0] == {
        "name": "model-p",
        "alias": "model-p",
        "display-name": "Model P",
        "max-context-length": 200000,
        "thinking": {"levels": FIVE},
    }


def test_openai_rewrite_rules(cfg: Config) -> None:
    rules = _rules_for(render.render(cfg, META).document, "override", "oa/model-h")
    assert sorted(
        (
            r["models"][0]["match"][0]["reasoning_effort"],
            r["params"]["reasoning_effort"],
        )
        for r in rules
    ) == [("max", "high"), ("medium", "low"), ("xhigh", "high")]
    for rule in rules:
        assert rule["models"][0]["protocol"] == "openai"


def test_anthropic_rewrite_rules(cfg: Config) -> None:
    rules = _rules_for(render.render(cfg, META).document, "override", "plan/model-p")
    assert sorted(
        (
            r["models"][0]["match"][0]["output_config.effort"],
            r["params"]["output_config.effort"],
        )
        for r in rules
    ) == [("max", "high"), ("medium", "low"), ("xhigh", "high")]
    for rule in rules:
        assert rule["models"][0]["protocol"] == "claude"


def test_rule_shape(cfg: Config) -> None:
    rules = _rules_for(render.render(cfg, META).document, "override", "oa/model-h")
    medium = next(
        r for r in rules if r["models"][0]["match"] == [{"reasoning_effort": "medium"}]
    )
    assert medium == {
        "models": [
            {
                "name": "oa/model-h",
                "protocol": "openai",
                "match": [{"reasoning_effort": "medium"}],
            }
        ],
        "params": {"reasoning_effort": "low"},
    }


@pytest.mark.parametrize("model", ["oa/team-model-u", "plan/model-q"])
def test_unknown_efforts_no_rules(cfg: Config, model: str) -> None:
    document = render.render(cfg, META).document
    assert _rules_for(document, "override", model) == []
    assert _rules_for(document, "filter", model) == []


@pytest.mark.parametrize(
    ("model", "protocol", "path"),
    [
        ("oa/model-e", "openai", "reasoning_effort"),
        ("plan/model-r", "claude", "output_config.effort"),
    ],
)
def test_empty_efforts_filter_rule(
    cfg: Config, model: str, protocol: str, path: str
) -> None:
    document = render.render(cfg, META).document
    assert _rules_for(document, "override", model) == []
    assert _rules_for(document, "filter", model) == [
        {"models": [{"name": model, "protocol": protocol}], "params": [path]}
    ]
    group = "claude" if protocol == "claude" else "openai-compatibility"
    source = _source(document, group, model.split("/")[0])
    entry = next(m for m in source["models"] if m["name"] == model.split("/", 1)[1])
    assert entry["thinking"] == {"levels": FIVE}


FAST_RULE = {
    "models": [
        {"name": "*", "protocol": "codex", "headers": {"X-Claudex-Tier": "fast"}}
    ],
    "params": {"service_tier": "priority"},
}


def test_fast_rule_always_present(cfg: Config) -> None:
    assert FAST_RULE in _rules(render.render(cfg, META).document, "override")


def test_fast_rule_without_generic_sources(
    write_config: WriteConfig, write_keys: WriteKeys
) -> None:
    write_keys()
    text = '[sources.sub]\ntype = "codex"\n[profiles.main]\n' + "".join(
        f'{key} = "sub/model-a"\n'
        for key in ("main", "fable", "opus", "sonnet", "haiku")
    )
    document = render.render(config.load_config(write_config(text)), {}).document
    assert _rules(document, "override") == [FAST_RULE]
    assert _rules(document, "filter") == []
    assert _group(document, "openai-compatibility") == []
    assert _group(document, "claude") == []


def test_source_without_key_skipped(
    write_config: WriteConfig, write_keys: WriteKeys
) -> None:
    write_keys("oa")
    cfg = config.load_config(write_config(SOURCES))
    result = render.render(cfg, META)
    assert result.skipped_sources == ("plan", "or")
    assert [s["name"] for s in _group(result.document, "openai-compatibility")] == [
        "oa"
    ]
    assert _group(result.document, "claude") == []
    assert _rules_for(result.document, "override", "plan/model-p") == []
    assert _rules_for(result.document, "filter", "plan/model-r") == []


@pytest.mark.parametrize("broken", ["mode", "format"])
def test_bad_key_of_profile_source_skipped(
    write_config: WriteConfig, write_keys: WriteKeys, roots: Roots, broken: str
) -> None:
    """profile 用到的来源 key 有问题时同样略去，中止只由启动核对（设计 1.4）。"""
    write_keys("oa", "plan", "or")
    key = roots.config / "keys" / "plan.key"
    if broken == "mode":
        key.chmod(0o644)
    else:
        key.write_text("fake-key plan placeholder\n", encoding="utf-8")
    text = SOURCES.replace('haiku = "sub/model-a"', 'haiku = "plan/model-p"')
    result = render.render(config.load_config(write_config(text)), META)
    assert result.skipped_sources == ("plan",)
    assert [s["name"] for s in _group(result.document, "claude")] == []


def test_document_independent_of_profiles(
    write_config: WriteConfig, write_keys: WriteKeys
) -> None:
    write_keys("oa", "plan", "or")
    first = render.render(config.load_config(write_config(SOURCES)), META).document
    other = SOURCES.replace("[profiles.main]", "[profiles.other]") + (
        '[profiles.main]\nmain = "oa/model-h"\nfable = "plan/model-p"\n'
        'opus = "plan/model-p"\nsonnet = "oa/model-h"\nhaiku = "oa/model-h"\n'
        'menu = ["oa", "plan"]\n'
    )
    second = render.render(
        config.load_config(write_config('default_profile = "main"\n' + other)), META
    ).document
    assert first == second


# --------------------------------------------------------------------------
# 片段的合并


def _write_extra(roots: Roots, text: str) -> None:
    (roots.config / "gateway.extra.yaml").write_text(text, encoding="utf-8")


EXTRA = """
debug: true
server:
  tls:
    enable: false
api-keys:
  openai-compatibility:
    - name: mine
      prefix: mine
      base-url: https://example.invalid/mine
  codex:
    - api-key: fake-codex-key
requests:
  payload:
    override:
      - models: [{name: "mine/*"}]
        params: {temperature: 0}
    default:
      - models: [{name: "*"}]
        params: {x: 1}
"""


def test_extra_merged(cfg: Config, roots: Roots) -> None:
    _write_extra(roots, EXTRA)
    document = render.render(cfg, META).document
    assert document["debug"] is True
    server = document["server"]
    assert isinstance(server, dict)
    assert server["tls"] == {"enable": False}
    assert server["port"] == 18555
    names = [s["name"] for s in _group(document, "openai-compatibility")]
    assert names == ["mine", "oa", "or"]
    assert _group(document, "codex") == [{"api-key": "fake-codex-key"}]
    override = _rules(document, "override")
    assert override[0] == {"models": [{"name": "mine/*"}], "params": {"temperature": 0}}
    assert FAST_RULE in override[1:]
    assert _rules(document, "default") == [
        {"models": [{"name": "*"}], "params": {"x": 1}}
    ]


def test_extra_reserved_path(cfg: Config, roots: Roots) -> None:
    _write_extra(roots, "server:\n  port: 1\n")
    with pytest.raises(ConfigError):
        render.render(cfg, META)


@pytest.mark.parametrize("group", ["openai-compatibility", "claude", "codex"])
def test_extra_source_name_conflict(cfg: Config, roots: Roots, group: str) -> None:
    _write_extra(roots, f"api-keys:\n  {group}:\n    - name: plan\n      prefix: x\n")
    with pytest.raises(ConfigError) as caught:
        render.render(cfg, META)
    assert "plan" in caught.value.message
    assert f"api-keys.{group}" in caught.value.message


# --------------------------------------------------------------------------
# 写入与重写的判定


def _load(path: Path) -> dict[str, object]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_sync_writes_private_file(
    cfg: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    result = render.sync(cfg, META)
    assert result.rewritten is True
    path = paths.gateway_config_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    content = path.read_text(encoding="utf-8")
    assert CLIENT_KEY in content
    assert "fake-oa-key" in content
    assert _load(path) == render.render(cfg, META).document
    for secret in (CLIENT_KEY, MANAGEMENT_KEY, "fake-oa-key"):
        assert secret not in repr(result)
        assert secret not in paths.gateway_digest_file().read_text(encoding="utf-8")
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "")


def test_sync_upgrades_missing_commentary_default_once(cfg: Config) -> None:
    previous = render.render(cfg, META)
    del previous.document["client"]
    del previous.document["routing"]
    render.apply_config(cfg, previous)
    path = paths.gateway_config_file()
    assert "client" not in _load(path)
    assert paths.gateway_digest_file().read_text().strip() == previous.digest
    assert render.sync(cfg, META).rewritten
    first = path.stat()
    assert stat.S_IMODE(first.st_mode) == 0o600
    assert _load(path)["client"] == {"claude": {"show-codex-commentary": True}}
    assert not render.sync(cfg, META).rewritten
    assert path.stat().st_ino == first.st_ino


def test_sync_unchanged_inputs_not_written(cfg: Config) -> None:
    render.sync(cfg, META)
    before = paths.gateway_config_file().stat()
    assert render.sync(cfg, META).rewritten is False
    after = paths.gateway_config_file().stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def _simulate_gateway_writeback(path: Path) -> None:
    """像真实网关一样就地写回管理密钥的哈希与 server-id。"""
    document = _load(path)
    management = document["management"]
    server = document["server"]
    assert isinstance(management, dict)
    assert isinstance(server, dict)
    management["secret-key"] = fake_hash(MANAGEMENT_KEY)
    server["server-id"] = "fake-0123456789abcdef"
    with path.open("r+", encoding="utf-8") as stream:
        stream.write(yaml.safe_dump(document, sort_keys=False))
        stream.truncate()


def test_sync_after_gateway_writeback_not_written(cfg: Config) -> None:
    render.sync(cfg, META)
    path = paths.gateway_config_file()
    _simulate_gateway_writeback(path)
    written = path.read_text(encoding="utf-8")
    assert render.sync(cfg, META).rewritten is False
    assert path.read_text(encoding="utf-8") == written


def test_sync_changed_inputs_rewrite_and_keep_server_id(
    cfg: Config, roots: Roots
) -> None:
    render.sync(cfg, META)
    path = paths.gateway_config_file()
    _simulate_gateway_writeback(path)
    _write_extra(roots, "debug: true\n")
    assert render.sync(cfg, META).rewritten is True
    document = _load(path)
    assert document["debug"] is True
    server = document["server"]
    assert isinstance(server, dict)
    assert server["server-id"] == "fake-0123456789abcdef"
    management = document["management"]
    assert isinstance(management, dict)
    assert management["secret-key"] == MANAGEMENT_KEY
    assert not [p.name for p in roots.state.iterdir() if p.name.startswith(".")]


@pytest.mark.parametrize("change", ["metadata", "key", "port"])
def test_sync_detects_each_input(
    cfg: Config,
    roots: Roots,
    write_config: WriteConfig,
    change: str,
) -> None:
    render.sync(cfg, META)
    meta = META
    current = cfg
    if change == "metadata":
        meta = {**META, "oa/model-h": StaticMeta("Renamed", 64000, ("low",), None)}
    elif change == "key":
        key_file = roots.config / "keys" / "oa.key"
        key_file.write_text("fake-key-oa-other\n", encoding="utf-8")
    else:
        current = config.load_config(write_config(SOURCES.replace("18555", "18556")))
    assert render.sync(current, meta).rewritten is True


def test_is_current(cfg: Config, roots: Roots) -> None:
    assert render.is_current(cfg, META) is False
    render.sync(cfg, META)
    assert render.is_current(cfg, META) is True
    _write_extra(roots, "debug: true\n")
    assert render.is_current(cfg, META) is False


def test_sync_rewrites_when_file_missing(cfg: Config) -> None:
    render.sync(cfg, META)
    paths.gateway_config_file().unlink()
    assert render.sync(cfg, META).rewritten is True
    assert paths.gateway_config_file().is_file()


def test_sync_reports_skipped(write_config: WriteConfig, write_keys: WriteKeys) -> None:
    write_keys("oa", "or")
    cfg = config.load_config(write_config(SOURCES))
    assert render.sync(cfg, META).skipped_sources == ("plan",)
