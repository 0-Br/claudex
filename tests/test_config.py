"""`claudex.config`：`claudex.toml` 的解析与校验，两份片段的读取，模型引用的解析。

设计 §4.2 与 §4.3 的每一条规则与每一种报错各有用例。
"""

from collections.abc import Callable
from pathlib import Path

import pytest

from claudex import config
from claudex.output import ConfigError

type WriteConfig = Callable[[str], Path]

PROFILE_OK = """
[profiles.daily]
main = "sub/model-b"
fable = "or/vendor/model-d:floor"
opus = "sub/model-b"
sonnet = "plan/model-e"
haiku = "or/vendor/model-c"
"""

PROFILE_SPARE = """
[profiles.spare]
main = "sub/model-a"
fable = "sub/model-a"
opus = "sub/model-a"
sonnet = "sub/model-a"
haiku = "sub/model-a"
"""

SOURCES_OK = """
[sources.sub]
type = "codex"

[sources.or]
type = "openrouter"
models = ["vendor/model-c", "vendor/model-d:floor"]

[sources.plan]
type = "anthropic"
base_url = "https://example.invalid/anthropic"
models = ["model-e", "model-f"]
"""

FULL = """
default_profile = "daily"

[gateway]
port = 18317

[sources.sub]
type = "codex"
exclude = ["model-x-*"]

[sources.ag]
type = "antigravity"
models = ["model-g"]

[sources.or]
type = "openrouter"
models = ["vendor/model-c", "vendor/model-d:floor"]

[sources.oa]
type = "openai"
base_url = "http://example.invalid/v1"
models = ["model-h"]

[sources.plan]
type = "anthropic"
base_url = "https://example.invalid/anthropic"
models = ["model-e", "model-f"]

[models."plan/model-f"]
context = 256000
efforts = ["high", "low"]
name = "Model F"
catalog = "vendor/model-f"
behaves_as = "claude-model-alpha"

[models."oa/model-h"]
input = ["text", "image"]
efforts = []

[profiles.daily]
main = "sub/model-b"
fable = "or/vendor/model-d:floor"
opus = "sub/model-b"
sonnet = "plan/model-e"
haiku = "oa/model-h"
menu = ["sub", "plan/model-f", "or/vendor/model-d:floor"]

[profiles.spare]
main = "oa/model-h"
fable = "oa/model-h"
opus = "oa/model-h"
sonnet = "oa/model-h"
haiku = "oa/model-h"

[statusline]
renderer = "my-statusline"
extras = "slots"
"""


def _error(write_config: WriteConfig, text: str) -> ConfigError:
    """写入配置并断言加载失败，返回异常。"""
    path = write_config(text)
    with pytest.raises(ConfigError) as caught:
        config.load_config(path)
    return caught.value


def _full_message(error: ConfigError) -> str:
    return f"{error.message}\n{error.fix or ''}"


# --------------------------------------------------------------------------
# 合法的配置


def test_minimal_defaults(write_config: WriteConfig) -> None:
    loaded = config.load_config(write_config(SOURCES_OK + PROFILE_OK))
    assert loaded.port == 8317
    assert loaded.default_profile == "daily"
    profile = loaded.profiles["daily"]
    assert profile.name == "daily"
    assert profile.main == "sub/model-b"
    assert profile.menu == ()
    assert loaded.renderer is None
    assert loaded.extras == "line"
    assert loaded.models == {}


def test_full_example(write_config: WriteConfig) -> None:
    loaded = config.load_config(write_config(FULL))
    assert not hasattr(loaded, "compact_factor")
    assert loaded.port == 18317
    assert set(loaded.sources) == {"sub", "ag", "or", "oa", "plan"}
    sub = loaded.sources["sub"]
    assert (sub.name, sub.type, sub.base_url, sub.models, sub.exclude) == (
        "sub",
        "codex",
        None,
        None,
        ("model-x-*",),
    )
    assert loaded.sources["ag"].models == ("model-g",)
    assert loaded.sources["or"].models == ("vendor/model-c", "vendor/model-d:floor")
    plan = loaded.sources["plan"]
    assert plan.base_url == "https://example.invalid/anthropic"
    assert plan.exclude == ()
    override = loaded.models["plan/model-f"]
    assert override.context == 256000
    assert override.efforts == ("low", "high")
    assert override.name == "Model F"
    assert override.catalog == "vendor/model-f"
    assert override.input is None
    assert override.behaves_as == "claude-model-alpha"
    other = loaded.models["oa/model-h"]
    assert other.efforts == ()
    assert other.input == ("text", "image")
    assert other.context is None
    assert other.catalog is None
    assert loaded.default_profile == "daily"
    assert list(loaded.profiles) == ["daily", "spare"]
    daily = loaded.profiles["daily"]
    assert daily.main == "sub/model-b"
    assert daily.tiers == {
        "fable": "or/vendor/model-d:floor",
        "opus": "sub/model-b",
        "sonnet": "plan/model-e",
        "haiku": "oa/model-h",
    }
    assert daily.menu == ("sub", "plan/model-f", "or/vendor/model-d:floor")
    spare = loaded.profiles["spare"]
    assert set(spare.tiers.values()) == {"oa/model-h"}
    assert spare.menu == ()
    assert loaded.renderer == "my-statusline"
    assert loaded.extras == "slots"


@pytest.mark.parametrize("key", ["compact_factor", "compact_window_factor"])
def test_compact_keys_removed(write_config: WriteConfig, key: str) -> None:
    """0.5 起不再写逐模型的压缩窗口：两个旧键都专门报错，写明删去即可。"""
    error = _error(write_config, f"{key} = 0.9\n" + SOURCES_OK + PROFILE_OK)
    assert key in error.message
    assert "0.5" in (error.fix or "")
    assert "删除" in (error.fix or "")


def test_type_sets() -> None:
    assert {"codex", "antigravity"} == config.SUBSCRIPTION_TYPES
    assert {"openrouter", "openai", "anthropic"} == config.GENERIC_TYPES


# --------------------------------------------------------------------------
# 文件与语法


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as caught:
        config.load_config(tmp_path / "nope.toml")
    assert "claudex init" in (caught.value.fix or "")


def test_syntax_error_names_file_and_line(write_config: WriteConfig) -> None:
    error = _error(write_config, "compact_factor = \n")
    assert "claudex.toml" in error.message
    assert "line 1" in error.message


# --------------------------------------------------------------------------
# 无法识别的键与 0.1 的键


def test_unknown_top_key(write_config: WriteConfig) -> None:
    error = _error(write_config, "colour = 1\n" + SOURCES_OK + PROFILE_OK)
    assert "colour" in error.message


@pytest.mark.parametrize(
    ("line", "hint"),
    [
        ("mcp_deny = []\n", "--"),
    ],
)
def test_old_top_keys_point_to_new(
    write_config: WriteConfig, line: str, hint: str
) -> None:
    error = _error(write_config, line + SOURCES_OK + PROFILE_OK)
    assert hint in _full_message(error)


@pytest.mark.parametrize(
    ("text", "location"),
    [
        ("[gateway]\nhost = 'x'\n" + SOURCES_OK + PROFILE_OK, "gateway.host"),
        ("[statusline]\ncolor = 1\n" + SOURCES_OK + PROFILE_OK, "statusline.color"),
        (
            "[sources.sub]\ntype = 'codex'\nflavour = 1\n" + PROFILE_OK,
            "sources.sub.flavour",
        ),
        (
            SOURCES_OK + '[models."or/vendor/model-c"]\nspeed = 1\n' + PROFILE_OK,
            'models."or/vendor/model-c".speed',
        ),
        (SOURCES_OK + PROFILE_OK + "extra = 'x'\n", "profiles.daily.extra"),
        (SOURCES_OK + PROFILE_OK + "tiers = {}\n", "profiles.daily.tiers"),
    ],
)
def test_unknown_nested_keys_have_location(
    write_config: WriteConfig, text: str, location: str
) -> None:
    error = _error(write_config, text)
    assert location in error.message


@pytest.mark.parametrize(
    ("old", "new"),
    [("display", "name"), ("openrouter", "catalog"), ("input_modalities", "input")],
)
def test_old_model_keys_hint(write_config: WriteConfig, old: str, new: str) -> None:
    text = SOURCES_OK + f'[models."or/vendor/model-c"]\n{old} = "x"\n' + PROFILE_OK
    error = _error(write_config, text)
    assert new in _full_message(error)


def test_old_model_tables_in_source(write_config: WriteConfig) -> None:
    text = (
        "[sources.or]\ntype = 'openrouter'\n"
        "[[sources.or.models]]\nid = 'vendor/model-c'\n" + PROFILE_OK
    )
    error = _error(write_config, text)
    assert '[models."or/' in _full_message(error)


# --------------------------------------------------------------------------
# 标量的取值


@pytest.mark.parametrize("value", ["0", "70000", "'8317'", "true", "1.5"])
def test_port_range(write_config: WriteConfig, value: str) -> None:
    error = _error(
        write_config, f"[gateway]\nport = {value}\n" + SOURCES_OK + PROFILE_OK
    )
    assert "gateway.port" in error.message


@pytest.mark.parametrize("value", ["'fancy'", "1"])
def test_extras_values(write_config: WriteConfig, value: str) -> None:
    error = _error(
        write_config, f"[statusline]\nextras = {value}\n" + SOURCES_OK + PROFILE_OK
    )
    assert "statusline.extras" in error.message


def test_renderer_must_be_text(write_config: WriteConfig) -> None:
    error = _error(
        write_config, "[statusline]\nrenderer = ''\n" + SOURCES_OK + PROFILE_OK
    )
    assert "statusline.renderer" in error.message


@pytest.mark.parametrize("section", ["gateway", "statusline", "profiles", "sources"])
def test_sections_must_be_tables(write_config: WriteConfig, section: str) -> None:
    error = _error(write_config, f"{section} = 1\n")
    assert section in error.message


# --------------------------------------------------------------------------
# 来源


def test_source_name_pattern(write_config: WriteConfig) -> None:
    error = _error(write_config, "[sources.Bad_Name]\ntype = 'codex'\n" + PROFILE_OK)
    assert "Bad_Name" in error.message


def test_source_type_required(write_config: WriteConfig) -> None:
    error = _error(write_config, "[sources.sub]\nmodels = ['m']\n" + PROFILE_OK)
    assert "sources.sub.type" in error.message


def test_source_type_unknown(write_config: WriteConfig) -> None:
    error = _error(write_config, "[sources.sub]\ntype = 'magic'\n" + PROFILE_OK)
    assert "magic" in error.message


@pytest.mark.parametrize("value", ['["codex"]', '{name = "codex"}'])
def test_source_type_must_be_string(write_config: WriteConfig, value: str) -> None:
    error = _error(write_config, f"[sources.sub]\ntype = {value}\n" + PROFILE_OK)
    assert "sources.sub.type" in error.message
    assert "字符串" in error.message


def test_generic_model_alias_collision_is_config_error(
    write_config: WriteConfig,
) -> None:
    error = _error(
        write_config,
        FULL
        + '\n[sources.demo]\ntype = "openai"\nbase_url = "https://example.invalid/v1"\n'
        'models = ["vendor/model-a", "vendor-model-a"]\n',
    )
    assert "sources.demo.models" in error.message
    assert "demo/vendor/model-a" in error.message
    assert "demo/vendor-model-a" in error.message
    assert error.fix is not None


def test_one_source_per_subscription_type(write_config: WriteConfig) -> None:
    text = "[sources.a]\ntype = 'codex'\n[sources.b]\ntype = 'codex'\n" + PROFILE_OK
    error = _error(write_config, text)
    assert "codex" in error.message


def test_models_and_exclude_exclusive(write_config: WriteConfig) -> None:
    text = (
        "[sources.sub]\ntype = 'codex'\nmodels = ['a']\nexclude = ['b']\n" + PROFILE_OK
    )
    error = _error(write_config, text)
    assert "exclude" in error.message


@pytest.mark.parametrize("models", ["", "models = []\n"])
def test_generic_requires_models(write_config: WriteConfig, models: str) -> None:
    error = _error(
        write_config, f"[sources.or]\ntype = 'openrouter'\n{models}" + PROFILE_OK
    )
    assert "sources.or.models" in error.message


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
def test_base_url_required(write_config: WriteConfig, kind: str) -> None:
    text = f"[sources.x]\ntype = '{kind}'\nmodels = ['m']\n" + PROFILE_OK
    error = _error(write_config, text)
    assert "sources.x.base_url" in error.message


def test_base_url_scheme(write_config: WriteConfig) -> None:
    text = (
        "[sources.x]\ntype = 'openai'\nbase_url = 'example.invalid'\nmodels = ['m']\n"
        + PROFILE_OK
    )
    error = _error(write_config, text)
    assert "sources.x.base_url" in error.message


@pytest.mark.parametrize(
    ("source", "location"),
    [
        (
            (
                "[sources.or]\ntype = 'openrouter'\nmodels = ['m']\n"
                "base_url = 'https://example.invalid'\n"
            ),
            "sources.or.base_url",
        ),
        (
            (
                "[sources.x]\ntype = 'openai'\nbase_url = 'https://example.invalid'\n"
                "models = ['m']\nexclude = ['n']\n"
            ),
            "sources.x.exclude",
        ),
        (
            "[sources.sub]\ntype = 'codex'\nbase_url = 'https://example.invalid'\n",
            "sources.sub.base_url",
        ),
    ],
)
def test_keys_not_for_type(
    write_config: WriteConfig, source: str, location: str
) -> None:
    error = _error(write_config, source + PROFILE_OK)
    assert location in error.message


@pytest.mark.parametrize(
    "models",
    ["['a', 'a']", "['']", "[1]", "'a'"],
)
def test_models_list_values(write_config: WriteConfig, models: str) -> None:
    text = f"[sources.or]\ntype = 'openrouter'\nmodels = {models}\n" + PROFILE_OK
    error = _error(write_config, text)
    assert "sources.or.models" in error.message


def test_exclude_values(write_config: WriteConfig) -> None:
    text = "[sources.sub]\ntype = 'codex'\nexclude = ['']\n" + PROFILE_OK
    error = _error(write_config, text)
    assert "sources.sub.exclude" in error.message


# --------------------------------------------------------------------------
# 逐模型的例外


def test_models_ref_unknown_source(write_config: WriteConfig) -> None:
    text = SOURCES_OK + '[models."nope/model-a"]\ncontext = 1000\n' + PROFILE_OK
    error = _error(write_config, text)
    assert "nope" in error.message


def test_models_ref_bad_form(write_config: WriteConfig) -> None:
    text = SOURCES_OK + '[models."model-a"]\ncontext = 1000\n' + PROFILE_OK
    error = _error(write_config, text)
    assert "model-a" in error.message


@pytest.mark.parametrize(
    ("line", "key"),
    [
        ("context = 0", "context"),
        ("context = 'big'", "context"),
        ("context = true", "context"),
        ("efforts = ['low', 'turbo']", "efforts"),
        ("efforts = ['low', 'low']", "efforts"),
        ("efforts = 'low'", "efforts"),
        ("name = ''", "name"),
        ("catalog = 3", "catalog"),
        ("behaves_as = ''", "behaves_as"),
        ("input = ['text', 'text']", "input"),
    ],
)
def test_model_override_values(write_config: WriteConfig, line: str, key: str) -> None:
    text = SOURCES_OK + f'[models."or/vendor/model-c"]\n{line}\n' + PROFILE_OK
    error = _error(write_config, text)
    assert f'models."or/vendor/model-c".{key}' in error.message


@pytest.mark.parametrize("ref", ["plan/model-e", "sub/model-b"])
def test_input_only_for_openai_like(write_config: WriteConfig, ref: str) -> None:
    text = SOURCES_OK + f'[models."{ref}"]\ninput = ["text"]\n' + PROFILE_OK
    error = _error(write_config, text)
    assert "input" in error.message


def test_input_on_openrouter_ok(write_config: WriteConfig) -> None:
    text = SOURCES_OK + '[models."or/vendor/model-c"]\ninput = ["text"]\n' + PROFILE_OK
    loaded = config.load_config(write_config(text))
    assert loaded.models["or/vendor/model-c"].input == ("text",)


# --------------------------------------------------------------------------
# 级别与 profile


def test_profiles_required(write_config: WriteConfig) -> None:
    error = _error(write_config, SOURCES_OK)
    assert "[profiles." in _full_message(error)


def test_empty_profiles_table(write_config: WriteConfig) -> None:
    error = _error(write_config, SOURCES_OK + "[profiles]\n")
    assert "[profiles." in _full_message(error)


def test_tiers_table_points_to_profiles(write_config: WriteConfig) -> None:
    """0.3 之前的顶层 tiers 直接指向 0.4 的写法，不再提模型条目里的 tier。"""
    text = SOURCES_OK + PROFILE_OK.replace("[profiles.daily]", "[tiers]")
    error = _error(write_config, text)
    message = _full_message(error)
    assert "tiers" in error.message
    assert "[profiles.<名>]" in message
    assert "main" in message
    assert "模型引用" in message
    assert "tier =" not in message


def test_single_profile_is_default(write_config: WriteConfig) -> None:
    loaded = config.load_config(write_config(SOURCES_OK + PROFILE_OK))
    assert loaded.default_profile == "daily"


def test_default_profile_required_with_two(write_config: WriteConfig) -> None:
    text = SOURCES_OK + PROFILE_OK + PROFILE_SPARE
    error = _error(write_config, text)
    assert "default_profile" in _full_message(error)
    assert "daily" in _full_message(error)


def test_default_profile_chosen(write_config: WriteConfig) -> None:
    text = 'default_profile = "spare"\n' + SOURCES_OK + PROFILE_OK + PROFILE_SPARE
    assert config.load_config(write_config(text)).default_profile == "spare"


@pytest.mark.parametrize("value", ['"nope"', "1", '""'])
def test_default_profile_must_exist(write_config: WriteConfig, value: str) -> None:
    error = _error(
        write_config, f"default_profile = {value}\n" + SOURCES_OK + PROFILE_OK
    )
    assert "default_profile" in error.message


def test_profile_name_pattern(write_config: WriteConfig) -> None:
    text = SOURCES_OK + PROFILE_OK.replace("[profiles.daily]", "[profiles.Daily_1]")
    error = _error(write_config, text)
    assert "Daily_1" in error.message


SLOT_KEYS = ("main", "fable", "opus", "sonnet", "haiku")
PROFILE_X = """
[profiles.x]
main = "sub/model-a"
fable = "sub/model-a"
opus = "sub/model-a"
sonnet = "sub/model-a"
haiku = "sub/model-a"
"""


def _profile_x_error(write_config: WriteConfig, profile: str) -> ConfigError:
    """在合法的 daily 之外加一个 profile x，断言加载失败。"""
    text = 'default_profile = "daily"\n' + SOURCES_OK + PROFILE_OK + profile
    return _error(write_config, text)


def test_profile_keys() -> None:
    assert (*SLOT_KEYS, "menu") == config.PROFILE_KEYS


@pytest.mark.parametrize("key", SLOT_KEYS)
def test_profile_slot_required(write_config: WriteConfig, key: str) -> None:
    profile = PROFILE_X.replace(f'{key} = "sub/model-a"\n', "")
    error = _profile_x_error(write_config, profile)
    assert f"profiles.x.{key}" in error.message
    assert "缺少" in error.message
    assert "main、fable、opus、sonnet、haiku" in (error.fix or "")


def test_profile_missing_main_points_to_upgrade(write_config: WriteConfig) -> None:
    """0.3 可以省略 main；0.4 起必填，报错写明并指向升级一节。"""
    profile = PROFILE_X.replace('main = "sub/model-a"\n', "")
    error = _profile_x_error(write_config, profile)
    fix = error.fix or ""
    assert "0.4 起 main 必填" in fix
    assert "模型引用" in fix
    assert config.UPGRADE_HINT in fix


def test_one_model_in_several_slots(write_config: WriteConfig) -> None:
    text = 'default_profile = "daily"\n' + SOURCES_OK + PROFILE_OK + PROFILE_X
    profile = config.load_config(write_config(text)).profiles["x"]
    assert profile.main == "sub/model-a"
    assert set(profile.tiers.values()) == {"sub/model-a"}


@pytest.mark.parametrize(
    ("line", "location"),
    [
        ("opus = 'nope/model-b'", "profiles.x.opus"),
        ("opus = 'model-b'", "profiles.x.opus"),
        ("opus = 3", "profiles.x.opus"),
        ("main = 'nope/model-b'", "profiles.x.main"),
        ("main = ''", "profiles.x.main"),
        ("menu = ['nope']", "profiles.x.menu[0]"),
        ("menu = ['nope/model-a']", "profiles.x.menu[0]"),
        ("menu = ['sub', 'sub']", "profiles.x.menu[1]"),
        ("menu = 'sub'", "profiles.x.menu"),
        ("menu = []", "profiles.x.menu"),
        ("menu = ['Bad/model']", "profiles.x.menu[0]"),
    ],
)
def test_profile_values(write_config: WriteConfig, line: str, location: str) -> None:
    key = line.split(" = ", 1)[0]
    profile = PROFILE_X
    if key != "menu":
        profile = profile.replace(f'{key} = "sub/model-a"\n', "")
    error = _profile_x_error(write_config, profile + line + "\n")
    assert location in error.message


def test_menu_sources_and_refs(write_config: WriteConfig) -> None:
    profile = PROFILE_X + 'menu = ["or", "plan/model-f", "sub/model-a"]\n'
    text = 'default_profile = "daily"\n' + SOURCES_OK + PROFILE_OK + profile
    loaded = config.load_config(write_config(text))
    assert loaded.profiles["x"].menu == ("or", "plan/model-f", "sub/model-a")


EXCLUDING_SOURCES = """
[sources.sub]
type = "codex"
exclude = ["model-x-*"]

[sources.ag]
type = "antigravity"
models = ["model-g"]

[sources.or]
type = "openrouter"
models = ["vendor/model-c"]
"""


@pytest.mark.parametrize(
    ("ref", "reason"),
    [
        ("or/vendor/model-z", "models"),
        ("ag/model-z", "models"),
        ("sub/model-x-1", "exclude"),
    ],
)
@pytest.mark.parametrize("key", ["opus", "main", "menu"])
def test_profile_ref_excluded_by_source(
    write_config: WriteConfig, ref: str, reason: str, key: str
) -> None:
    """引用指向来源已经排除的模型：读配置时报错，写明 profile、键与原因。"""
    slots: dict[str, str] = dict.fromkeys(SLOT_KEYS, "sub/model-a")
    menu = ""
    if key == "menu":
        menu = f'menu = ["{ref}"]\n'
    else:
        slots[key] = ref
    profile = "[profiles.x]\n" + "".join(f'{k} = "{v}"\n' for k, v in slots.items())
    error = _error(write_config, EXCLUDING_SOURCES + profile + menu)
    location = "profiles.x.menu[0]" if key == "menu" else f"profiles.x.{key}"
    assert location in error.message
    assert ref in error.message
    assert reason in error.message


def test_profile_ref_selected_by_source_ok(write_config: WriteConfig) -> None:
    slots = {
        "main": "ag/model-g",
        "fable": "sub/model-y",
        "opus": "or/vendor/model-c",
        "sonnet": "sub/model-a",
        "haiku": "sub/model-a",
    }
    profile = "[profiles.x]\n" + "".join(f'{k} = "{v}"\n' for k, v in slots.items())
    loaded = config.load_config(write_config(EXCLUDING_SOURCES + profile))
    assert loaded.profiles["x"].tiers["opus"] == "or/vendor/model-c"


# --------------------------------------------------------------------------
# 0.4 之前的写法：各有专门的报错，写明 0.4 的写法


@pytest.mark.parametrize(
    ("line", "location", "hint"),
    [
        ("sources = ['sub']", "profiles.x.sources", "menu"),
        ("models = ['sub/model-a']", "profiles.x.models", "menu"),
    ],
)
def test_old_profile_members(
    write_config: WriteConfig, line: str, location: str, hint: str
) -> None:
    error = _profile_x_error(write_config, PROFILE_X + line + "\n")
    assert location in error.message
    assert hint in _full_message(error)
    assert "main、fable、opus、sonnet、haiku" in _full_message(error)


@pytest.mark.parametrize("tier", ["fable", "opus", "sonnet", "haiku"])
def test_old_profile_main_tier_name(write_config: WriteConfig, tier: str) -> None:
    profile = PROFILE_X.replace('main = "sub/model-a"', f'main = "{tier}"')
    error = _profile_x_error(write_config, profile)
    assert "profiles.x.main" in error.message
    message = _full_message(error)
    assert "模型引用" in message
    assert 'main = "sub/model-a"' in message


@pytest.mark.parametrize(
    ("line", "hint"),
    [
        ('tier = "opus"', "[profiles.<名>]"),
        ('price = "vendor/model-c"', "catalog"),
        ('openrouter = "vendor/model-c"', "catalog"),
    ],
)
def test_old_model_entry_keys(write_config: WriteConfig, line: str, hint: str) -> None:
    key = line.split(" = ", 1)[0]
    text = SOURCES_OK + f'[models."or/vendor/model-c"]\n{line}\n' + PROFILE_OK
    error = _error(write_config, text)
    assert f'models."or/vendor/model-c".{key}' in error.message
    assert hint in _full_message(error)
    assert "0.4" in _full_message(error)


def test_upgrade_hint_names_04() -> None:
    assert "0.4" in config.UPGRADE_HINT
    assert "0.4" in config.OLD_TOP_KEYS["tiers"]
    assert config.OLD_MODEL_KEYS["openrouter"].count("catalog") == 1


# --------------------------------------------------------------------------
# 模型引用


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        ("or/vendor/model-c", ("or", "vendor/model-c")),
        ("sub/model-b", ("sub", "model-b")),
        ("or/vendor/model-d:floor", ("or", "vendor/model-d:floor")),
    ],
)
def test_parse_ref(ref: str, expected: tuple[str, str]) -> None:
    assert config.parse_ref(ref) == expected


@pytest.mark.parametrize("ref", ["model-a", "/model-a", "or/", "Bad/model", ""])
def test_parse_ref_rejects(ref: str) -> None:
    with pytest.raises(ConfigError):
        config.parse_ref(ref)


# --------------------------------------------------------------------------
# gateway.extra.yaml


def _write_extra(roots_config: Path, text: str) -> None:
    roots_config.mkdir(mode=0o700, exist_ok=True)
    (roots_config / "gateway.extra.yaml").write_text(text, encoding="utf-8")


def _extra_error(roots_config: Path, text: str) -> ConfigError:
    _write_extra(roots_config, text)
    with pytest.raises(ConfigError) as caught:
        config.load_gateway_extra()
    return caught.value


def test_gateway_extra_missing_is_empty() -> None:
    assert config.load_gateway_extra() == {}


def test_gateway_extra_empty_file(tmp_path: Path) -> None:
    _write_extra(tmp_path / "config", "")
    assert config.load_gateway_extra() == {}


def test_gateway_extra_v8_accepted(tmp_path: Path) -> None:
    text = """
api-keys:
  openai-compatibility:
    - name: mine
      prefix: mine
      base-url: https://example.invalid/v1
requests:
  payload:
    override:
      - models: [{name: "*"}]
        params: {x: 1}
debug: true
"""
    _write_extra(tmp_path / "config", text)
    loaded = config.load_gateway_extra()
    assert loaded["debug"] is True
    assert isinstance(loaded["api-keys"], dict)


@pytest.mark.parametrize(
    ("text", "path"),
    [
        ("server:\n  host: 0.0.0.0\n", "server.host"),
        ("server:\n  port: 1\n", "server.port"),
        ("server:\n  kv-store:\n    path: /x\n", "server.kv-store.path"),
        ("access:\n  api-keys: [a]\n", "access.api-keys"),
        ("management:\n  secret-key: x\n", "management.secret-key"),
        ("oauth:\n  auth-dir: /x\n", "oauth.auth-dir"),
    ],
)
def test_gateway_extra_reserved_paths(tmp_path: Path, text: str, path: str) -> None:
    error = _extra_error(tmp_path / "config", text)
    assert path in error.message


@pytest.mark.parametrize(
    ("text", "path"),
    [
        ("server:\n", "server"),
        ("server: {kv-store: null}\n", "server.kv-store"),
        ("access: null\n", "access"),
        ("management: false\n", "management"),
        ("oauth: 1\n", "oauth"),
        ("api-keys: null\n", "api-keys"),
        ("requests: {payload: null}\n", "requests.payload"),
        ("routing: false\n", "routing"),
        ("client: {claude: null}\n", "client.claude"),
    ],
)
def test_gateway_extra_generated_parents_must_be_mappings(
    tmp_path: Path,
    text: str,
    path: str,
) -> None:
    error = _extra_error(tmp_path / "config", text)
    assert path in error.message
    assert "映射" in error.message


def test_gateway_extra_accepts_empty_generated_mappings(tmp_path: Path) -> None:
    _write_extra(
        tmp_path / "config",
        "server: {kv-store: {}}\nclient: {claude: {}}\nrouting: {}\n",
    )
    assert config.load_gateway_extra() == {
        "server": {"kv-store": {}},
        "client": {"claude": {}},
        "routing": {},
    }


def test_routing_digest_ignores_keys_accounts_and_unrelated_options() -> None:
    route = {
        "name": "oa",
        "prefix": "oa",
        "base-url": "https://example.invalid/v1",
        "models": [{"name": "model-a"}, {"name": "model-b", "alias": "alt"}],
    }
    first = {
        "api-keys": {
            "openai-compatibility": [{**route, "keys": [{"api-key": "fake-one"}]}]
        },
        "routing": {"force-model-prefix": True},
        "debug": False,
    }
    changed = {
        "api-keys": {
            "openai-compatibility": [
                {
                    **route,
                    "base-url": "https://fake-user:fake-secret@example.invalid/v1?key=fake-token",
                    "keys": [{"api-key": "fake-two", "account": "fake-account"}],
                    "models": [
                        {"name": "model-b", "alias": "alt"},
                        {"name": "model-a"},
                    ],
                }
            ]
        },
        "routing": {"force-model-prefix": True},
        "debug": True,
        "client": {"claude": {"show-codex-commentary": False}},
    }
    baseline = config.gateway_routes(first).routing_digest()
    assert config.gateway_routes(changed).routing_digest() == baseline
    changed["routing"] = {"force-model-prefix": False}
    assert config.gateway_routes(changed).routing_digest() != baseline


@pytest.mark.parametrize("key", ["model-alias", "excluded-models"])
def test_oauth_projection_uses_present_nested_key(key: str) -> None:
    value = {
        "codex": (
            [{"name": "model-a", "alias": "oa/model-b"}]
            if key == "model-alias"
            else ["model-*"]
        )
    }
    legacy = {f"oauth-{key}": value}
    old = config.gateway_routes(legacy)
    assert old == config.gateway_routes({"oauth": {key: value}})
    empty = config.gateway_routes({**legacy, "oauth": {key: {}}})
    assert empty == config.gateway_routes({})
    assert old.routing_digest() != empty.routing_digest()


def test_oauth_projection_fork_not_display_name() -> None:
    def routes(**fields: object) -> config.GatewayRoutes:
        entry = {"name": "model-a", "alias": "model-b", **fields}
        return config.gateway_routes({"oauth": {"model-alias": {"codex": [entry]}}})

    assert routes() == routes(**{"display-name": "Model B"})
    assert routes().routing_digest() != routes(fork=True).routing_digest()


def test_api_key_overrides_apply_only_to_expanded_groups() -> None:
    source = {
        "name": "plan",
        "prefix": "base",
        "base-url": "https://example.invalid",
        "models": [{"name": "model-a", "alias": "other"}, {"name": "model-b"}],
        "excluded-models": ["OTH*"],
        "keys": [
            {"api-key": "fake-one", "prefix": "first"},
            {"api-key": "fake-two", "prefix": None, "excluded-models": []},
            {
                "api-key": "fake-three",
                "prefix": "last",
                "models": [{"name": "model-c"}],
            },
        ],
    }
    table = config.gateway_routes({"api-keys": {"claude": [source]}})
    assert {(r.prefix, r.alias) for r in table.entries} == {
        ("first", "model-b"),
        ("base", "other"),
        ("base", "model-b"),
        ("last", "model-c"),
    }
    compat = config.gateway_routes({"api-keys": {"openai-compatibility": [source]}})
    assert {(r.prefix, r.alias) for r in compat.entries} == {
        ("base", "other"),
        ("base", "model-b"),
    }


def test_gateway_extra_allows_other_server_keys(tmp_path: Path) -> None:
    _write_extra(tmp_path / "config", "server:\n  tls: {enable: false}\n")
    assert config.load_gateway_extra() == {"server": {"tls": {"enable": False}}}


@pytest.mark.parametrize(
    ("text", "hint"),
    [
        ("api-keys: [a, b]\n", "access.api-keys"),
        ("host: 127.0.0.1\n", "server.host"),
        ("port: 8317\n", "server.port"),
        ("auth-dir: /x\n", "oauth.auth-dir"),
        ("remote-management:\n  secret-key: x\n", "management"),
        ("openai-compatibility: []\n", "api-keys.openai-compatibility"),
        ("claude-api-key: []\n", "api-keys.claude"),
    ],
)
def test_gateway_extra_old_layout(tmp_path: Path, text: str, hint: str) -> None:
    error = _extra_error(tmp_path / "config", text)
    assert hint in _full_message(error)


@pytest.mark.parametrize(
    "text",
    [
        "api-keys:\n  claude: {name: x}\n",
        "requests:\n  payload:\n    override: {a: 1}\n",
    ],
)
def test_gateway_extra_lists_must_be_lists(tmp_path: Path, text: str) -> None:
    _extra_error(tmp_path / "config", text)


@pytest.mark.parametrize("text", ["- a\n- b\n", "key: [unclosed\n"])
def test_gateway_extra_bad_document(tmp_path: Path, text: str) -> None:
    error = _extra_error(tmp_path / "config", text)
    assert "gateway.extra.yaml" in error.message


def test_gateway_extra_syntax_error_on_key_line_hides_key(tmp_path: Path) -> None:
    secret = "VISIBLE-PLACEHOLDER-KEY-123"
    text = (
        "api-keys:\n"
        "  openai-compatibility:\n"
        "    - name: mine\n"
        "      api-key-entries:\n"
        f"        - api-key: {secret}: x\n"
    )
    error = _extra_error(tmp_path / "config", text)
    assert secret not in _full_message(error)
    assert "第 5 行" in error.message


@pytest.mark.parametrize("prefix", ["*", "!"])
def test_gateway_extra_alias_or_tag_error_hides_key(
    tmp_path: Path, prefix: str
) -> None:
    # 以 * 起头被读成未定义的别名、以 ! 起头被读成未知的标签，PyYAML 的说明会引用它
    secret = "VISIBLEPLACEHOLDERKEY123"
    text = (
        "api-keys:\n"
        "  openai-compatibility:\n"
        "    - name: mine\n"
        "      api-key-entries:\n"
        f"        - api-key: {prefix}{secret}\n"
    )
    error = _extra_error(tmp_path / "config", text)
    assert secret not in _full_message(error)
    assert "第 5 行" in error.message


# --------------------------------------------------------------------------
# claude.extra.json


def _write_claude_extra(tmp_path: Path, text: str) -> None:
    directory = tmp_path / "config"
    directory.mkdir(mode=0o700, exist_ok=True)
    (directory / "claude.extra.json").write_text(text, encoding="utf-8")


@pytest.mark.parametrize(
    "field", ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_MODEL"]
)
def test_claude_extra_rejects_reserved_env(tmp_path: Path, field: str) -> None:
    _write_claude_extra(tmp_path, '{"env": {"' + field + '": "private-marker"}}')
    with pytest.raises(ConfigError) as caught:
        config.load_claude_extra()
    assert field in caught.value.message
    assert "private-marker" not in str(caught.value)


@pytest.mark.parametrize(
    "raw", ["2030-01-01", "{1: private-marker, text: 2}", "&item [*item]"]
)
def test_gateway_extra_rejects_unrepresentable_values(tmp_path: Path, raw: str) -> None:
    directory = tmp_path / "config"
    directory.mkdir(mode=0o700, exist_ok=True)
    (directory / "gateway.extra.yaml").write_text(f"extra: {raw}\n", encoding="utf-8")
    with pytest.raises(ConfigError) as caught:
        config.load_gateway_extra()
    assert "extra" in caught.value.message
    assert "private-marker" not in str(caught.value)


def test_claude_extra_missing_is_empty() -> None:
    assert config.load_claude_extra() == {}


def test_claude_extra_blank_is_empty(tmp_path: Path) -> None:
    _write_claude_extra(tmp_path, "  \n")
    assert config.load_claude_extra() == {}


def test_claude_extra_object(tmp_path: Path) -> None:
    _write_claude_extra(tmp_path, '{"env": {"A": "1"}, "theme": "dark"}')
    assert config.load_claude_extra() == {"env": {"A": "1"}, "theme": "dark"}


@pytest.mark.parametrize("text", ["[1, 2]", "{bad json"])
def test_claude_extra_errors(tmp_path: Path, text: str) -> None:
    _write_claude_extra(tmp_path, text)
    with pytest.raises(ConfigError) as caught:
        config.load_claude_extra()
    assert "claude.extra.json" in caught.value.message
