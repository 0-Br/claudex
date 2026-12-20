"""`claudex.cli`：命令分发、启动选项与主线的命令（设计 §8）。

分发与启动选项在进程之内测，`launch.launch` 换成记录参数的替身（真实的启动在
`test_launch.py` 里以子进程测）；命令直接调用 `cli.main`。
"""

import json
import shlex
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import cast

import pytest

from claudex import __version__, cli, launch, lineup, paths, profiles, view
from claudex.config import Config, Tier, load_config
from claudex.gateway import process
from conftest import (
    CLIENT_KEY,
    FakeClaude,
    FakeGateway,
    Roots,
    complete,
    free_port,
    install_version,
)
from fake_gateway import definition
from fake_services import OPENROUTER_CATALOG, FakeServices

type WriteConfig = Callable[[str], Path]
type WriteKeys = Callable[..., dict[str, str]]

pytestmark = pytest.mark.usefixtures("instant_lineup_clock")

CONFIG = """
default_profile = "main"

[gateway]
port = {port}

[sources.sub]
type = "codex"

[sources.oa]
type = "openai"
base_url = "{base_url}"
models = ["model-h"]

[models."oa/model-h"]
context = 1000000

[profiles.main]
main = "sub/model-a"
fable = "sub/model-a"
opus = "sub/model-b"
sonnet = "sub/model-a"
haiku = "oa/model-h"
menu = ["sub", "oa"]

[profiles.alt]
main = "oa/model-h"
fable = "oa/model-h"
opus = "oa/model-h"
sonnet = "oa/model-h"
haiku = "oa/model-h"
"""


def _write(
    write_config: WriteConfig, *, base_url: str = "https://example.invalid/v1"
) -> Path:
    return write_config(CONFIG.format(port=free_port(), base_url=base_url))


class LaunchCall:
    """记下 `launch.launch` 收到的参数，代替 exec。

    真实的 `launch.launch` 不返回；替身返回之后 `cli.main` 的返回值没有意义，用例只看
    记下的参数。
    """

    def __init__(self) -> None:
        self.calls: list[tuple[launch.Selection, bool, list[str]]] = []
        self.saved_at_start: list[str | None] = []

    def __call__(
        self,
        config: Config,
        selection: launch.Selection,
        *,
        fast: bool,
        claude_args: list[str],
        gateway_extra: Mapping[str, object] | None = None,
        claude_extra: Mapping[str, object] | None = None,
        saved_at_start: str | None = None,
    ) -> int:
        del config, gateway_extra, claude_extra
        self.calls.append((selection, fast, list(claude_args)))
        self.saved_at_start.append(saved_at_start)
        return 0


@pytest.fixture
def launched(monkeypatch: pytest.MonkeyPatch) -> LaunchCall:
    recorder = LaunchCall()
    monkeypatch.setattr(launch, "launch", recorder)
    return recorder


def _state_untouched(roots: Roots) -> None:
    assert not roots.state.exists()


# --------------------------------------------------------------------------
# 分发


@pytest.mark.parametrize("word", ["nosuchcommand", "--resume", "modles", "-x"])
def test_unknown_first_word(
    word: str,
    roots: Roots,
    launched: LaunchCall,
    fake_claude: FakeClaude,
    write_config: WriteConfig,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write(write_config)
    assert cli.main([word]) == 2
    err = capsys.readouterr().err
    assert word in err
    assert "claudex -- --resume" in err
    _state_untouched(roots)
    assert launched.calls == []
    assert fake_claude.runs() == []


def test_unknown_word_lists_close_commands(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["modles"]) == 2
    assert "models" in capsys.readouterr().err


@pytest.mark.parametrize(
    "args",
    [
        ["--fast", "--resume"],
        ["--model", "opus", "-c"],
        ["--model"],
        ["--model", "--"],
        ["--fast", "--fast"],
        ["--all", "sub/model-a", "--opus", "sub/model-b"],
        ["--all", "sub/model-a", "--model", "opus"],
    ],
)
def test_bad_launch_options(
    args: list[str],
    roots: Roots,
    launched: LaunchCall,
    write_config: WriteConfig,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write(write_config)
    assert cli.main(args) == 2
    assert capsys.readouterr().err
    _state_untouched(roots)
    assert launched.calls == []


def test_no_arguments_launches(launched: LaunchCall, write_config: WriteConfig) -> None:
    _write(write_config)
    cli.main([])
    selection, fast, rest = launched.calls[0]
    assert (selection.main, fast, rest) == ("sub/model-a", False, [])


def test_launch_passes_saved_at_start(
    launched: LaunchCall, write_config: WriteConfig
) -> None:
    """启动入口把开头读出的保存交给 launch，同步之前的再读据此去重提示。"""
    _write(write_config)
    view.sync()
    path = view.view_dir() / "settings.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["model"] = "model-b"
    path.write_text(json.dumps(document), encoding="utf-8")
    cli.main([])
    assert launched.saved_at_start == ["model-b"]


def test_arguments_after_double_dash_pass_through(
    launched: LaunchCall, write_config: WriteConfig
) -> None:
    _write(write_config)
    cli.main(["--", "--resume", "--model", "x", "--", "y"])
    assert launched.calls[0][2] == ["--resume", "--model", "x", "--", "y"]


@pytest.mark.parametrize(
    ("args", "main", "tiers"),
    [
        (["--model", "opus"], "sub/model-b", {}),
        (["--model", "oa/model-h"], "oa/model-h", {}),
        (["--fable", "oa/model-h"], "sub/model-a", {"fable": "oa/model-h"}),
        (["--opus", "oa/model-h"], "sub/model-a", {"opus": "oa/model-h"}),
        (["--sonnet", "oa/model-h"], "sub/model-a", {"sonnet": "oa/model-h"}),
        (["--haiku", "sub/model-b"], "sub/model-a", {"haiku": "sub/model-b"}),
        (
            ["--all", "oa/model-h"],
            "oa/model-h",
            dict.fromkeys(("fable", "opus", "sonnet", "haiku"), "oa/model-h"),
        ),
    ],
)
def test_each_launch_option(
    args: list[str],
    main: str,
    tiers: dict[str, str],
    launched: LaunchCall,
    write_config: WriteConfig,
) -> None:
    _write(write_config)
    cli.main([*args, "--", "x"])
    selection, fast, rest = launched.calls[0]
    assert selection.main == main
    for tier, ref in tiers.items():
        assert selection.tiers[cast("Tier", tier)] == ref
    assert (fast, rest) == (False, ["x"])


def test_profile_option(launched: LaunchCall, write_config: WriteConfig) -> None:
    _write(write_config)
    cli.main(
        [
            "--profile",
            "alt",
            "--fable",
            "sub/model-a",
            "--opus",
            "sub/model-b",
            "--sonnet",
            "oa/model-h",
        ]
    )
    selection, _fast, _rest = launched.calls[0]
    assert selection.profile == "alt"
    assert selection.tiers["haiku"] == "oa/model-h"
    assert selection.tiers["sonnet"] == "oa/model-h"


def test_profile_with_all(launched: LaunchCall, write_config: WriteConfig) -> None:
    _write(write_config)
    cli.main(["--all", "sub/model-b", "--profile", "alt"])
    selection, _fast, _rest = launched.calls[0]
    assert selection.profile == "alt"
    assert set(selection.tiers.values()) == {"sub/model-b"}


def test_unknown_profile_is_usage_error(
    launched: LaunchCall,
    write_config: WriteConfig,
    roots: Roots,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write(write_config)
    assert cli.main(["--profile", "nope"]) == 2
    err = capsys.readouterr().err
    assert "nope" in err
    assert "main" in err
    assert "alt" in err
    assert launched.calls == []
    _state_untouched(roots)


def test_profile_option_needs_value(write_config: WriteConfig) -> None:
    _write(write_config)
    assert cli.main(["--profile"]) == 2
    assert cli.main(["--profile", "--", "x"]) == 2


def test_help_lists_profile_option(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["help"]) == 0
    out = capsys.readouterr().out
    assert "--profile <名>" in out
    assert "档" not in out.replace("档位", "")


def test_fast_option(launched: LaunchCall, write_config: WriteConfig) -> None:
    _write(write_config)
    cli.main(["--fast"])
    assert launched.calls[0][1] is True


def test_option_ref_to_unknown_source(
    launched: LaunchCall,
    write_config: WriteConfig,
    roots: Roots,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write(write_config)
    assert cli.main(["--opus", "nosuch/model-x"]) == 2
    assert "nosuch" in capsys.readouterr().err
    assert launched.calls == []
    _state_untouched(roots)


def test_launch_without_config(
    capsys: pytest.CaptureFixture[str], roots: Roots
) -> None:
    assert cli.main([]) == 1
    assert "claudex init" in capsys.readouterr().err
    _state_untouched(roots)


@pytest.mark.parametrize("args", [["--version"], ["-V"], ["version"]])
def test_version_without_config(
    args: list[str], capsys: pytest.CaptureFixture[str], roots: Roots
) -> None:
    assert cli.main(args) == 0
    assert capsys.readouterr().out == f"claudex {__version__}\n"
    assert not roots.config.exists()


@pytest.mark.parametrize("args", [["--help"], ["-h"], ["help"]])
def test_help(args: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    for name in cli.COMMANDS:
        assert name in out
    for option in cli.LAUNCH_OPTIONS:
        assert option in out


@pytest.mark.parametrize(
    "args",
    [
        ["init"],
        ["doctor", "--fix"],
        ["quota", "--refresh"],
        ["gateway", "start"],
        ["gateway", "stop", "--yes"],
        ["gateway", "restart", "--yes"],
        ["gateway", "status"],
        ["help"],
        ["-h"],
        ["version"],
        ["-V"],
    ],
)
def test_commands_without_positionals_reject_extra_argument(
    args: list[str], roots: Roots, fake_gateway: FakeGateway
) -> None:
    assert cli.main([*args, "unexpected"]) == 2
    assert not roots.config.exists()
    assert not roots.data.exists()
    assert not roots.cache.exists()
    _state_untouched(roots)
    assert fake_gateway.requests() == []


def test_tables() -> None:
    assert set(cli.COMMANDS) == {
        "init",
        "models",
        "profile",
        "doctor",
        "quota",
        "probe",
        "key",
        "login",
        "gateway",
        "completion",
        "version",
        "help",
    }
    assert cli.LAUNCH_OPTIONS == (
        "--profile",
        "--model",
        "--fable",
        "--opus",
        "--sonnet",
        "--haiku",
        "--all",
        "--fast",
    )


def test_entry_point_module(roots: Roots) -> None:
    result = subprocess.run(
        [sys.executable, "-I", "-m", "claudex.cli", "nosuchcommand"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 2
    assert result.stdout == ""
    _state_untouched(roots)


# --------------------------------------------------------------------------
# init


def test_init_creates_dirs_keys_and_config(
    roots: Roots, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["init"]) == 0
    for directory in (roots.config, roots.data, roots.data / "auth"):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    for name in ("client.key", "management.key"):
        assert stat.S_IMODE((roots.config / name).stat().st_mode) == 0o600
    assert (roots.config / "claudex.toml").is_file()
    out = capsys.readouterr().out
    assert "claudex.toml" in out
    client = (roots.config / "client.key").read_text(encoding="utf-8").strip()
    assert client not in out


def test_init_keeps_existing_files(
    roots: Roots, write_config: WriteConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(write_config)
    before = path.read_text(encoding="utf-8")
    assert cli.main(["init"]) == 0
    key_before = (roots.config / "client.key").read_bytes()
    capsys.readouterr()
    assert cli.main(["init"]) == 0
    assert path.read_text(encoding="utf-8") == before
    assert (roots.config / "client.key").read_bytes() == key_before
    assert "未做改动" in capsys.readouterr().out


# --------------------------------------------------------------------------
# key set


def test_key_set(
    write_config: WriteConfig,
    roots: Roots,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write(write_config)
    secret = "fake-key-typed-placeholder"
    monkeypatch.setattr("sys.stdin", _Stdin(secret + "\n"))
    assert cli.main(["key", "set", "oa"]) == 0
    path = roots.config / "keys" / "oa.key"
    assert path.read_text(encoding="utf-8") == secret + "\n"
    captured = capsys.readouterr()
    assert secret not in captured.out + captured.err


@pytest.mark.parametrize(
    "args", [["key", "set", "sub"], ["key", "set", "nope"], ["key"]]
)
def test_key_set_usage_errors(
    args: list[str],
    write_config: WriteConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write(write_config)
    monkeypatch.setattr("sys.stdin", _Stdin("fake-key-x\n"))
    assert cli.main(args) == 2


class _Stdin:
    """标准输入的替身：给定的文本，可以指定是否是终端。"""

    def __init__(self, text: str, *, tty: bool = False) -> None:
        self._text = text
        self._tty = tty

    def read(self) -> str:
        return self._text

    def isatty(self) -> bool:
        return self._tty


# --------------------------------------------------------------------------
# 网关的命令


@pytest.fixture
def gateway_ready(
    write_config: WriteConfig, write_keys: WriteKeys, fake_gateway: FakeGateway
) -> FakeGateway:
    """配置、key 与假网关的模型定义；网关不预先启动。"""
    _write(write_config)
    write_keys("oa")
    fake_gateway.set_data(
        {
            "definitions": {
                "codex": [
                    definition(
                        "model-a", context_length=1000000, levels=["low", "high"]
                    ),
                    definition("model-b", thinking=None),
                ]
            }
        }
    )
    return fake_gateway


def _start_pids(fake_gateway: FakeGateway) -> list[int]:
    return [
        int(str(e["pid"])) for e in fake_gateway.requests() if e.get("event") == "start"
    ]


def test_gateway_start_status_stop(
    gateway_ready: FakeGateway,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("sys.stdin", _Stdin(""))
    assert cli.main(["gateway", "start"]) == 0
    assert "网关已启动" in capsys.readouterr().out
    assert cli.main(["gateway", "start"]) == 0
    assert "网关已在运行" in capsys.readouterr().out
    assert cli.main(["gateway", "status"]) == 0
    out = capsys.readouterr().out
    assert "运行中" in out
    assert gateway_ready.version in out
    assert "通过" in out
    assert cli.main(["gateway", "stop"]) == 0
    assert "已停止" in capsys.readouterr().out
    assert cli.main(["gateway", "status"]) == 0
    assert "未运行" in capsys.readouterr().out


def test_login_and_doctor_refuse_unobservable_route_removal(
    gateway_ready: FakeGateway,
    capsys: pytest.CaptureFixture[str],
) -> None:
    extra = paths.gateway_extra_file()
    extra.write_text(
        json.dumps(
            {
                "api-keys": {
                    "openai-compatibility": [
                        {
                            "name": "legacy",
                            "base-url": "https://example.invalid/v1",
                            "keys": [{"api-key": "fake-legacy-key"}],
                            "models": [{"name": "model-a"}],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    assert cli.main(["gateway", "start"]) == 0
    capsys.readouterr()
    old_config = paths.gateway_config_file().read_bytes()
    old_digest = paths.gateway_digest_file().read_bytes()
    extra.write_text("{}", encoding="utf-8")
    paths.auth_dir().mkdir(mode=0o700, parents=True)
    assert cli.main(["login", "sub"]) == 1
    assert "无法核实运行中网关的来源切换" in capsys.readouterr().err
    assert cli.main(["doctor", "--fix"]) == 1
    assert "无法核实运行中网关的来源切换" in capsys.readouterr().out
    assert cli.main(["models", "sub", "--json"]) == 0
    captured = capsys.readouterr()
    assert "来源冲突" in captured.err
    assert [m["ref"] for m in json.loads(captured.out)["models"]] == ["sub/model-b"]
    assert paths.gateway_config_file().read_bytes() == old_config
    assert paths.gateway_digest_file().read_bytes() == old_digest
    assert len(_start_pids(gateway_ready)) == 1


def test_gateway_status_after_install_without_restart(
    gateway_ready: FakeGateway,
    roots: Roots,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["gateway", "start"]) == 0
    install_version(roots.gateway_versions, paths.gateway_link(), "0.0.2-test")
    capsys.readouterr()
    assert cli.main(["gateway", "status"]) == 0
    out = capsys.readouterr().out
    assert "已安装的版本：0.0.2-test" in out
    assert f"运行中的版本：{gateway_ready.version}" in out
    assert "claudex gateway restart" in out


def test_gateway_restart_with_yes(
    gateway_ready: FakeGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["gateway", "start"]) == 0
    assert cli.main(["gateway", "restart", "--yes"]) == 0
    assert "网关已启动" in capsys.readouterr().out
    assert len(_start_pids(gateway_ready)) == 2


def test_restart_invalid_fragment_keeps_gateway(gateway_ready: FakeGateway) -> None:
    assert cli.main(["gateway", "start"]) == 0
    config = _load()
    before = process.status(config)
    original = paths.gateway_config_file().read_bytes()
    paths.gateway_extra_file().write_text("server: null\n", encoding="utf-8")
    assert cli.main(["gateway", "restart", "--yes"]) == 1
    assert process.status(config) == before
    assert paths.gateway_config_file().read_bytes() == original
    assert len(_start_pids(gateway_ready)) == 1


def test_gateway_restart_aborts_when_stop_fails(
    gateway_ready: FakeGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    """端口上的网关不是 claudex 启动的：stop 报错，restart 随之中止，退出码 1。"""
    assert cli.main(["gateway", "start"]) == 0
    paths.gateway_pid_file().unlink()
    capsys.readouterr()
    assert cli.main(["gateway", "restart", "--yes"]) == 1
    captured = capsys.readouterr()
    assert "不是 claudex 启动的" in captured.err
    assert "已启动" not in captured.out
    assert len(_start_pids(gateway_ready)) == 1


def test_gateway_restart_reused_is_not_restart(
    gateway_ready: FakeGateway,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """stop 之后另一个 claudex 抢先启动了网关：沿用它，说明没有重启，退出码 1。"""
    assert cli.main(["gateway", "start"]) == 0
    capsys.readouterr()

    def reused(config: Config, *_args: object, **_kwargs: object) -> process.Running:
        return process.Running(None, config.port, started=False, rewritten=False)

    monkeypatch.setattr(process, "restart", reused)
    assert cli.main(["gateway", "restart", "--yes"]) == 1
    out = capsys.readouterr().out
    assert "网关已在运行，未重启" in out
    assert "已启动" not in out
    del gateway_ready


def test_gateway_stop_asks_on_terminal(
    gateway_ready: FakeGateway,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["gateway", "start"]) == 0
    monkeypatch.setattr("sys.stdin", _Stdin("", tty=True))
    answers = iter(["n"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    assert cli.main(["gateway", "stop"]) == 1
    assert "已取消" in capsys.readouterr().err
    assert process.status(_load()).running is True
    assert cli.main(["gateway", "stop", "--yes"]) == 0
    assert process.status(_load()).running is False


def _load() -> Config:
    return load_config(paths.config_file())


def test_gateway_unknown_action() -> None:
    assert cli.main(["gateway", "reload"]) == 2


# --------------------------------------------------------------------------
# models


def test_models_with_running_gateway(
    gateway_ready: FakeGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["gateway", "start"]) == 0
    capsys.readouterr()
    assert cli.main(["models"]) == 0
    out = capsys.readouterr().out
    assert "来源 sub（类型 codex）：模型定义取自网关" in out
    assert "来源 oa（类型 openai）" in out
    assert "  sub/model-a" in out
    assert "档位：low high" in out
    assert "medium→low" in out
    assert "档位：未核实" in out
    line_a = next(line for line in out.splitlines() if line.startswith("  sub/model-a"))
    assert "[主模型、fable 级别、sonnet 级别、menu]" in line_a
    line_h = next(line for line in out.splitlines() if line.startswith("  oa/model-h"))
    assert "[haiku 级别、menu]" in line_h
    assert "  主模型：sub/model-a" in out
    assert "  menu：sub、oa" in out
    assert "记住的主模型" not in out
    assert "AA" not in out
    assert "fable 档" not in out
    assert "profile main" in out
    assert CLIENT_KEY not in out


def test_models_without_readable_route_table(
    gateway_ready: FakeGateway,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["gateway", "start"]) == 0
    capsys.readouterr()
    paths.gateway_config_file().unlink()
    assert cli.main(["models", "--json"]) == 0
    output = capsys.readouterr()
    payload = json.loads(output.out)
    assert payload["gateway"] == "running"
    assert not any(model["usable"] for model in payload["models"])
    assert "无法核实" in output.err
    assert len(_start_pids(gateway_ready)) == 1


def test_models_waits_for_selected_profile_without_starting_gateway(
    gateway_ready: FakeGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["gateway", "start"]) == 0
    models = {"data": [{"id": "oa/model-h"}]}
    gateway_ready.set_data(
        {
            "startup": {"/v1/models": [models, models]},
            "definitions": {"codex": [definition("model-a"), definition("model-b")]},
        }
    )
    capsys.readouterr()
    assert cli.main(["models", "sub", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert [m["ref"] for m in payload["models"]] == ["sub/model-a", "sub/model-b"]
    assert len(_start_pids(gateway_ready)) == 1


def test_models_remembered_and_score(
    gateway_ready: FakeGateway,
    fake_services: FakeServices,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """记住的主模型列在 profile 之下；有目录条目的模型带智能指数。"""
    fake_services.openrouter.reply("GET", "/api/v1/models", OPENROUTER_CATALOG)
    monkeypatch.setattr(
        lineup, "OPENROUTER_MODELS_URL", f"{fake_services.openrouter.url}/api/v1/models"
    )
    config_file = paths.config_file()
    config_file.write_text(
        config_file.read_text(encoding="utf-8")
        + '[models."sub/model-a"]\ncatalog = "vendor/model-c"\n',
        encoding="utf-8",
    )
    profiles.remember("main", "sub/model-b", "sub/model-a")
    assert cli.main(["gateway", "start"]) == 0
    capsys.readouterr()
    assert cli.main(["models"]) == 0
    out = capsys.readouterr().out
    assert "  记住的主模型：sub/model-b" in out
    line_a = next(line for line in out.splitlines() if line.startswith("  sub/model-a"))
    assert "AA 61" in line_a
    assert cli.main(["models", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["remembered_main"] == "sub/model-b"
    by_ref = {m["ref"]: m for m in payload["models"]}
    assert by_ref["sub/model-a"]["aa_intelligence"] == 61
    assert by_ref["sub/model-b"]["aa_intelligence"] is None
    del gateway_ready


def _drop_context_of_model_h() -> None:
    config_file = paths.config_file()
    config_file.write_text(
        config_file.read_text(encoding="utf-8").replace(
            '[models."oa/model-h"]\ncontext = 1000000\n', ""
        ),
        encoding="utf-8",
    )


def test_completion_preserves_literal_model_chars(tmp_path: Path) -> None:
    words = _completion_refs("  sub/model-$UNSET  Model\n  sub/model-a  A\n", tmp_path)
    assert words == [r"sub/model-\$UNSET", "sub/model-a"]


def _completion_refs(models_output: str, tmp_path: Path) -> list[str]:
    """把 `claudex models` 的输出交给真实的补全脚本，取它补给 `--haiku` 的引用。"""
    return complete(
        tmp_path,
        cli.completion_script(),
        ["claudex", "--haiku", ""],
        models=models_output,
    )


def test_models_unusable_group_not_completed(
    gateway_ready: FakeGateway, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """不可用的模型另列一组，写明原因；补全脚本的抽取规则不取这一组的行。"""
    _drop_context_of_model_h()
    assert cli.main(["gateway", "start"]) == 0
    capsys.readouterr()
    assert cli.main(["models"]) == 0
    out = capsys.readouterr().out
    assert "不可用" in out
    lines = out.splitlines()
    group = lines.index(next(line for line in lines if line.startswith("不可用")))
    line_h = next(line for line in lines[group:] if "oa/model-h" in line)
    assert "无法取得输入上限" in line_h
    assert not any(line.startswith("  oa/model-h") for line in lines)
    refs = _completion_refs(out, tmp_path)
    assert "oa/model-h" not in refs
    assert refs == ["sub/model-a", "sub/model-b"]
    del gateway_ready


def test_models_json_usability(
    gateway_ready: FakeGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    _drop_context_of_model_h()
    assert cli.main(["gateway", "start"]) == 0
    capsys.readouterr()
    assert cli.main(["models", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    by_ref = {m["ref"]: m for m in payload["models"]}
    assert set(by_ref) == {"sub/model-a", "sub/model-b", "oa/model-h"}
    assert (
        by_ref["sub/model-a"]["usable"],
        by_ref["sub/model-a"]["unusable_reason"],
        by_ref["sub/model-a"]["input_limit"],
    ) == (True, None, 1000000 - lineup.RESERVE_DEFAULT)
    assert (
        by_ref["oa/model-h"]["usable"],
        by_ref["oa/model-h"]["unusable_reason"],
        by_ref["oa/model-h"]["input_limit"],
    ) == (False, "unknown", None)
    # 0.5 起只有 input_limit，不再有含义改变了的 context 键
    assert all("context" not in entry for entry in payload["models"])
    del gateway_ready


def test_models_profile_option(
    gateway_ready: FakeGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["gateway", "start"]) == 0
    capsys.readouterr()
    assert cli.main(["models", "--profile", "alt"]) == 0
    out = capsys.readouterr().out
    assert "profile alt" in out
    assert "  fable 级别：oa/model-h" in out
    line_a = next(line for line in out.splitlines() if line.startswith("  sub/model-a"))
    assert "级" not in line_a
    assert cli.main(["models", "--profile", "nope"]) == 2
    assert cli.main(["models", "--profile"]) == 2


DASH_PROFILE = """
[profiles.-x]
main = "sub/model-a"
fable = "sub/model-a"
opus = "sub/model-b"
sonnet = "sub/model-a"
haiku = "oa/model-h"
"""


def test_profile_value_starting_with_dash(
    gateway_ready: FakeGateway,
    launched: LaunchCall,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """models 与启动的 --profile 都把下一个词当作取值，即使它以 - 开头。"""
    config_file = paths.config_file()
    config_file.write_text(
        config_file.read_text(encoding="utf-8") + DASH_PROFILE, encoding="utf-8"
    )
    capsys.readouterr()
    assert cli.main(["models", "--profile", "-x"]) == 0
    assert "profile -x" in capsys.readouterr().out
    cli.main(["--profile", "-x"])
    assert launched.calls[0][0].profile == "-x"
    del gateway_ready


def test_help_matches_readme_commands(capsys: pytest.CaptureFixture[str]) -> None:
    """比对命令身份及完整用法，包括同一格中并列的子命令。"""
    readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(
        encoding="utf-8"
    )
    section = readme.split("## 9. 命令", 1)[1].split("\n## ", 1)[0]
    assert cli.main(["help"]) == 0
    rows = capsys.readouterr().out.split("\n命令：\n")[1].splitlines()
    names = {row.split()[0] for row in rows}
    assert names == set(cli.COMMANDS)
    documented: set[str] = set()
    for row in section.splitlines():
        if not row.startswith("| `claudex "):
            continue
        values = row.split(" | ")[0].split("`")[1::2]
        name = values[0].split()[1]
        if name == "gateway":
            assert values == [
                "claudex gateway start",
                "stop",
                "restart",
                "status",
                "install [版本]",
            ]
            syntax = "gateway start|stop|restart|status|install [版本]"
        elif name == "profile":
            assert values == [
                "claudex profile reset <名>",
                "claudex profile reset --all",
            ]
            syntax = "profile reset <名>|--all"
        elif name == "version":
            assert values == ["claudex version", "claudex help"]
            assert row.split(" | ")[1].split("`")[1::2] == [
                *cli.VERSION_ALIASES,
                *cli.HELP_ALIASES,
            ]
            documented.update(("version", "help"))
            continue
        else:
            (usage,) = values
            syntax = usage.removeprefix("claudex ")
        documented.add(name)
        if syntax != name:
            line = next(item for item in rows if item.split()[0] == name)
            assert line.split(None, 1)[1].partition("：")[0] == syntax
    assert documented == names


def test_models_filters_missing_and_origins_but_preserves_profile(
    gateway_ready: FakeGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    config_file = paths.config_file()
    text = config_file.read_text(encoding="utf-8")
    config_file.write_text(
        text.replace(
            'type = "codex"', 'type = "codex"\nmodels = ["model-a", "model-b"]'
        ),
        encoding="utf-8",
    )
    assert cli.main(["gateway", "start"]) == 0
    gateway_ready.set_data(
        {
            "definitions": {"codex": [definition("model-a"), definition("model-b")]},
            "hidden": ["oa/model-h", "model-a", "model-b"],
        }
    )
    capsys.readouterr()
    assert cli.main(["models", "sub", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload["origins"]) == {"sub"}
    assert set(payload["missing"]) == {"sub/model-a", "sub/model-b"}
    assert payload["profile"] == "main"
    assert cli.main(["models", "sub"]) == 0
    text = capsys.readouterr().out
    assert "[!] oa/model-h" not in text
    assert "haiku 级别：oa/model-h" in text


def test_models_json(
    gateway_ready: FakeGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["gateway", "start"]) == 0
    capsys.readouterr()
    assert cli.main(["models", "sub", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    refs = [m["ref"] for m in payload["models"]]
    assert refs == ["sub/model-a", "sub/model-b"]
    first = payload["models"][0]
    assert first["rewrites"] == {"medium": "low", "xhigh": "high", "max": "high"}
    assert first["roles"] == ["main", "fable", "sonnet"]
    assert first["menu"] is True
    assert first["aa_intelligence"] is None
    for gone in ("tier", "defaults", "borrowed"):
        assert gone not in first
    assert "unresolved" not in payload
    assert payload["remembered_main"] is None
    assert payload["profile"] == "main"
    assert payload["models"][1]["efforts"] is None
    assert payload["models"][1]["roles"] == ["opus"]
    assert cli.main(["models", "sub", "--json", "--profile", "alt"]) == 0
    alt = json.loads(capsys.readouterr().out)
    assert [(m["roles"], m["menu"]) for m in alt["models"]] == [
        ([], False),
        ([], False),
    ]


# --------------------------------------------------------------------------
# profile reset


def test_profile_reset_separates_all_from_name(write_config: WriteConfig) -> None:
    path = _write(write_config)
    path.write_text(path.read_text() + DASH_PROFILE.replace("-x", "--all"))
    profiles.remember("main", "sub/model-b", "sub/model-a")
    profiles.remember("--all", "sub/model-b", "sub/model-a")
    assert cli.main(["profile", "reset", "--", "--all", "extra"]) == 2
    assert set(profiles.read()) == {"main", "--all"}
    assert cli.main(["profile", "reset", "--", "--all"]) == 0
    assert set(profiles.read()) == {"main"}
    assert cli.main(["profile", "reset", "--all"]) == 0
    assert not profiles.read()


@pytest.mark.parametrize("command", ["models", "probe", "key", "login"])
def test_dash_source_positionals(
    gateway_ready: FakeGateway,
    command: str,
    roots: Roots,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = paths.config_file()
    path.write_text(path.read_text().replace("oa", "-oa").replace("sub", "-sub"))
    other = paths.source_key_file("oa")
    original = other.read_bytes()
    (roots.data / "auth").mkdir(mode=0o700, parents=True)
    if command == "key":
        target = paths.source_key_file("-oa")
        target.touch(mode=0o600)
        assert cli.main(["models", "--upstream", "--", "-oa"]) == 1
        suggestion = capsys.readouterr().err.split("运行 claudex ")[-1].split("，")[0]
        args = shlex.split(suggestion)
        assert args == ["key", "set", "--", "-oa"]
        monkeypatch.setattr("sys.stdin", _Stdin("fake-replacement\n"))
        assert cli.main(args) == 0
        assert target.read_bytes() == b"fake-replacement\n"
        assert other.read_bytes() == original
    elif command == "login":
        assert cli.main(["login", "--", "-sub"]) == 0
        assert (roots.data / "auth" / "codex-fake.json").is_file()
    elif command == "probe":
        assert cli.main(["probe", "--", "-sub/model-a"]) == 0
        assert any(r.get("path") == "/v1/messages" for r in gateway_ready.requests())
    else:
        assert cli.main(["models", "--json", "--", "-oa"]) == 0
        assert [m["ref"] for m in json.loads(capsys.readouterr().out)["models"]] == [
            "-oa/model-h"
        ]


def test_profile_reset_one(write_config: WriteConfig) -> None:
    _write(write_config)
    profiles.remember("main", "sub/model-b", "sub/model-a")
    profiles.remember("alt", "oa/model-h", "oa/model-h")
    assert cli.main(["profile", "reset", "main"]) == 0
    assert set(profiles.read()) == {"alt"}
    # 已有的 profile 没有记录：不报错
    assert cli.main(["profile", "reset", "main"]) == 0


def test_profile_reset_record_only_name(write_config: WriteConfig) -> None:
    """配置里已经没有这个 profile、但留有记录时同样可以删。"""
    _write(write_config)
    profiles.remember("gone", "sub/model-b", "sub/model-b")
    assert cli.main(["profile", "reset", "gone"]) == 0
    assert profiles.read() == {}


def test_profile_reset_name_starting_with_dash(write_config: WriteConfig) -> None:
    """profile 名可以以 - 起头：reset 之后的取值原样当作名字。"""
    _write(write_config)
    config_file = paths.config_file()
    config_file.write_text(
        config_file.read_text(encoding="utf-8") + DASH_PROFILE, encoding="utf-8"
    )
    profiles.remember("-x", "sub/model-b", "sub/model-a")
    assert cli.main(["profile", "reset", "-x"]) == 0
    assert profiles.read() == {}


def test_profile_reset_all(write_config: WriteConfig) -> None:
    _write(write_config)
    profiles.remember("main", "sub/model-b", "sub/model-a")
    profiles.remember("gone", "sub/model-b", "sub/model-b")
    assert cli.main(["profile", "reset", "--all"]) == 0
    assert profiles.read() == {}
    assert not paths.profiles_file().exists()


@pytest.mark.parametrize(
    "args",
    [["profile"], ["profile", "reset"], ["profile", "drop", "main"]],
)
def test_profile_usage_errors(write_config: WriteConfig, args: list[str]) -> None:
    _write(write_config)
    assert cli.main(args) == 2


def test_profile_reset_unknown_name(
    write_config: WriteConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(write_config)
    profiles.remember("main", "sub/model-b", "sub/model-a")
    assert cli.main(["profile", "reset", "nope"]) == 2
    err = capsys.readouterr().err
    assert "nope" in err
    assert "main" in err
    assert set(profiles.read()) == {"main"}


def test_models_with_unreadable_records(
    gateway_ready: FakeGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    """记录文件读不出：models 只提示，不中止。"""
    path = paths.ensure_private_dir(paths.state_dir()) / "profiles.json"
    path.write_text("{bad", encoding="utf-8")
    assert cli.main(["models", "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["remembered_main"] is None
    assert str(path) in captured.err
    del gateway_ready


def test_models_without_gateway(
    gateway_ready: FakeGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["models"]) == 0
    captured = capsys.readouterr()
    assert "网关未运行" in captured.err
    assert "未与网关核对" in captured.err
    assert "仅取自缓存" not in captured.err
    assert "oa/model-h" in captured.out
    assert "来源 sub（类型 codex）：模型定义未取得，网关与缓存中均没有" in captured.out
    assert _start_pids(gateway_ready) == []


def test_models_upstream(
    write_config: WriteConfig,
    write_keys: WriteKeys,
    fake_services: FakeServices,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write(write_config, base_url=f"{fake_services.openrouter.url}/v1")
    keys = write_keys("oa")
    fake_services.openrouter.reply(
        "GET", "/v1/models", {"data": [{"id": "model-h"}, {"id": "model-k"}]}
    )
    assert cli.main(["models", "oa", "--upstream"]) == 0
    assert capsys.readouterr().out == "model-h\nmodel-k\n"
    request = fake_services.openrouter.requests[0]
    assert request.headers["authorization"] == f"Bearer {keys['oa']}"


def test_upstream_redirect_hides_address_and_does_not_follow(
    write_config: WriteConfig,
    write_keys: WriteKeys,
    fake_services: FakeServices,
    capsys: pytest.CaptureFixture[str],
) -> None:
    service = fake_services.openrouter
    _write(write_config, base_url=f"{service.url}/private-marker")
    write_keys("oa")
    service.redirect("/private-marker/models", fake_services.releases.url + "/target")
    assert cli.main(["models", "oa", "--upstream"]) == 1
    error = capsys.readouterr().err
    assert len(fake_services.releases.requests) == 0
    assert "private-marker" not in error
    assert "302" in error


def test_models_upstream_truncated_body_fails_without_retry(
    write_config: WriteConfig,
    write_keys: WriteKeys,
    fake_services: FakeServices,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write(write_config, base_url=f"{fake_services.openrouter.url}/v1")
    write_keys("oa")
    fake_services.openrouter.reply_truncated("GET", "/v1/models", b'{"data": [')
    assert cli.main(["models", "oa", "--upstream"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "请求上游" in captured.err
    assert [r.path for r in fake_services.openrouter.requests] == ["/v1/models"]


def test_models_upstream_needs_generic_source(
    write_config: WriteConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(write_config)
    assert cli.main(["models", "sub", "--upstream"]) == 2
    assert cli.main(["models", "--upstream"]) == 2
    assert cli.main(["models", "nope"]) == 2
    capsys.readouterr()


# --------------------------------------------------------------------------
# login


def test_login_runs_gateway_login(
    gateway_ready: FakeGateway, roots: Roots, capsys: pytest.CaptureFixture[str]
) -> None:
    (roots.data / "auth").mkdir(mode=0o700, parents=True)
    assert cli.main(["login", "sub"]) == 0
    assert (roots.data / "auth" / "codex-fake.json").is_file()
    start = next(e for e in gateway_ready.requests() if e.get("event") == "start")
    argv = start["argv"]
    assert isinstance(argv, list)
    assert argv[:2] == ["-config", str(paths.gateway_config_file())]
    assert "-codex-device-login" in argv
    capsys.readouterr()


def test_login_usage_errors(gateway_ready: FakeGateway, roots: Roots) -> None:
    (roots.data / "auth").mkdir(mode=0o700, parents=True)
    assert cli.main(["login", "oa"]) == 2
    assert cli.main(["login"]) == 2
    assert cli.main(["login", "nope"]) == 2
    del gateway_ready


def test_login_without_data_dir(gateway_ready: FakeGateway) -> None:
    assert cli.main(["login", "sub"]) == 1
    del gateway_ready


# --------------------------------------------------------------------------
# completion


def test_completion_bash(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["completion", "bash"]) == 0
    assert "complete -F _claudex claudex" in capsys.readouterr().out
    assert cli.main(["completion", "zsh"]) == 2


def _complete(script: Path, tmp_path: Path, words: list[str], cword: int) -> list[str]:
    assert cword == len(words) - 1
    return complete(
        tmp_path,
        script.read_text(),
        words,
        models="header\n  sub/model-a  Model A\n  oa/model-h  H\n",
    )


def test_completion_uses_toml_and_disambiguates_reset(
    tmp_path: Path,
    write_config: WriteConfig,
    capsys: pytest.CaptureFixture[str],
    roots: Roots,
) -> None:
    path = _write(write_config)
    path.write_text(
        path.read_text().replace("[sources.oa]", '[ sources . "oa" ]')
        + DASH_PROFILE.replace("profiles.-x", ' profiles . "--all" ')
    )
    assert cli.main(["completion", "bash"]) == 0
    script = tmp_path / "completion.bash"
    script.write_text(capsys.readouterr().out)
    assert _complete(script, tmp_path, ["claudex", "key", "set", "o"], 3) == ["oa"]
    words = ["claudex", "profile", "reset"]
    assert "--all" not in _complete(script, tmp_path, [*words, ""], 3)
    candidates = _complete(script, tmp_path, [*words, "--", "--a"], 4)
    assert candidates == ["--all"]
    assert not roots.cache.exists()
    assert not roots.state.exists()
    profiles.remember("--all", "sub/model-a", "sub/model-a")
    profiles.remember("main", "sub/model-b", "sub/model-a")
    assert cli.main([*words[1:], "--", *candidates]) == 0
    assert set(profiles.read()) == {"main"}


@pytest.mark.parametrize("command", [["models"], ["key", "set"], ["login"], ["probe"]])
def test_completion_offers_dash_names_only_after_separator(
    tmp_path: Path, write_config: WriteConfig, command: list[str]
) -> None:
    path = _write(write_config)
    path.write_text(path.read_text().replace("oa", "-oa").replace("sub", "-sub"))
    script = cli.completion_script()
    start = ["claudex", *command]
    models = "  -oa/model-h  H\n"
    plain = complete(tmp_path, script, [*start, "-"], models=models)
    assert "--" in plain
    assert "-oa" not in plain
    assert "-oa/model-h" not in plain
    escaped = complete(tmp_path, script, [*start, "--", "-oa"], models=models)
    assert escaped == (["-oa/model-h"] if command == ["probe"] else ["-oa"])
    if command == ["models"]:
        assert complete(tmp_path, script, [*start, "--profile", "--", "--j"]) == [
            "--json"
        ]


def test_completion_behaviour(
    tmp_path: Path, write_config: WriteConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(write_config)
    assert cli.main(["completion", "bash"]) == 0
    script = tmp_path / "completion.bash"
    script.write_text(capsys.readouterr().out, encoding="utf-8")
    assert "gateway" in _complete(script, tmp_path, ["claudex", "g"], 1)
    assert _complete(script, tmp_path, ["claudex", "--opus", ""], 2) == [
        "sub/model-a",
        "oa/model-h",
    ]
    assert "opus" in _complete(script, tmp_path, ["claudex", "--model", ""], 2)
    assert _complete(script, tmp_path, ["claudex", "key", "set", ""], 3) == [
        "sub",
        "oa",
    ]
    assert _complete(script, tmp_path, ["claudex", "login", "s"], 2) == ["sub"]
    assert _complete(script, tmp_path, ["claudex", "--", "--re"], 2) == []
