"""`claudex.doctor`：分节的诊断与修复（设计 §9）。

每一节都有正常与问题两种用例，每一类修复各有用例；诊断对使用者的 Claude 配置只读，
带 `--fix` 时同样不改。
"""

import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from claudex import cli, doctor, lineup, paths, profiles, view
from claudex.config import load_config
from claudex.doctor import Finding
from claudex.gateway import process
from conftest import (
    FakeGateway,
    MainClaude,
    Roots,
    copied_version,
    free_port,
    install_version,
    point_link,
)
from fake_gateway import DATA_NAME, LOG_NAME, cooldown, credential, definition

pytestmark = pytest.mark.usefixtures("instant_lineup_clock")

type WriteConfig = Callable[[str], Path]
type WriteKeys = Callable[..., dict[str, str]]

PLACEHOLDER = "VISIBLE-PLACEHOLDER-VALUE"
DIR_MODE = 0o700
SECTIONS = {"配置", "key 与登录", "网关", "模型", "profile", "Claude Code", "视图"}

CONFIG = """
[gateway]
port = {port}

[sources.sub]
type = "codex"

[sources.oa]
type = "openai"
base_url = "https://example.invalid/v1"
models = ["model-h"]

[models."oa/model-h"]
efforts = ["low", "high"]
context = 1000000

[profiles.main]
main = "sub/model-a"
fable = "sub/model-a"
opus = "sub/model-a"
sonnet = "sub/model-a"
haiku = "oa/model-h"
menu = ["sub", "oa"]
"""


def _defs() -> dict[str, object]:
    return {
        "definitions": {"codex": [definition("model-a", context_length=1000000)]},
        "credentials": [credential("codex", "1", "user@example.invalid")],
    }


@pytest.fixture
def ready(
    write_config: WriteConfig,
    write_keys: WriteKeys,
    fake_gateway: FakeGateway,
    roots: Roots,
    main_claude: MainClaude,
) -> Iterator[Path]:
    """一套健康的环境：配置、key、数据目录、运行中的网关、同步过的视图目录。

    用例结束时断言伪造的主配置没有变化（用例里自己改的除外，见 `_restore`）。
    """
    config_file = write_config(CONFIG.format(port=free_port()))
    write_keys("oa")
    (roots.data / "auth").mkdir(mode=0o700, parents=True)
    roots.data.chmod(0o700)
    fake_gateway.set_data(_defs())
    cfg = load_config(config_file)
    process.ensure_running(cfg, lineup.static_metadata(cfg))
    view.sync()
    before = (main_claude.dir / "settings.json").read_bytes()
    yield config_file
    assert (main_claude.dir / "settings.json").read_bytes() == before


def _run(config_file: Path, *, fix: bool = False) -> list[Finding]:
    return doctor.run(config_file, fix=fix)


def _of(findings: list[Finding], section: str) -> list[Finding]:
    return [f for f in findings if f.section == section]


def _levels(findings: list[Finding], section: str) -> set[str]:
    return {f.level for f in _of(findings, section)}


def _text(findings: list[Finding]) -> str:
    return "\n".join(f"{f.message} {f.fix or ''}" for f in findings)


# --------------------------------------------------------------------------
# 健康的环境


def test_healthy(ready: Path) -> None:
    findings = _run(ready)
    assert {f.section for f in findings} == SECTIONS
    assert [f for f in findings if f.level == "fail"] == []


def test_doctor_fix_preserves_live_record_when_configured_port_changes(
    ready: Path,
) -> None:
    path = paths.gateway_pid_file()
    before = path.read_bytes()
    current = load_config(ready)
    text = ready.read_text(encoding="utf-8")
    ready.write_text(
        text.replace(f"port = {current.port}", f"port = {free_port()}"),
        encoding="utf-8",
    )
    findings = _run(ready, fix=True)
    assert path.read_bytes() == before
    assert "fail" in _levels(findings, "网关")


def test_doctor_checks_last_round_credentials_and_lineup(
    ready: Path, fake_gateway: FakeGateway
) -> None:
    routes = {"data": [{"id": "oa/model-h"}]}
    fake_gateway.set_data(
        {
            **_defs(),
            "startup": {
                "/v1/models": [routes, routes],
                "/v8/management/credentials": [{"files": []}],
            },
        }
    )
    before = len(fake_gateway.requests())
    findings = _run(ready)
    assert not [f for f in findings if f.level == "fail"]
    assert "来源 sub 有可用的凭据" in _text(_of(findings, "key 与登录"))
    assert "没有凭据" not in _text(_of(findings, "key 与登录"))
    assert [e.get("path") for e in fake_gateway.requests()[before:]].count(
        "/v8/management/credentials"
    ) == 2


def test_doctor_rechecks_empty_sibling_before_reporting(
    ready: Path, fake_gateway: FakeGateway
) -> None:
    endpoint = "/v8/management/credentials/models"
    sibling = credential("antigravity", "2", "other@example.invalid")
    fake_gateway.set_data(
        {
            **_defs(),
            "credentials": [sibling, credential("codex", "1", "user@example.invalid")],
            "startup": {endpoint: [{"models": []}]},
            "registrations": {str(sibling["name"]): ["oa/model-h"]},
        }
    )
    before = len(fake_gateway.requests())
    findings = _run(ready)
    seen = [event.get("path") for event in fake_gateway.requests()[before:]]
    assert seen.count(endpoint) == 4
    assert any(
        f.level == "fail" and "oa/model-h" in f.message and "冲突" in f.message
        for f in _of(findings, "profile")
    )
    assert not paths.definitions_cache_file().exists()


def test_doctor_waits_for_required_credential_alone(
    ready: Path, fake_gateway: FakeGateway
) -> None:
    credential_path = "/v8/management/credentials"
    fake_gateway.set_data({**_defs(), "startup": {credential_path: [{"files": []}]}})
    before = len(fake_gateway.requests())
    findings = _run(ready)
    text = _text(_of(findings, "key 与登录"))
    assert "来源 sub 有可用的凭据" in text
    assert "没有凭据" not in text
    assert [e.get("path") for e in fake_gateway.requests()[before:]].count(
        credential_path
    ) == 2
    assert not paths.definitions_cache_file().exists()


def test_doctor_does_not_retry_rejected_credentials_while_route_converges(
    ready: Path,
    fake_gateway: FakeGateway,
) -> None:
    paths.management_key_file().write_text("d" * 64 + "\n", encoding="utf-8")
    routes = {"data": [{"id": "model-a"}]}
    fake_gateway.set_data({**_defs(), "startup": {"/v1/models": [routes, routes]}})
    before = len(fake_gateway.requests())
    findings = _run(ready)
    seen = [entry.get("path") for entry in fake_gateway.requests()[before:]]
    assert seen.count("/v1/models") == 3
    assert seen.count("/v8/management/credentials") == 1
    assert seen.count("/v8/management/routing/model-definitions/codex") == 1
    assert "401" in _text(_of(findings, "key 与登录"))
    issues = [
        f.message for f in findings if "oa/model-h" in f.message and f.level == "fail"
    ]
    assert issues
    assert all("无法核实模型来源" in message for message in issues)


# --------------------------------------------------------------------------
# 配置


def test_config_unparsable(ready: Path) -> None:
    ready.write_text("colour = 1\n", encoding="utf-8")
    findings = _run(ready)
    assert "fail" in _levels(findings, "配置")
    assert "colour" in _text(_of(findings, "配置"))
    assert {f.section for f in findings} == SECTIONS


def test_gateway_extra_syntax_error_hides_key(
    ready: Path, roots: Roots, capsys: pytest.CaptureFixture[str]
) -> None:
    (roots.config / "gateway.extra.yaml").write_text(
        "api-keys:\n"
        "  openai-compatibility:\n"
        "    - name: mine\n"
        "      api-key-entries:\n"
        f"        - api-key: {PLACEHOLDER}: x\n",
        encoding="utf-8",
    )
    findings = _run(ready)
    assert "gateway.extra.yaml" in _text(findings)
    assert PLACEHOLDER not in _text(findings)
    cli.main(["doctor", "--json"])
    assert PLACEHOLDER not in capsys.readouterr().out


def test_legacy_state_files_reported_and_removed(ready: Path, roots: Roots) -> None:
    legacy = [roots.state / "quota.json", roots.state / "gateway-start.lock"]
    for path in legacy:
        path.write_text("{}", encoding="utf-8")
    (roots.state / "rollouts").mkdir()
    (roots.state / "rollouts" / "a.json").write_text("{}", encoding="utf-8")
    sessions = paths.ensure_private_dir(paths.sessions_dir())
    (sessions / "old.profile.json").write_text("{}", encoding="utf-8")
    (sessions / "old.settings.json").write_text("{}", encoding="utf-8")
    keep = sessions / "0123456789abcdef.settings.json"
    keep.write_text("{}", encoding="utf-8")
    findings = _run(ready)
    assert "warn" in _levels(findings, "配置")
    assert "quota.json" in _text(_of(findings, "配置"))
    _run(ready, fix=True)
    for path in [*legacy, roots.state / "rollouts", sessions / "old.profile.json"]:
        assert not path.exists()
    assert not (sessions / "old.settings.json").exists()
    assert keep.exists()


def test_old_fragments_reported_not_removed(ready: Path, roots: Roots) -> None:
    base = roots.config / "gateway.base.yaml"
    base.write_text("port: 1\n", encoding="utf-8")
    findings = _run(ready, fix=True)
    assert "gateway.base.yaml" in _text(_of(findings, "配置"))
    assert base.exists()


# --------------------------------------------------------------------------
# key 与登录


def test_key_permission_fixed(ready: Path, roots: Roots) -> None:
    key = roots.config / "client.key"
    key.chmod(0o644)
    findings = _run(ready)
    assert "fail" in _levels(findings, "key 与登录")
    _run(ready, fix=True)
    assert key.stat().st_mode & 0o777 == 0o600
    assert "fail" not in _levels(_run(ready), "key 与登录")


def test_dir_permission_fixed(ready: Path, roots: Roots) -> None:
    roots.config.chmod(0o755)
    assert "warn" in _levels(_run(ready), "key 与登录")
    _run(ready, fix=True)
    assert roots.config.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize(
    ("target", "wide", "mode"),
    [
        (paths.gateway_config_file, 0o644, 0o600),
        (paths.state_dir, 0o755, DIR_MODE),
        (paths.cache_dir, 0o755, DIR_MODE),
        (lambda: view.view_dir() / view.SETTINGS_NAME, 0o644, 0o600),
        (lambda: view.view_dir() / view.SYNCED_NAME, 0o644, 0o600),
    ],
)
def test_generated_files_permission_fixed(
    ready: Path, target: Callable[[], Path], wide: int, mode: int
) -> None:
    path = target()
    if mode == DIR_MODE:
        path.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
    path.chmod(wide)
    assert any(str(path) in f.message for f in _run(ready))
    # 不带 --fix 时只报告，不改权限
    assert path.stat().st_mode & 0o777 == wide
    _run(ready, fix=True)
    assert path.stat().st_mode & 0o777 == mode


def test_missing_source_key_used_by_default(ready: Path, roots: Roots) -> None:
    """oa/model-h 占 haiku 级别：它的来源缺 key 会拦下启动，记 fail。"""
    (roots.config / "keys" / "oa.key").unlink()
    findings = _of(_run(ready), "key 与登录")
    assert any(f.level == "fail" and "oa" in f.message for f in findings)
    assert any("claudex key set oa" in (f.fix or "") for f in findings)


def test_missing_source_key_of_member_only(ready: Path, roots: Roots) -> None:
    """来源只经 menu 用到、不占任何位置时缺 key 不拦启动，记 warn。"""
    text = ready.read_text(encoding="utf-8").replace(
        'haiku = "oa/model-h"', 'haiku = "sub/model-a"'
    )
    ready.write_text(text, encoding="utf-8")
    (roots.config / "keys" / "oa.key").unlink()
    findings = [f for f in _of(_run(ready), "key 与登录") if "oa" in f.message]
    assert findings
    assert {f.level for f in findings} == {"warn"}


def test_missing_subscription_credential(
    ready: Path, fake_gateway: FakeGateway
) -> None:
    fake_gateway.set_data({**_defs(), "credentials": []})
    findings = _of(_run(ready), "key 与登录")
    assert any(
        f.level == "warn" and "claudex login sub" in (f.fix or "") for f in findings
    )


def _with_credentials(fake_gateway: FakeGateway, *files: dict[str, object]) -> None:
    fake_gateway.set_data({**_defs(), "credentials": list(files)})


def _sub_findings(ready: Path) -> list[Finding]:
    return [
        f
        for f in _of(_run(ready), "key 与登录")
        if "来源 sub" in f.message or "sub 的凭据" in f.message
    ]


@pytest.mark.parametrize(
    "state",
    [
        {"disabled": True, "status": "disabled"},
        {"status": "disabled"},
        {"requires_sign_in": True, "unavailable": True, "status": "error"},
    ],
)
def test_credential_unusable_is_fail(
    ready: Path, fake_gateway: FakeGateway, state: dict[str, Any]
) -> None:
    """停用或需要重新登录：记问题，指向重新登录。"""
    _with_credentials(
        fake_gateway, credential("codex", "1", "u@example.invalid", **state)
    )
    findings = _sub_findings(ready)
    assert any(
        f.level == "fail" and "claudex login sub" in (f.fix or "") for f in findings
    )
    assert not any(f.level == "ok" for f in findings)


def test_profile_requires_usable_credential_for_the_target_model(
    ready: Path, fake_gateway: FakeGateway
) -> None:
    invalid = credential("codex", "1", "a@example.invalid", requires_sign_in=True)
    other = credential("codex", "2", "b@example.invalid")
    fake_gateway.set_data(
        {
            "definitions": {"codex": [definition("model-a"), definition("model-b")]},
            "credentials": [invalid, other],
            "registrations": {
                str(invalid["name"]): ["model-a"],
                str(other["name"]): ["model-b"],
            },
        }
    )
    findings = _run(ready)
    assert any(
        f.level == "fail" and "sub/model-a" in f.message and "凭据" in f.message
        for f in _of(findings, "profile")
    )
    assert any(
        f.level == "ok" and "来源 sub" in f.message for f in _of(findings, "key 与登录")
    )


def test_credential_cooling_is_warn(ready: Path, fake_gateway: FakeGateway) -> None:
    """冷却中只记提醒，不使诊断以失败结束。"""
    _with_credentials(
        fake_gateway,
        credential("codex", "1", "u@example.invalid", cooldowns=[cooldown()]),
    )
    findings = _sub_findings(ready)
    assert any(f.level == "warn" and "冷却" in f.message for f in findings)
    assert "fail" not in {f.level for f in findings}


def test_credential_quota_blocked_is_warn(
    ready: Path, fake_gateway: FakeGateway
) -> None:
    _with_credentials(
        fake_gateway, credential("codex", "1", "u@example.invalid", quota_blocked=True)
    )
    findings = _sub_findings(ready)
    assert any(f.level == "warn" and "冷却" in f.message for f in findings)
    assert "fail" not in {f.level for f in findings}


def test_credential_one_usable_is_enough(
    ready: Path, fake_gateway: FakeGateway
) -> None:
    """同一类有几份凭据：有一份可用就算来源可用，停用的那份记提醒。"""
    _with_credentials(
        fake_gateway,
        credential("codex", "1", "u@example.invalid", disabled=True, status="disabled"),
        credential("codex", "2", "v@example.invalid"),
    )
    findings = _sub_findings(ready)
    assert "fail" not in {f.level for f in findings}
    assert any(f.level == "ok" for f in findings)
    assert any(f.level == "warn" and "停用" in f.message for f in findings)


def test_credential_error_is_warn_not_usable(
    ready: Path, fake_gateway: FakeGateway
) -> None:
    """错误状态的凭据不算可用，提醒不复述外部提供的文本。"""
    _with_credentials(
        fake_gateway,
        credential(
            "codex",
            "synthetic-index",
            "u@example.invalid",
            status="error",
            unavailable=True,
            status_message="token expired",
        ),
    )
    findings = _sub_findings(ready)
    errored = [f for f in findings if "的凭据 1 处于错误状态" in f.message]
    assert [f.level for f in errored] == ["warn"]
    assert "token expired" not in errored[0].message
    assert "synthetic-index" not in _text(findings)
    # 这一份只记提醒；来源因此没有可用的凭据，由汇总的一行记问题
    fails = [f for f in findings if f.level == "fail"]
    assert [f.message.split("：")[0] for f in fails] == ["来源 sub 没有可用的凭据"]
    assert not any(f.level == "ok" for f in findings)


def test_credential_error_beside_usable_is_warn(
    ready: Path, fake_gateway: FakeGateway
) -> None:
    _with_credentials(
        fake_gateway,
        credential("codex", "1", "u@example.invalid", status="error"),
        credential("codex", "2", "v@example.invalid"),
    )
    findings = _sub_findings(ready)
    assert any(f.level == "warn" and "处于错误状态" in f.message for f in findings)
    assert any(f.level == "ok" for f in findings)
    assert "fail" not in {f.level for f in findings}


def test_credential_disabled_hides_status_message(
    ready: Path, fake_gateway: FakeGateway
) -> None:
    _with_credentials(
        fake_gateway,
        credential(
            "codex",
            "1",
            "u@example.invalid",
            disabled=True,
            status="disabled",
            status_message="disabled (invalid grant)",
        ),
    )
    findings = _sub_findings(ready)
    assert any(f.level == "fail" and "停用" in f.message for f in findings)
    assert "disabled (invalid grant)" not in _text(findings)


def test_credential_only_errors_used_is_fail(
    ready: Path, fake_gateway: FakeGateway
) -> None:
    """来源只有错误状态的凭据、被五个位置用到：来源没有可用的凭据，记问题。"""
    _with_credentials(
        fake_gateway,
        credential("codex", "1", "u@example.invalid", status="error"),
    )
    findings = _sub_findings(ready)
    assert any(
        f.level == "fail"
        and "没有可用的凭据" in f.message
        and "claudex login sub" in (f.fix or "")
        for f in findings
    )


def _add_unused_antigravity(ready: Path) -> None:
    ready.write_text(
        ready.read_text(encoding="utf-8") + '\n[sources.ag]\ntype = "antigravity"\n',
        encoding="utf-8",
    )


def test_credential_only_errors_unused_source_is_warn(
    ready: Path, fake_gateway: FakeGateway
) -> None:
    """没有被五个位置用到的订阅来源只有错误状态的凭据：汇总一行只记提醒。"""
    _add_unused_antigravity(ready)
    _with_credentials(
        fake_gateway,
        credential("codex", "1", "u@example.invalid"),
        credential("antigravity", "2", "v@example.invalid", status="error"),
    )
    findings = [f for f in _of(_run(ready), "key 与登录") if "来源 ag" in f.message]
    assert any("没有可用的凭据" in f.message for f in findings)
    assert {f.level for f in findings} == {"warn"}


def test_credential_sign_in_unused_source_is_fail(
    ready: Path, fake_gateway: FakeGateway
) -> None:
    """单份需要重新登录、来源没有别的可用凭据：记问题，不论来源是否被五个位置用到；
    这时不另出“没有可用的凭据”一行。"""
    _add_unused_antigravity(ready)
    _with_credentials(
        fake_gateway,
        credential("codex", "1", "u@example.invalid"),
        credential("antigravity", "2", "v@example.invalid", requires_sign_in=True),
    )
    findings = [f for f in _of(_run(ready), "key 与登录") if "来源 ag" in f.message]
    assert any(f.level == "fail" and "需要重新登录" in f.message for f in findings)
    assert not any("没有可用的凭据" in f.message for f in findings)


def test_credential_disabled_used_without_summary(
    ready: Path, fake_gateway: FakeGateway
) -> None:
    """被用到的来源全部停用：逐份记问题，不另出汇总一行。"""
    _with_credentials(
        fake_gateway,
        credential("codex", "1", "u@example.invalid", disabled=True, status="disabled"),
    )
    findings = _sub_findings(ready)
    assert any(f.level == "fail" and "已被网关停用" in f.message for f in findings)
    assert not any("没有可用的凭据" in f.message for f in findings)


def test_subscription_without_models_unused_is_warn(
    ready: Path, fake_gateway: FakeGateway
) -> None:
    """凭据可用而订阅来源在网关里没有模型、没有被五个位置用到：记提醒。"""
    _add_unused_antigravity(ready)
    _with_credentials(
        fake_gateway,
        credential("codex", "1", "u@example.invalid"),
        credential("antigravity", "2", "v@example.invalid"),
    )
    findings = [f for f in _of(_run(ready), "key 与登录") if "来源 ag" in f.message]
    assert any(
        f.level == "warn" and "没有属于这个来源的模型" in f.message for f in findings
    )
    assert "fail" not in {f.level for f in findings}


def test_credential_tos_appeal_link_never_printed(
    ready: Path,
    fake_gateway: FakeGateway,
    roots: Roots,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """上游以违反服务条款为由停用：写明原因与申诉入口在哪里，链接本身不出现。"""
    marker = "APPEAL-MARKER-7f3a"
    _with_credentials(
        fake_gateway,
        credential(
            "codex",
            "1",
            "u@example.invalid",
            disabled=True,
            status="disabled",
            status_message="tos_violation",
            tos_appeal_url=f"https://example.invalid/appeal?id={marker}",
        ),
    )
    findings = _sub_findings(ready)
    assert any(f.level == "fail" and "服务条款" in f.message for f in findings)
    assert marker not in _text(_run(ready))
    capsys.readouterr()
    cli.main(["doctor", "--json"])
    cli.main(["doctor"])
    captured = capsys.readouterr()
    assert marker not in captured.out + captured.err
    for root in (roots.state, roots.cache):
        for path in root.rglob("*"):
            if path.is_file() and path.name != DATA_NAME and path.name != LOG_NAME:
                assert marker.encode() not in path.read_bytes(), path


def test_subscription_without_models_is_fail(
    ready: Path, fake_gateway: FakeGateway
) -> None:
    """凭据可用而这个订阅来源在网关的清单里没有模型：被五个位置用到记问题。"""
    fake_gateway.set_data({**_defs(), "hidden": ["model-a"]})
    findings = _sub_findings(ready)
    assert any(
        f.level == "fail" and "没有属于这个来源的模型" in f.message for f in findings
    )


def test_stray_key_file_reported_not_removed(ready: Path, roots: Roots) -> None:
    """配置目录里没有对应通用来源的 key 文件：报出，带 --fix 也不删。"""
    for name in ("gone", "sub"):
        stray = roots.config / "keys" / f"{name}.key"
        stray.write_text(f"fake-key-{name}-placeholder\n", encoding="utf-8")
        stray.chmod(0o600)
    findings = _of(_run(ready, fix=True), "key 与登录")
    for name in ("gone", "sub"):
        assert any(
            f.level == "warn" and f"{name}.key" in f.message and "没有对应" in f.message
            for f in findings
        ), name
        assert (roots.config / "keys" / f"{name}.key").exists()
    assert "fake-key-gone-placeholder" not in _text(findings)


def test_unowned_credentials_reported(ready: Path, fake_gateway: FakeGateway) -> None:
    """网关里有配置里没有对应类型订阅来源的凭据：按类型报出，不写账户，不删除。"""
    account = "someone-placeholder@example.invalid"
    fake_gateway.set_data(
        {
            **_defs(),
            "credentials": [
                credential("codex", "1", "user@example.invalid"),
                credential("antigravity", "2", account),
                credential("antigravity", "3", account),
            ],
        }
    )
    findings = _of(_run(ready, fix=True), "key 与登录")
    unowned = [f for f in findings if "antigravity" in f.message]
    assert [f.level for f in unowned] == ["warn"]
    assert "2" in unowned[0].message
    assert not any("codex" in f.message and "没有对应" in f.message for f in findings)
    assert account not in _text(findings)


def test_unowned_credentials_compare_subscription_types_only(
    ready: Path, fake_gateway: FakeGateway
) -> None:
    """凭据的类型与某个通用来源的类型同名也不算有主：只比对订阅来源的类型。"""
    fake_gateway.set_data(
        {
            **_defs(),
            "credentials": [
                credential("codex", "1", "user@example.invalid"),
                credential("openai", "2", "other@example.invalid"),
            ],
        }
    )
    findings = _of(_run(ready), "key 与登录")
    assert any(f.level == "warn" and "openai 类的凭据" in f.message for f in findings)


def test_unowned_credentials_not_checked_without_gateway(ready: Path) -> None:
    process.stop(load_config(ready))
    findings = _of(_run(ready), "key 与登录")
    assert any(
        f.level == "info" and "无主的凭据" in f.message and "未核对" in f.message
        for f in findings
    )


def test_keys_not_in_output(ready: Path, roots: Roots) -> None:
    text = _text(_run(ready))
    for name in ("client.key", "management.key"):
        assert (roots.config / name).read_text(encoding="utf-8").strip() not in text
    assert "fake-oa-key" not in text


# --------------------------------------------------------------------------
# 网关


def test_gateway_binary_missing(ready: Path) -> None:
    paths.gateway_link().unlink()
    findings = _of(_run(ready), "网关")
    assert any(
        f.level == "fail" and "gateway install" in (f.fix or "") for f in findings
    )


def test_installed_v8_not_restarted_points_to_restart(
    ready: Path, roots: Roots
) -> None:
    # 运行着旧的非 v8 网关、已经装好 v8：要的是 restart，不是再 install
    install_version(roots.gateway_versions, paths.gateway_link(), "8.1.0-test")
    findings = _of(_run(ready), "网关")
    assert not any("claudex gateway install" in (f.fix or "") for f in findings)
    assert any(
        f.level == "warn" and "claudex gateway restart" in (f.fix or "")
        for f in findings
    )


def test_gateway_without_record_found_is_warn(ready: Path, roots: Roots) -> None:
    """网关健康而没有进程记录，按身份找得到它：记提醒，指向 restart。"""
    cfg = load_config(ready)
    process.stop(cfg)
    point_link(paths.gateway_link(), copied_version(roots.gateway_versions, "8.1.1-c"))
    process.ensure_running(cfg, lineup.static_metadata(cfg))
    paths.gateway_pid_file().unlink()
    findings = _of(_run(ready), "网关")
    assert any(
        f.level == "warn"
        and "没有进程记录" in f.message
        and "claudex gateway restart" in (f.fix or "")
        for f in findings
    )
    assert "fail" not in {f.level for f in findings}


def test_gateway_without_record_foreign_is_fail(ready: Path) -> None:
    """网关健康而找不到身份相符的进程：记问题，端口上的网关不是 claudex 启动的。"""
    paths.gateway_pid_file().unlink()
    findings = _of(_run(ready), "网关")
    port = load_config(ready).port
    assert any(
        f.level == "fail" and f"端口 {port} 上的网关不是 claudex 启动的" in f.message
        for f in findings
    )


def test_gateway_not_running_is_info(ready: Path) -> None:
    process.stop(load_config(ready))
    findings = _run(ready)
    for section in ("网关", "模型", "profile"):
        assert "fail" not in _levels(findings, section), section
    assert "info" in _levels(findings, "网关")


def test_fix_rechecks_process_record_after_query(
    ready: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """诊断观察到无进程的旧快照后，启动方已经写好有效的记录。"""
    current = load_config(ready)
    process.ensure_running(current, {})
    record = paths.gateway_pid_file()
    original = record.read_bytes()
    stale = process.Status(False, None, current.port, None, None, None, False)
    monkeypatch.setattr(process, "query_status", lambda _config: (stale, None))
    findings = _run(ready, fix=True)
    assert record.exists()
    assert record.read_bytes() == original
    assert "已删除残留" not in _text(findings)


def test_stale_process_record_removed(ready: Path) -> None:
    process.stop(load_config(ready))
    paths.gateway_pid_file().write_text(json.dumps({"pid": 1, "port": 1}), "utf-8")
    assert "warn" in _levels(_run(ready), "网关")
    _run(ready, fix=True)
    assert not paths.gateway_pid_file().exists()


def test_gateway_config_out_of_date(ready: Path, roots: Roots) -> None:
    (roots.config / "gateway.extra.yaml").write_text("debug: true\n", "utf-8")
    findings = _of(_run(ready), "网关")
    assert any(f.level == "warn" and "生成的配置" in f.message for f in findings)
    _run(ready, fix=True)
    assert "debug: true" in paths.gateway_config_file().read_text(encoding="utf-8")
    findings = _of(_run(ready), "网关")
    assert not any("生成的配置" in f.message and f.level == "warn" for f in findings)


# --------------------------------------------------------------------------
# 模型与 profile


def test_without_fix_writes_no_cache(ready: Path) -> None:
    # 不带 --fix 时不写缓存（模型定义照常向网关查询）；带 --fix 时写
    findings = _run(ready)
    assert [f for f in findings if f.level == "fail"] == []
    assert not paths.definitions_cache_file().exists()
    _run(ready, fix=True)
    assert paths.definitions_cache_file().exists()


def test_models_section(ready: Path) -> None:
    text = ready.read_text(encoding="utf-8")
    ready.write_text(
        text + '\n[models."sub/model-zz"]\ncontext = 1000000\n', encoding="utf-8"
    )
    findings = _of(_run(ready), "模型")
    joined = _text(findings)
    assert any(f.level == "warn" and "sub/model-zz" in f.message for f in findings)
    # 数据来源一行按来源类型写；openai 类来源没有外部数据，不写这一行
    assert "来源 sub 的模型定义取自网关" in joined
    assert "来源 oa" not in joined


def _with_unusable(ready: Path) -> None:
    """haiku 用的 oa/model-h 写小的 context；oa/model-m 只经 menu 用到；extra/model-u
    没有被任何 profile 用到。后两个都没有写 context。"""
    text = ready.read_text(encoding="utf-8")
    text = text.replace("context = 1000000", "context = 200000")
    text = text.replace('models = ["model-h"]', 'models = ["model-h", "model-m"]')
    text = text.replace('menu = ["sub", "oa"]', 'menu = ["sub", "oa", "oa/model-m"]')
    text += (
        '\n[sources.extra]\ntype = "anthropic"\n'
        'base_url = "https://example.invalid/anthropic"\nmodels = ["model-u"]\n'
    )
    ready.write_text(text, encoding="utf-8")


def test_models_unusable_levels(ready: Path) -> None:
    """不可用的模型各报一行：被五个位置用到记问题，只在 menu 里或者没被用到记提醒。"""
    _with_unusable(ready)
    findings = _of(_run(ready), "模型")
    by_ref = {
        ref: [f for f in findings if ref in f.message and "不可用" in f.message]
        for ref in ("oa/model-h", "oa/model-m", "extra/model-u")
    }
    (used,) = by_ref["oa/model-h"]
    assert used.level == "fail"
    assert "200000" in used.message
    assert "context" in (used.fix or "")
    assert [f.level for f in by_ref["oa/model-m"]] == ["warn"]
    assert [f.level for f in by_ref["extra/model-u"]] == ["warn"]
    joined = _text(findings)
    # [models] 里的条目指向不可用的模型：不报“不在清单里”，不建议删去这一节
    assert "不在清单里" not in joined
    assert "删除这一节" not in joined
    assert "上下文长度" not in joined


def test_openrouter_without_catalog_cache_is_info(ready: Path) -> None:
    """没有 OpenRouter 目录的缓存：这一次的数据源缺席，不记问题，不建议写 context。"""
    text = ready.read_text(encoding="utf-8")
    text = text.replace('haiku = "oa/model-h"', 'haiku = "or/vendor/model-c"')
    text += '\n[sources.or]\ntype = "openrouter"\nmodels = ["vendor/model-c"]\n'
    ready.write_text(text, encoding="utf-8")
    assert not paths.openrouter_cache_file().exists()
    findings = _run(ready)
    about = [
        f
        for f in [*_of(findings, "模型"), *_of(findings, "profile")]
        if "or/vendor/model-c" in f.message
    ]
    assert about
    assert {f.level for f in about} <= {"info", "ok"}
    assert any("未取得数据，未核对输入上限" in f.message for f in about)
    assert not any("context" in (f.fix or "") for f in about)


def test_listed_subscription_model_without_cache_is_info(
    ready: Path, fake_gateway: FakeGateway
) -> None:
    """网关没有运行、订阅来源列明而不在定义缓存里的模型：记说明，不记问题。"""
    del fake_gateway
    text = ready.read_text(encoding="utf-8")
    text = text.replace(
        '[sources.sub]\ntype = "codex"\n',
        '[sources.sub]\ntype = "codex"\nmodels = ["model-a", "model-q"]\n',
    )
    text = text.replace('opus = "sub/model-a"', 'opus = "sub/model-q"')
    ready.write_text(text, encoding="utf-8")
    process.stop(load_config(ready))
    findings = _run(ready)
    about = [
        f
        for f in [*_of(findings, "模型"), *_of(findings, "profile")]
        if "sub/model-q" in f.message
    ]
    assert about
    assert {f.level for f in about} == {"info"}
    assert any("未取得数据，未核对输入上限" in f.message for f in about)


def test_listed_subscription_model_missing_from_cache_is_info(ready: Path) -> None:
    """网关没有运行、定义缓存存在而其中没有这个 id：记说明。"""
    _run(ready, fix=True)  # 原 profile 齐全时写出定义缓存，其中只有 model-a。
    text = ready.read_text(encoding="utf-8")
    text = text.replace(
        '[sources.sub]\ntype = "codex"\n',
        '[sources.sub]\ntype = "codex"\nmodels = ["model-a", "model-q"]\n',
    )
    text = text.replace('opus = "sub/model-a"', 'opus = "sub/model-q"')
    ready.write_text(text, encoding="utf-8")
    assert paths.definitions_cache_file().exists()
    process.stop(load_config(ready))
    findings = _run(ready)
    about = [
        f
        for f in [*_of(findings, "模型"), *_of(findings, "profile")]
        if "sub/model-q" in f.message
    ]
    assert about
    assert {f.level for f in about} == {"info"}
    assert any("未取得数据，未核对输入上限" in f.message for f in about)


def test_profile_section_unusable(ready: Path) -> None:
    _with_unusable(ready)
    findings = _of(_run(ready), "profile")
    assert any(
        f.level == "fail"
        and "haiku" in f.message
        and "oa/model-h" in f.message
        and "不可用" in f.message
        for f in findings
    )
    assert any(
        f.level == "warn"
        and "menu" in f.message
        and "oa/model-m" in f.message
        and "不可用" in f.message
        for f in findings
    )
    assert "不在清单里" not in _text(findings)


def test_models_behaves_as_reminder(ready: Path) -> None:
    text = ready.read_text(encoding="utf-8").replace(
        "context = 1000000", 'context = 1000000\nbehaves_as = "claude-model-alpha"'
    )
    ready.write_text(text, encoding="utf-8")
    findings = _of(_run(ready), "模型")
    assert any(
        f.level == "warn" and "oa/model-h" in f.message and "behaves_as" in f.message
        for f in findings
    )


def test_models_unverified_efforts_point_to_probe(
    ready: Path, fake_gateway: FakeGateway
) -> None:
    fake_gateway.set_data(
        {**_defs(), "definitions": {"codex": [definition("model-a", thinking=None)]}}
    )
    findings = _of(_run(ready, fix=True), "模型")
    assert any("claudex probe sub/model-a" in (f.fix or "") for f in findings)


def test_profile_section(ready: Path) -> None:
    findings = _of(_run(ready), "profile")
    assert "fail" not in {f.level for f in findings}
    assert any("主模型" in f.message for f in findings)
    assert "档" not in _text(findings)
    ready.write_text(
        ready.read_text(encoding="utf-8").replace(
            'opus = "sub/model-a"', 'opus = "sub/model-aa"'
        ),
        encoding="utf-8",
    )
    findings = _of(_run(ready), "profile")
    assert any(
        f.level == "fail" and "opus" in f.message and "sub/model-aa" in f.message
        for f in findings
    )


def test_profile_section_menu_and_remembered(ready: Path) -> None:
    """menu 逐项列出，不在清单的模型引用报出；记住的主模型列出。"""
    text = ready.read_text(encoding="utf-8").replace(
        'menu = ["sub", "oa"]', 'menu = ["sub", "oa", "sub/model-zz"]'
    )
    ready.write_text(text, encoding="utf-8")
    profiles.remember("main", "oa/model-h", "sub/model-a")
    findings = _of(_run(ready), "profile")
    assert any(
        f.level == "warn" and "menu" in f.message and "sub/model-zz" in f.message
        for f in findings
    )
    assert any("menu：sub、oa、sub/model-zz" in f.message for f in findings)
    assert any(
        f.level == "info" and "记住的主模型" in f.message and "oa/model-h" in f.message
        for f in findings
    )
    # 记录里的 main 与配置不同：删去发生在下一次以这个 profile、不带两个选项启动时
    profiles.remember("main", "oa/model-h", "sub/model-old")
    stale = [f for f in _of(_run(ready), "profile") if "记住的主模型" in f.message]
    assert any(
        "下次以这个 profile 启动且不带 --model 与 --all 时将删除" in f.message
        for f in stale
    )


def test_profile_section_orphan_records(ready: Path) -> None:
    profiles.remember("gone", "sub/model-a", "sub/model-a")
    findings = _of(_run(ready, fix=True), "profile")
    assert any(
        f.level == "warn"
        and "gone" in f.message
        and "claudex profile reset gone" in (f.fix or "")
        for f in findings
    )
    assert "gone" in profiles.read()


def test_orphan_with_all_option_name_has_single_reset_hint(ready: Path) -> None:
    profiles.remember("--all", "sub/model-a", "sub/model-a")
    findings = _of(_run(ready), "profile")
    assert any(f.fix == "运行 claudex profile reset -- --all" for f in findings)


def test_profile_section_other_profiles(ready: Path) -> None:
    """不是默认的 profile 同样逐个核对：主模型或级别不在清单里记 fail。"""
    text = ready.read_text(encoding="utf-8")
    text = (
        'default_profile = "main"\n'
        + text
        + (
            '[profiles.thin]\nmain = "sub/model-yy"\nfable = "sub/model-a"\n'
            'opus = "sub/model-a"\nsonnet = "sub/model-a"\nhaiku = "oa/model-h"\n'
            '[profiles.gone]\nmain = "sub/model-a"\nfable = "sub/model-a"\n'
            'opus = "sub/model-zz"\nsonnet = "sub/model-a"\nhaiku = "oa/model-h"\n'
        )
    )
    ready.write_text(text, encoding="utf-8")
    findings = _of(_run(ready), "profile")
    fails = [f for f in findings if f.level == "fail"]
    assert any(
        "thin" in f.message and "主模型" in f.message and "sub/model-yy" in f.message
        for f in fails
    )
    assert any(
        "gone" in f.message
        and "opus" in f.message
        and "sub/model-zz" in f.message
        and "不在清单里" in f.message
        for f in fails
    )
    assert not any(f.message.startswith("profile main") for f in fails)


# --------------------------------------------------------------------------
# Claude Code


def test_claude_missing(
    ready: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("CLAUDEX_CLAUDE_BIN")
    empty = tmp_path / "empty-path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    assert "fail" in _levels(_run(ready), "Claude Code")


def test_claude_configured_path_not_executable(
    ready: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    not_executable = tmp_path / "not-executable"
    not_executable.touch()
    monkeypatch.setenv("CLAUDEX_CLAUDE_BIN", str(not_executable))
    findings = _of(_run(ready), "Claude Code")
    assert any(f.level == "fail" and str(not_executable) in f.message for f in findings)


def test_claude_version_query_failure_is_reported_separately(
    ready: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = tmp_path / "client-without-version"
    client.write_text("#!/bin/sh\nexit 7\n", encoding="utf-8")
    client.chmod(0o700)
    monkeypatch.setenv("CLAUDEX_CLAUDE_BIN", str(client))
    findings = _of(_run(ready), "Claude Code")
    assert any(f.level == "warn" and "版本" in f.message for f in findings)
    assert all(f.level != "fail" for f in findings)


def test_renderer_not_runnable(ready: Path) -> None:
    ready.write_text(
        ready.read_text(encoding="utf-8")
        + '\n[statusline]\nrenderer = "no-such-renderer-command --x"\n',
        encoding="utf-8",
    )
    findings = _of(_run(ready), "Claude Code")
    assert any(f.level == "warn" and "渲染器" in f.message for f in findings)


def test_renderer_runnable(ready: Path) -> None:
    ready.write_text(
        ready.read_text(encoding="utf-8") + '\n[statusline]\nrenderer = "true"\n',
        encoding="utf-8",
    )
    findings = _of(_run(ready), "Claude Code")
    assert not any(f.level == "warn" for f in findings)


# --------------------------------------------------------------------------
# 视图


def test_broken_link_repaired(ready: Path) -> None:
    link = view.view_dir() / "CLAUDE.md"
    link.unlink()
    findings = _of(_run(ready), "视图")
    assert any(f.level == "warn" and "CLAUDE.md" in f.message for f in findings)
    _run(ready, fix=True)
    assert link.is_symlink()


def test_fix_distinguishes_pending_merges_and_failed_links(
    ready: Path, main_claude: MainClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = view.view_dir()
    pending = directory / "new-item"
    pending.write_bytes(b"keep")
    broken = directory / "CLAUDE.md"
    broken.unlink()
    symlink = Path.symlink_to

    def fail_one(
        path: Path, target: str | Path, target_is_directory: bool = False
    ) -> None:
        if path == broken:
            raise PermissionError
        symlink(path, target, target_is_directory)

    monkeypatch.setattr(Path, "symlink_to", fail_one)
    items = _of(_run(ready, fix=True), "视图")
    assert not any(f.level == "ok" and "已重建" in f.message for f in items)
    assert any(f.level == "info" and pending.name in f.message for f in items)
    assert any(f.level == "fail" and broken.name in f.message for f in items)
    assert pending.read_bytes() == b"keep"
    assert not (main_claude.dir / pending.name).exists()
    assert not broken.is_symlink()


def test_stranded_entry_reported_with_handling(
    ready: Path, main_claude: MainClaude
) -> None:
    target = view.view_dir() / "CLAUDE.md"
    target.unlink()
    target.write_text("view copy\n", encoding="utf-8")
    findings = _of(_run(ready), "视图")
    stranded = [f for f in findings if "CLAUDE.md" in f.message]
    assert stranded
    assert stranded[0].level == "warn"
    assert "已有同名的文件" in stranded[0].message
    assert str(target) in (stranded[0].fix or "")
    before = main_claude.snapshot()
    _run(ready, fix=True)
    assert target.read_text(encoding="utf-8") == "view copy\n"
    assert main_claude.snapshot() == before


def test_stranded_directory_mentions_partial_merge(
    ready: Path, main_claude: MainClaude
) -> None:
    # 目录的并入途中出错时，已搬入的部分留在主配置里；说明里要写到这一点
    target = view.view_dir() / "rules"
    target.unlink()
    target.mkdir()
    (target / "sample.md").write_text("view copy\n", encoding="utf-8")
    findings = _of(_run(ready), "视图")
    (stranded,) = [f for f in findings if f.message.startswith("rules ")]
    assert "其中一部分可能已经并入" in stranded.message
    del main_claude


def test_settings_changes_listed_without_values(
    ready: Path, main_claude: MainClaude
) -> None:
    settings = view.view_dir() / "settings.json"
    doc = json.loads(settings.read_text(encoding="utf-8"))
    doc["theme"] = PLACEHOLDER
    settings.write_text(json.dumps(doc), encoding="utf-8")
    findings = _of(_run(ready), "视图")
    text = _text(findings)
    # 改动的种类写在消息里，以中文写出
    assert any(
        f.level == "info" and f.message.endswith("theme（新增）") for f in findings
    )
    assert PLACEHOLDER not in text
    assert str(settings) in text
    before = settings.read_bytes()
    main_before = main_claude.snapshot()
    _run(ready, fix=True)
    assert settings.read_bytes() == before
    assert main_claude.snapshot() == main_before


def _restore(main_claude: MainClaude, document: dict[str, object]) -> bytes:
    path = main_claude.dir / "settings.json"
    original = path.read_bytes()
    path.write_text(json.dumps(document), encoding="utf-8")
    return original


def test_main_settings_model_of_unusable_model(
    ready: Path, main_claude: MainClaude
) -> None:
    """用户设置的 model 是一个不可用模型的网关 id：这一行照样报出。"""
    ready.write_text(
        ready.read_text(encoding="utf-8").replace("context = 1000000", ""),
        encoding="utf-8",
    )
    path = main_claude.dir / "settings.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["model"] = "oa/model-h"
    original = _restore(main_claude, doc)
    try:
        findings = _run(ready)
    finally:
        path.write_bytes(original)
    assert any(
        "oa/model-h" in f.message and "不可用" in f.message
        for f in _of(findings, "模型")
    )
    assert any(
        f.level == "warn" and "用户设置里的 model 是网关的模型 id" in f.message
        for f in _of(findings, "视图")
    )


def test_main_settings_model_and_project_keys(
    ready: Path, main_claude: MainClaude
) -> None:
    path = main_claude.dir / "settings.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["model"] = "oa/model-h"
    doc["availableModels"] = [PLACEHOLDER]
    doc["env"] = {"ANTHROPIC_BASE_URL": PLACEHOLDER}
    original = _restore(main_claude, doc)
    try:
        findings = _of(_run(ready), "视图")
    finally:
        path.write_bytes(original)
    text = _text(findings)
    # 落在这条提醒固定的消息上；输出里的路径含用例名，检索单词 model 总会命中
    assert any(
        f.level == "warn" and "用户设置里的 model 是网关的模型 id" in f.message
        for f in findings
    )
    assert "availableModels" in text
    assert "env.ANTHROPIC_BASE_URL" in text
    assert PLACEHOLDER not in text
    assert "oa/model-h" not in text


@pytest.mark.parametrize(
    "old_name", [".last-update-result.json", "mcp-needs-auth-cache.json"]
)
def test_special_view_files_are_reported_without_fixing_or_merging(
    ready: Path,
    main_claude: MainClaude,
    old_name: str,
    tmp_path: Path,
) -> None:
    directory = view.view_dir()
    old_target = main_claude.dir / old_name
    old_target.write_text("synthetic-old-shared-state", encoding="utf-8")
    old_link = directory / old_name
    old_link.symlink_to(old_target)
    foreign_name = (
        {".last-update-result.json", "mcp-needs-auth-cache.json"} - {old_name}
    ).pop()
    foreign_target = tmp_path / "foreign-placeholder"
    foreign_target.touch()
    foreign_link = directory / foreign_name
    foreign_link.symlink_to(foreign_target)
    login = directory / ".credentials.json"
    login.unlink()
    login.write_text("synthetic-independent-login", encoding="utf-8")
    login_mode = login.stat().st_mode
    ordinary = directory / "CLAUDE.md"
    ordinary.unlink()
    snapshot = main_claude.snapshot()
    for fix in (False, True):
        text = _text(_of(_run(ready, fix=fix), "视图"))
        assert "独立登录凭据" in text
        assert str(login) in text
        assert "仍与主配置共享" in text
        assert "下次正常启动" in text
        assert foreign_name in text
        assert "指向其他位置" in text
        assert "未能并入" not in text
        assert old_link.is_symlink()
        assert foreign_link.is_symlink()
        assert not login.is_symlink()
        assert login.stat().st_mode == login_mode
        assert login.read_bytes() == b"synthetic-independent-login"
    assert ordinary.is_symlink()
    for _ in range(2):
        view.sync()
        assert not old_link.exists()
        assert not old_link.is_symlink()
        assert foreign_link.readlink() == foreign_target
        assert not login.is_symlink()
    assert foreign_target.exists()
    assert main_claude.snapshot() == snapshot


def test_other_view_dirs_listed(ready: Path) -> None:
    other = paths.views_root() / "0000000000000000"
    other.mkdir()
    findings = _of(_run(ready), "视图")
    assert any(f.level == "info" and other.name in f.message for f in findings)
    assert other.exists()


def test_view_section_reports_unreadable_main_settings(
    ready: Path, main_claude: MainClaude
) -> None:
    # 使用者的配置问题在这一节里接住，给出它自带的办法，不当作程序出错
    path = main_claude.dir / "settings.json"
    original = path.read_bytes()
    path.write_text("{not json\n", encoding="utf-8")
    try:
        everything = _run(ready)
    finally:
        path.write_bytes(original)
    for section in ("视图", "Claude Code"):
        failed = [f for f in _of(everything, section) if f.level == "fail"]
        assert failed, section
        assert all("这一节出错" not in f.message for f in failed), section
        assert all("报告给维护者" not in (f.fix or "") for f in failed), section
        assert any(str(path) in f.message for f in failed), section


def test_section_error_does_not_stop_others(
    ready: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken() -> object:
        raise RuntimeError("injected")

    monkeypatch.setattr(view, "inspect", broken)
    findings = _run(ready)
    assert {f.section for f in findings} == SECTIONS
    assert any(
        f.level == "fail" and "RuntimeError" in f.message for f in _of(findings, "视图")
    )
    assert "injected" not in _text(findings)


def test_fix_leaves_main_config_untouched(ready: Path, main_claude: MainClaude) -> None:
    (view.view_dir() / "rules").unlink()
    before = main_claude.snapshot()
    _run(ready, fix=True)
    assert main_claude.snapshot() == before


# --------------------------------------------------------------------------
# 命令行


def test_cli_doctor_exit_codes(ready: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "[OK]" in out
    paths.gateway_link().unlink()
    assert cli.main(["doctor"]) == 1
    assert "[X]" in capsys.readouterr().out


def test_cli_doctor_json(ready: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["doctor", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert {"section", "level", "message", "fix"} <= set(payload[0])


def test_doctor_without_config(roots: Roots) -> None:
    findings = doctor.run(roots.config / "claudex.toml", fix=False)
    assert "fail" in _levels(findings, "配置")
    assert {f.section for f in findings} == SECTIONS
    assert not roots.config.exists()
