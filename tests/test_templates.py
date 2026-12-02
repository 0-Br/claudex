"""起步文件、示例与 bash 补全。"""

import tomllib
from importlib import resources
from pathlib import Path

from conftest import Roots

from claudex import cli, config

REPO = Path(__file__).resolve().parent.parent
EXAMPLES = REPO / "examples"


def _template(name: str) -> str:
    return (resources.files("claudex") / "templates" / name).read_text(encoding="utf-8")


def test_starter_parses(tmp_path: Path) -> None:
    path = tmp_path / "claudex.toml"
    path.write_text(_template("claudex.toml"), encoding="utf-8")
    loaded = config.load_config(path)
    assert loaded.tiers.refs


def test_starter_covers_every_key() -> None:
    data = tomllib.loads(_template("claudex.toml"))
    assert set(data) == set(config.TOP_KEYS)
    assert set(data["gateway"]) == set(config.GATEWAY_KEYS)
    assert set(data["statusline"]) == set(config.STATUSLINE_KEYS)
    assert set(data["tiers"]) == set(config.TIER_KEYS)
    source_keys = {key for source in data["sources"].values() for key in source}
    assert source_keys == {"type", "models", "exclude", "base_url"}
    source_types = {source["type"] for source in data["sources"].values()}
    assert source_types == set(config.SOURCE_KEYS)
    model_keys = {key for entry in data["models"].values() for key in entry}
    assert model_keys == set(config.MODEL_KEYS)


def test_example_matches_starter() -> None:
    assert (EXAMPLES / "claudex.toml").read_text(encoding="utf-8") == _template(
        "claudex.toml"
    )


def test_gateway_extra_example_valid(roots: Roots) -> None:
    roots.config.mkdir(mode=0o700)
    text = (EXAMPLES / "gateway.extra.yaml").read_text(encoding="utf-8")
    (roots.config / "gateway.extra.yaml").write_text(text, encoding="utf-8")
    assert config.load_gateway_extra()


def test_claude_extra_example_valid(roots: Roots) -> None:
    roots.config.mkdir(mode=0o700)
    text = (EXAMPLES / "claude.extra.json").read_text(encoding="utf-8")
    (roots.config / "claude.extra.json").write_text(text, encoding="utf-8")
    assert config.load_claude_extra()


def test_completion_knows_commands_and_options() -> None:
    script = _template("completion.bash")
    for name in cli.COMMANDS:
        assert name in script, name
    for option in cli.LAUNCH_OPTIONS:
        assert option in script, option
    for tier in config.TIERS:
        assert tier in script
    assert "complete -F" in script


def test_only_new_templates() -> None:
    names = {p.name for p in (REPO / "src" / "claudex" / "templates").iterdir()}
    assert names == {"claudex.toml", "completion.bash"}
