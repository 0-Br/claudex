"""起步文件、示例与 bash 补全。"""

import os
import shlex
import subprocess
import tomllib
from importlib import resources
from pathlib import Path

import pytest

from claudex import cli, config, lineup
from conftest import Roots

REPO = Path(__file__).resolve().parent.parent
EXAMPLES = REPO / "examples"


def _template(name: str) -> str:
    return (resources.files("claudex") / "templates" / name).read_text(encoding="utf-8")


def test_starter_parses(tmp_path: Path) -> None:
    path = tmp_path / "claudex.toml"
    path.write_text(_template("claudex.toml"), encoding="utf-8")
    loaded = config.load_config(path)
    assert set(loaded.profiles) == {"daily", "sub"}
    for name, profile in loaded.profiles.items():
        assert tuple(profile.tiers) == config.TIERS, name
    # 起步文件的 menu 两种写法各有一例：来源名与模型引用
    menu = loaded.profiles["daily"].menu
    assert any("/" in item for item in menu)
    assert any("/" not in item for item in menu)


def test_starter_covers_every_key() -> None:
    data = tomllib.loads(_template("claudex.toml"))
    assert set(data) == set(config.TOP_KEYS)
    assert set(data["gateway"]) == set(config.GATEWAY_KEYS)
    assert set(data["statusline"]) == set(config.STATUSLINE_KEYS)
    profile_keys = {key for entry in data["profiles"].values() for key in entry}
    assert profile_keys == set(config.PROFILE_KEYS)
    source_keys = {key for source in data["sources"].values() for key in source}
    assert source_keys == {"type", "models", "exclude", "base_url"}
    source_types = {source["type"] for source in data["sources"].values()}
    assert source_types == set(config.SOURCE_KEYS)
    model_keys = {key for entry in data["models"].values() for key in entry}
    assert model_keys == set(config.MODEL_KEYS)


def test_starter_context_is_input_limit() -> None:
    """起步文件不写 compact_factor；示例的 context 达标，注释写明它是输入上限。"""
    text = _template("claudex.toml")
    assert "compact_factor" not in text
    assert "一次请求最多能送入的输入" in text
    contexts = [
        entry["context"]
        for entry in tomllib.loads(text)["models"].values()
        if "context" in entry
    ]
    assert contexts
    assert all(value >= lineup.MIN_INPUT for value in contexts)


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


@pytest.mark.parametrize(
    ("words", "expected"),
    [
        (["claudex", "--profile", ""], ["daily", "sub"]),
        (["claudex", "--fast", "--profile", "d"], ["daily"]),
        (["claudex", "models", "--pro"], ["--profile"]),
        (["claudex", "--pro"], ["--profile"]),
        (["claudex", "profile", ""], ["reset"]),
        (["claudex", "profile", "reset", ""], ["daily", "sub", "--all"]),
        (["claudex", "profile", "reset", "-"], ["--all"]),
    ],
)
def test_completion_profile_names(
    roots: Roots, tmp_path: Path, words: list[str], expected: list[str]
) -> None:
    roots.config.mkdir(mode=0o700)
    (roots.config / "claudex.toml").write_text(_template("claudex.toml"), "utf-8")
    script = tmp_path / "completion.bash"
    script.write_text(_template("completion.bash"), encoding="utf-8")
    driver = (
        f"source {shlex.quote(str(script))}\n"
        f"COMP_WORDS=({' '.join(shlex.quote(word) for word in words)})\n"
        f"COMP_CWORD={len(words) - 1}\n"
        "_claudex\n"
        'printf "%s\\n" "${COMPREPLY[@]}"\n'
    )
    result = subprocess.run(
        ["bash", "-c", driver],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "CLAUDEX_CONFIG_DIR": str(roots.config)},
        timeout=10,
    )
    assert result.stdout.split() == expected


def test_completion_refs_from_models_output(
    roots: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """补全从 claudex models 的文本输出里只取模型一行的引用，不取 profile 的各行。"""
    roots.config.mkdir(mode=0o700)
    (roots.config / "claudex.toml").write_text(_template("claudex.toml"), "utf-8")
    assert cli.main(["models"]) == 0
    output = tmp_path / "models.txt"
    output.write_text(capsys.readouterr().out, encoding="utf-8")
    assert "  主模型：" in output.read_text(encoding="utf-8")
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    fake = bin_dir / "claudex"
    fake.write_text(f"#!/bin/sh\ncat {shlex.quote(str(output))}\n", encoding="utf-8")
    fake.chmod(0o755)
    script = tmp_path / "completion.bash"
    script.write_text(_template("completion.bash"), encoding="utf-8")
    driver = (
        f"source {shlex.quote(str(script))}\n"
        "COMP_WORDS=(claudex --opus '')\n"
        "COMP_CWORD=2\n"
        "_claudex\n"
        'printf "%s\\n" "${COMPREPLY[@]}"\n'
    )
    result = subprocess.run(
        ["bash", "-c", driver],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        timeout=10,
    )
    # 网关没有运行、也没有缓存：清单只有配置里列明、并且写了达标 context 的模型；
    # 取不到上下文的模型列在“不可用”一组，补全不取
    loaded = config.load_config(roots.config / "claudex.toml")
    found = lineup.build_lineup(loaded, None)
    expected = [model.ref for model in found.models]
    assert expected == [
        "or/vendor/model-c",
        "mine/model-h",
        "plan/model-e",
        "plan/model-f",
    ]
    assert result.stdout.split() == expected


def test_only_new_templates() -> None:
    names = {p.name for p in (REPO / "src" / "claudex" / "templates").iterdir()}
    assert names == {"claudex.toml", "completion.bash"}
