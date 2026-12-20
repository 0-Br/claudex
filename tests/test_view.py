"""`claudex.view`：使用者 Claude 配置的定位与视图目录的同步（设计 §12）。

主配置目录一律是 `conftest` 在临时 HOME 下伪造的那一份；每个用例结束时断言伪造的
主设置文件没有变化。
"""

import errno
import fcntl
import json
import os
import stat
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from claudex import paths, view
from claudex.output import LaunchError
from claudex.view import Change
from conftest import MainClaude, Roots

type Doc = dict[str, object]


@pytest.fixture(autouse=True)
def main_settings_unchanged(main_claude: MainClaude) -> Iterator[None]:
    """每个用例之后伪造的主设置没有变化。

    用例自己扮演使用者改写主设置时，经 `_edit_main` 更新比对的内容。
    """
    path = main_claude.dir / "settings.json"
    before = path.read_bytes()
    state = {"expected": before}
    _EXPECTED.append(state)
    yield
    _EXPECTED.pop()
    assert path.read_bytes() == state["expected"]


_EXPECTED: list[dict[str, bytes]] = []


def _edit_main(main_claude: MainClaude, document: Doc) -> None:
    """用例里扮演使用者改写主设置，并更新收尾时比对的内容。"""
    path = main_claude.dir / "settings.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    _EXPECTED[-1]["expected"] = path.read_bytes()


def _main_doc(main_claude: MainClaude) -> Doc:
    return json.loads((main_claude.dir / "settings.json").read_text(encoding="utf-8"))


def _view_doc() -> Doc:
    return json.loads((view.view_dir() / "settings.json").read_text(encoding="utf-8"))


def _write_view_settings(document: Doc) -> None:
    (view.view_dir() / "settings.json").write_text(json.dumps(document), "utf-8")


# --------------------------------------------------------------------------
# 位置


def test_locations_are_temporary(main_claude: MainClaude, tmp_path: Path) -> None:
    assert view.main_claude_dir().resolve() == main_claude.dir.resolve()
    assert view.main_claude_json().resolve() == main_claude.json.resolve()
    for path in (view.main_claude_dir(), view.main_claude_json(), view.view_dir()):
        assert path.resolve().is_relative_to(tmp_path.resolve())
    assert view.view_dir().parent == paths.views_root()


def test_main_dir_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, roots: Roots
) -> None:
    assert view.main_claude_dir() == roots.home / ".claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    assert view.main_claude_dir() == tmp_path / "cfg"
    monkeypatch.setenv("CLAUDEX_MAIN_CLAUDE_DIR", str(tmp_path / "main"))
    assert view.main_claude_dir() == tmp_path / "main"


def test_main_json_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, roots: Roots
) -> None:
    assert view.main_claude_json() == roots.home / ".claude.json"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    assert view.main_claude_json() == tmp_path / "cfg" / ".claude.json"
    monkeypatch.setenv("CLAUDEX_MAIN_CLAUDE_JSON", str(tmp_path / "x.json"))
    assert view.main_claude_json() == tmp_path / "x.json"


def test_view_dir_name_is_digest() -> None:
    name = view.view_dir().name
    assert len(name) == 16
    int(name, 16)


def test_nested_session_keeps_pointing_to_main(
    main_claude: MainClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    view.sync()
    original = view.view_dir()
    # 上一层会话写下的环境：CLAUDE_CONFIG_DIR 指向视图目录，另有两个 CLAUDEX_MAIN_* 变量
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(original))
    monkeypatch.setenv("CLAUDEX_MAIN_CLAUDE_DIR", str(main_claude.dir))
    monkeypatch.setenv("CLAUDEX_MAIN_CLAUDE_JSON", str(main_claude.json))
    view.sync()
    assert view.view_dir() == original
    assert (
        original / "CLAUDE.md"
    ).readlink() == main_claude.dir.resolve() / "CLAUDE.md"
    assert (original / ".claude.json").readlink() == main_claude.json.resolve()


def test_two_main_configs_two_views(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, main_claude: MainClaude
) -> None:
    view.sync()
    first = view.view_dir()
    other = tmp_path / "other-claude"
    other.mkdir()
    (other / "CLAUDE.md").write_text("other\n", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(other))
    view.sync()
    second = view.view_dir()
    assert first != second
    assert (second / "CLAUDE.md").readlink() == other.resolve() / "CLAUDE.md"
    assert (first / "CLAUDE.md").readlink() == main_claude.dir.resolve() / "CLAUDE.md"
    assert not (second / "rules").exists()


def test_same_main_via_link_same_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, main_claude: MainClaude
) -> None:
    first = view.view_dir()
    alias = tmp_path / "alias-claude"
    alias.symlink_to(main_claude.dir)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(alias))
    monkeypatch.setenv("CLAUDEX_MAIN_CLAUDE_JSON", str(main_claude.json))
    assert view.view_dir() == first


@pytest.mark.parametrize("where", ["root", "inside"])
def test_main_dir_overlapping_views_root(
    monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    root = paths.ensure_private_dir(paths.views_root())
    target = root if where == "root" else root / "inner"
    target.mkdir(exist_ok=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(target))
    with pytest.raises(LaunchError):
        view.sync()


def test_views_root_inside_main_dir(
    monkeypatch: pytest.MonkeyPatch, main_claude: MainClaude
) -> None:
    monkeypatch.setenv("CLAUDEX_STATE_DIR", str(main_claude.dir / "state"))
    with pytest.raises(LaunchError):
        view.sync()
    assert not (main_claude.dir / "state").exists()


def test_main_dir_missing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    missing = tmp_path / "no-claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(missing))
    with pytest.raises(LaunchError) as caught:
        view.sync()
    assert str(missing) in caught.value.message
    assert not missing.exists()


def test_lock_timeout() -> None:
    root = paths.ensure_private_dir(paths.views_root())
    lock = root / f"{view.view_dir().name}.lock"
    with lock.open("w") as holder:
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
        with pytest.raises(LaunchError):
            view.sync(lock_timeout=0.1)


# --------------------------------------------------------------------------
# 链接


def test_links_for_main_entries(main_claude: MainClaude) -> None:
    report = view.sync()
    target = view.view_dir()
    main = main_claude.dir.resolve()
    for name in ("CLAUDE.md", "rules", "skills", "projects", ".credentials.json"):
        assert (target / name).is_symlink(), name
        assert (target / name).readlink() == main / name
        assert name in report.linked
    settings = target / "settings.json"
    assert settings.is_file()
    assert not settings.is_symlink()
    assert stat.S_IMODE(target.stat().st_mode) == 0o700


@pytest.mark.parametrize("main_has_login", [True, False])
def test_independent_login_file_stays_in_view(
    main_claude: MainClaude,
    main_has_login: bool,
) -> None:
    view.sync()
    name = ".credentials.json"
    path = view.view_dir() / name
    path.unlink()
    path.write_text("synthetic-invalid-login", encoding="utf-8")
    if not main_has_login:
        (main_claude.dir / name).unlink()
    original = main_claude.snapshot()
    for _ in range(2):
        report = view.sync()
        assert name not in report.merged
        assert all(item.name != name for item in report.stranded)
        assert not path.is_symlink()
        assert path.is_file()
        assert path.read_bytes() == b"synthetic-invalid-login"
    assert main_claude.snapshot() == original


@pytest.mark.parametrize(
    "name", [".last-update-result.json", "mcp-needs-auth-cache.json"]
)
def test_runtime_file_is_never_shared_or_moved(
    main_claude: MainClaude, name: str
) -> None:
    main = main_claude.dir / name
    main.write_text("synthetic-main-runtime", encoding="utf-8")
    path = view.view_dir() / name
    view.sync()
    assert not path.exists()
    path.write_text("synthetic-view-runtime", encoding="utf-8")
    snapshot = main_claude.snapshot()
    for _ in range(2):
        report = view.sync()
        assert name not in report.merged
        assert all(item.name != name for item in report.stranded)
        assert not path.is_symlink()
        assert path.is_file()
        assert path.read_bytes() == b"synthetic-view-runtime"
    assert main_claude.snapshot() == snapshot


def test_claude_json_link(main_claude: MainClaude) -> None:
    view.sync()
    link = view.view_dir() / ".claude.json"
    assert link.readlink() == main_claude.json.resolve()


def test_wrong_link_corrected_and_stale_removed(main_claude: MainClaude) -> None:
    view.sync()
    target = view.view_dir()
    (target / "CLAUDE.md").unlink()
    (target / "CLAUDE.md").symlink_to(main_claude.dir / "rules")
    (target / "ghost").symlink_to(main_claude.dir / "ghost")
    report = view.sync()
    assert (target / "CLAUDE.md").readlink() == main_claude.dir.resolve() / "CLAUDE.md"
    assert "CLAUDE.md" in report.linked
    assert not (target / "ghost").is_symlink()
    assert report.removed == ("ghost",)


def test_link_removed_when_main_entry_gone(main_claude: MainClaude) -> None:
    view.sync()
    (main_claude.dir / "CLAUDE.md").unlink()
    report = view.sync()
    assert not (view.view_dir() / "CLAUDE.md").is_symlink()
    assert "CLAUDE.md" in report.removed


def test_companion_json_missing_no_link(main_claude: MainClaude) -> None:
    view.sync()
    main_claude.json.unlink()
    report = view.sync()
    assert not (view.view_dir() / ".claude.json").is_symlink()
    assert ".claude.json" in report.removed


def test_real_json_in_view_moved_to_companion(main_claude: MainClaude) -> None:
    main_claude.json.unlink()
    target = paths.ensure_private_dir(view.view_dir())
    (target / ".claude.json").write_text('{"made": "in view"}', encoding="utf-8")
    report = view.sync()
    assert main_claude.json.read_text(encoding="utf-8") == '{"made": "in view"}'
    assert (target / ".claude.json").readlink() == main_claude.json.resolve()
    assert ".claude.json" in report.merged


def test_main_dir_json_not_linked_without_config_dir(main_claude: MainClaude) -> None:
    (main_claude.dir / ".claude.json").write_text("{}", encoding="utf-8")
    view.sync()
    link = view.view_dir() / ".claude.json"
    assert link.readlink() == main_claude.json.resolve()
    assert link.readlink() != main_claude.dir.resolve() / ".claude.json"


def test_synced_name_in_main_not_linked(main_claude: MainClaude) -> None:
    (main_claude.dir / "settings.synced.json").write_text("{}", encoding="utf-8")
    view.sync()
    assert not (view.view_dir() / "settings.synced.json").is_symlink()


# --------------------------------------------------------------------------
# 不是链接的条目


def test_new_file_merged_and_linked(main_claude: MainClaude) -> None:
    target = paths.ensure_private_dir(view.view_dir())
    (target / "history.jsonl").write_text("line\n", encoding="utf-8")
    report = view.sync()
    assert (main_claude.dir / "history.jsonl").read_text(encoding="utf-8") == "line\n"
    assert (target / "history.jsonl").is_symlink()
    assert report.merged == ("history.jsonl",)
    assert report.stranded == ()


def test_new_dir_merged_and_linked(main_claude: MainClaude) -> None:
    target = paths.ensure_private_dir(view.view_dir())
    (target / "plugins" / "store").mkdir(parents=True)
    (target / "plugins" / "store" / "a.json").write_text("{}", encoding="utf-8")
    view.sync()
    assert (main_claude.dir / "plugins" / "store" / "a.json").is_file()
    assert (target / "plugins").is_symlink()


def test_existing_dir_merged_layer_by_layer(main_claude: MainClaude) -> None:
    view.sync()
    target = view.view_dir()
    (target / "projects").unlink()
    (target / "projects" / "p1").mkdir(parents=True)
    (target / "projects" / "p1" / "s.jsonl").write_text("s\n", encoding="utf-8")
    (main_claude.dir / "projects" / "p1").mkdir()
    (main_claude.dir / "projects" / "p1" / "old.jsonl").write_text("o\n", "utf-8")
    report = view.sync()
    assert (main_claude.dir / "projects" / "p1" / "s.jsonl").read_text("utf-8") == "s\n"
    assert (main_claude.dir / "projects" / "p1" / "old.jsonl").read_text(
        "utf-8"
    ) == "o\n"
    assert (target / "projects").is_symlink()
    assert report.merged == ("projects",)


def _dir_snapshot(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        key = str(path.relative_to(root))
        if path.is_symlink():
            result[key] = f"link:{path.readlink()}"
        elif path.is_dir():
            result[key] = "dir"
        else:
            result[key] = path.read_text(encoding="utf-8")
    return result


def test_dir_with_conflicting_file_untouched(main_claude: MainClaude) -> None:
    view.sync()
    target = view.view_dir()
    (target / "rules").unlink()
    (target / "rules").mkdir()
    (target / "rules" / "new.md").write_text("new\n", encoding="utf-8")
    (target / "rules" / "sample.md").write_text("view copy\n", encoding="utf-8")
    main_before = _dir_snapshot(main_claude.dir)
    view_before = _dir_snapshot(target / "rules")
    report = view.sync()
    assert report.stranded == (view.Stranded("rules", "dir_conflict"),)
    assert _dir_snapshot(main_claude.dir) == main_before
    assert _dir_snapshot(target / "rules") == view_before
    assert not (target / "rules").is_symlink()


def test_dir_with_link_untouched(main_claude: MainClaude, tmp_path: Path) -> None:
    target = paths.ensure_private_dir(view.view_dir())
    (target / "plugins").mkdir()
    (target / "plugins" / "x.json").write_text("{}", encoding="utf-8")
    (target / "plugins" / "elsewhere").symlink_to(tmp_path)
    (main_claude.dir / "plugins").mkdir()
    report = view.sync()
    assert report.stranded == (view.Stranded("plugins", "dir_conflict"),)
    assert list((main_claude.dir / "plugins").iterdir()) == []
    assert (target / "plugins" / "x.json").is_file()


def test_existing_main_file_not_overwritten(main_claude: MainClaude) -> None:
    view.sync()
    target = view.view_dir()
    (target / "CLAUDE.md").unlink()
    (target / "CLAUDE.md").write_text("view version\n", encoding="utf-8")
    report = view.sync()
    assert report.stranded == (view.Stranded("CLAUDE.md", "file_exists"),)
    main_text = (main_claude.dir / "CLAUDE.md").read_text("utf-8")
    assert main_text == "# 伪造的使用者 CLAUDE.md\n"
    assert (target / "CLAUDE.md").read_text("utf-8") == "view version\n"


def test_file_appearing_before_move_not_overwritten(
    main_claude: MainClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = paths.ensure_private_dir(view.view_dir())
    (target / "late.txt").write_text("view\n", encoding="utf-8")
    real_link = os.link

    def racing_link(src: object, dst: object, **kwargs: bool) -> None:
        Path(str(dst)).write_text("main\n", encoding="utf-8")
        real_link(str(src), str(dst), **kwargs)

    monkeypatch.setattr(os, "link", racing_link)
    report = view.sync()
    assert report.stranded == (view.Stranded("late.txt", "file_exists"),)
    assert (main_claude.dir / "late.txt").read_text(encoding="utf-8") == "main\n"
    assert (target / "late.txt").read_text(encoding="utf-8") == "view\n"


def _exdev(*_args: object, **_kwargs: object) -> None:
    raise OSError(errno.EXDEV, "cross-device link")


@pytest.mark.parametrize("kind", ["file", "dir"])
def test_cross_device(
    main_claude: MainClaude, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    target = paths.ensure_private_dir(view.view_dir())
    if kind == "file":
        (target / "item").write_text("x\n", encoding="utf-8")
        monkeypatch.setattr(os, "link", _exdev)
    else:
        (target / "item").mkdir()
        monkeypatch.setattr(os, "rename", _exdev)
    report = view.sync()
    assert report.stranded == (view.Stranded("item", "cross_device"),)
    assert (target / "item").exists()
    assert not (target / "item").is_symlink()
    assert not (main_claude.dir / "item").exists()


def test_link_failed_when_name_reappears(
    main_claude: MainClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = paths.ensure_private_dir(view.view_dir())
    (target / "fresh.txt").write_text("x\n", encoding="utf-8")
    real_symlink = os.symlink

    def racing_symlink(src: object, dst: object, *args: object) -> None:
        if Path(str(dst)).name == "fresh.txt":
            Path(str(dst)).write_text("again\n", encoding="utf-8")
        real_symlink(str(src), str(dst))

    monkeypatch.setattr(os, "symlink", racing_symlink)
    report = view.sync()
    assert view.Stranded("fresh.txt", "link_failed") in report.stranded
    assert (main_claude.dir / "fresh.txt").read_text(encoding="utf-8") == "x\n"
    assert (target / "CLAUDE.md").is_symlink()


# --------------------------------------------------------------------------
# 用户设置的写出


def test_view_settings_drop_keys(main_claude: MainClaude) -> None:
    doc = _main_doc(main_claude)
    doc.update(
        {
            "availableModels": ["x"],
            "modelOverrides": {},
            "modelPicker": {},
            "apiKeyHelper": "h",
        }
    )
    _edit_main(main_claude, doc)
    view.sync()
    written = _view_doc()
    for key in view.DROPPED_KEYS:
        assert key not in written
    assert written["env"] == {"OTHER": "1"}
    assert written["permissions"] == {"allow": ["Bash(ls:*)"]}
    path = view.view_dir() / "settings.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    synced = view.view_dir() / "settings.synced.json"
    assert stat.S_IMODE(synced.stat().st_mode) == 0o600


def test_settings_not_rewritten_when_unchanged() -> None:
    view.sync()
    files = [view.view_dir() / name for name in view.OWN_FILES]
    before = [path.stat().st_mtime_ns for path in files]
    for _ in range(2):
        report = view.sync()
        assert [path.stat().st_mtime_ns for path in files] == before
        assert (report.dropped, report.reset) == ((), False)


def test_missing_view_settings_written_from_main(main_claude: MainClaude) -> None:
    view.sync()
    (view.view_dir() / "settings.json").unlink()
    report = view.sync()
    assert report.reset is False
    assert _view_doc()["permissions"] == _main_doc(main_claude)["permissions"]


@pytest.mark.parametrize("case", ["no_synced", "bad_view", "bad_synced"])
def test_uncomparable_settings_reset(main_claude: MainClaude, case: str) -> None:
    view.sync()
    target = view.view_dir()
    _write_view_settings({"theme": "custom", "permissions": {"allow": []}})
    if case == "no_synced":
        (target / "settings.synced.json").unlink()
    elif case == "bad_view":
        (target / "settings.json").write_text("{bad", encoding="utf-8")
    else:
        (target / "settings.synced.json").write_text("{bad", encoding="utf-8")
    report = view.sync()
    assert report.reset is True
    assert "theme" not in _view_doc()
    assert _view_doc()["permissions"] == _main_doc(main_claude)["permissions"]


def test_session_model_dropped_and_model_settings_kept() -> None:
    """会话保存的 model 与顶层 effortLevel 不保留；按模型保存的档位保留（设计 1.5）。"""
    view.sync()
    doc = _view_doc()
    doc["model"] = "gw/saved"
    doc["effortLevel"] = "low"
    doc["modelSettings"] = {"gw/saved": {"effortLevel": "low"}}
    _write_view_settings(doc)
    report = view.sync()
    written = _view_doc()
    assert "model" not in written
    assert "effortLevel" not in written
    assert written["modelSettings"] == {"gw/saved": {"effortLevel": "low"}}
    assert report.dropped == ()
    view.sync()
    assert _view_doc()["modelSettings"] == {"gw/saved": {"effortLevel": "low"}}


def _save_efforts(entries: dict[str, str]) -> None:
    """扮演会话里的 /effort 保存：在视图用户设置的 modelSettings 里写档位。"""
    doc = _view_doc()
    block = doc.setdefault("modelSettings", {})
    assert isinstance(block, dict)
    for model, level in entries.items():
        block[model] = {"effortLevel": level}
    _write_view_settings(doc)


def test_main_adds_model_settings_block(main_claude: MainClaude) -> None:
    """主设置整块新增 modelSettings：同名条目按主设置，其余 claudex 一侧的条目保留。"""
    view.sync()
    _save_efforts({"gw/a": "low", "gw/b": "high"})
    view.sync()
    main = _main_doc(main_claude)
    main["modelSettings"] = {"gw/b": {"effortLevel": "max"}, "native": {"x": 1}}
    _edit_main(main_claude, main)
    report = view.sync()
    assert _view_doc()["modelSettings"] == {
        "gw/b": {"effortLevel": "max"},
        "native": {"x": 1},
        "gw/a": {"effortLevel": "low"},
    }
    assert report.dropped == (("modelSettings", "gw/b"),)


def test_main_removes_model_settings_block(main_claude: MainClaude) -> None:
    """主设置整块删去 modelSettings：主设置的条目随之消失，claudex 一侧的条目保留。"""
    main = _main_doc(main_claude)
    main["modelSettings"] = {"native": {"x": 1}}
    _edit_main(main_claude, main)
    view.sync()
    _save_efforts({"gw/a": "low"})
    view.sync()
    del main["modelSettings"]
    _edit_main(main_claude, main)
    report = view.sync()
    assert _view_doc()["modelSettings"] == {"gw/a": {"effortLevel": "low"}}
    assert report.dropped == ()


def test_model_settings_same_entry_conflict_main_wins(main_claude: MainClaude) -> None:
    main = _main_doc(main_claude)
    main["modelSettings"] = {"gw/a": {"effortLevel": "high"}}
    _edit_main(main_claude, main)
    view.sync()
    _save_efforts({"gw/a": "low"})
    main["modelSettings"] = {"gw/a": {"effortLevel": "max"}}
    _edit_main(main_claude, main)
    report = view.sync()
    assert _view_doc()["modelSettings"] == {"gw/a": {"effortLevel": "max"}}
    assert report.dropped == (("modelSettings", "gw/a", "effortLevel"),)


def test_diff_model_settings_by_entry() -> None:
    before: Doc = {"a": 1}
    after: Doc = {"a": 1, "modelSettings": {"m1": {"effortLevel": "low"}, "m2": {}}}
    assert view.diff(before, after) == (
        Change(("modelSettings", "m1"), "set", {"effortLevel": "low"}),
        Change(("modelSettings", "m2"), "set", {}),
    )
    assert view.diff(after, before) == (
        Change(("modelSettings", "m1"), "delete", None),
        Change(("modelSettings", "m2"), "delete", None),
    )


def test_apply_creates_model_settings_block() -> None:
    changes = (Change(("modelSettings", "m1"), "set", {"effortLevel": "low"}),)
    assert view.apply({"a": 1}, changes) == {
        "a": 1,
        "modelSettings": {"m1": {"effortLevel": "low"}},
    }


def _saved(lock_timeout: float = view.VIEW_LOCK_TIMEOUT) -> str | None:
    with view.pending_save(lock_timeout=lock_timeout, create_lock=False) as pending:
        return pending.model


def _lock_held() -> bool:
    """另开一个描述符取视图目录的锁：取不到说明锁正被持有。"""
    with _lock_path().open("a") as other:
        try:
            fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(other.fileno(), fcntl.LOCK_UN)
        return False


def _lock_path() -> Path:
    return paths.ensure_private_dir(paths.views_root()) / f"{view.view_dir().name}.lock"


def test_saved_model_read_without_change() -> None:
    assert _saved() is None
    view.sync()
    assert _saved() is None
    doc = _view_doc()
    doc["model"] = "gw/saved"
    _write_view_settings(doc)
    before = (view.view_dir() / "settings.json").read_bytes()
    assert _saved() == "gw/saved"
    assert (view.view_dir() / "settings.json").read_bytes() == before
    view.sync()
    assert _saved() is None


@pytest.mark.parametrize("value", [1, "", None])
def test_saved_model_ignores_non_text(value: object) -> None:
    view.sync()
    doc = _view_doc()
    doc["model"] = value
    _write_view_settings(doc)
    assert _saved() is None


def test_saved_model_unparsable_view_settings() -> None:
    view.sync()
    (view.view_dir() / "settings.json").write_text("{bad", encoding="utf-8")
    assert _saved() is None


def test_saved_model_without_view_creates_nothing(roots: Roots) -> None:
    assert _saved() is None
    assert not roots.state.exists()


def test_saved_model_waits_for_lock() -> None:
    view.sync()
    with _lock_path().open("w") as holder:
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
        with pytest.raises(LaunchError):
            _saved(lock_timeout=0.1)


def test_saved_model_handled_under_lock() -> None:
    """在 pending_save 之内视图目录的锁仍被持有：另一处取锁会失败。"""
    view.sync()
    with view.pending_save():
        assert _lock_held() is True
    assert _lock_held() is False


def test_pending_save_lock_created_without_view(roots: Roots) -> None:
    """要写记录的一方（create_lock 为真）在视图目录不存在时同样取锁。"""
    with view.pending_save() as pending:
        assert pending.model is None
        assert _lock_held() is True
        pending.drop()
    assert roots.state.exists()


def test_pending_save_drop_removes_only_model() -> None:
    view.sync()
    doc = _view_doc()
    doc["model"] = "gw/saved"
    doc["modelSettings"] = {"gw/saved": {"effortLevel": "low"}}
    _write_view_settings(doc)
    with view.pending_save() as pending:
        assert pending.model == "gw/saved"
        pending.drop()
    written = _view_doc()
    assert "model" not in written
    assert written["modelSettings"] == {"gw/saved": {"effortLevel": "low"}}
    assert written["permissions"] == doc["permissions"]
    assert _saved() is None


def test_pending_save_drop_keeps_newer_save() -> None:
    """读出之后另一场会话又保存了别的模型：drop 不删这个新保存。"""
    view.sync()
    doc = _view_doc()
    doc["model"] = "gw/first"
    _write_view_settings(doc)
    with view.pending_save() as pending:
        assert pending.model == "gw/first"
        newer = _view_doc()
        newer["model"] = "gw/second"
        _write_view_settings(newer)
        pending.drop()
    assert _view_doc()["model"] == "gw/second"


def test_sync_hands_pending_save_before_rewrite() -> None:
    """同步在锁内、重写用户设置之前把待读出的保存交给 before_rewrite。"""
    view.sync()
    doc = _view_doc()
    doc["model"] = "gw/late"
    _write_view_settings(doc)
    seen: list[tuple[str | None, bool, bool]] = []

    def before_rewrite(saved: str | None) -> None:
        still_there = "model" in _view_doc()
        seen.append((saved, _lock_held(), still_there))

    view.sync(before_rewrite=before_rewrite)
    assert seen == [("gw/late", True, True)]
    assert "model" not in _view_doc()


def test_saved_model_handlers_do_not_interleave() -> None:
    """两次启动同时处理保存：读改写在锁内逐个完成，两边的记录都留下。"""
    view.sync()
    record = view.view_dir().parent / "record-under-test.json"
    record.write_text("{}", encoding="utf-8")

    def update(name: str) -> None:
        with view.pending_save(lock_timeout=0):
            current = json.loads(record.read_text(encoding="utf-8"))
            current[name] = True
            record.write_text(json.dumps(current), encoding="utf-8")

    with ThreadPoolExecutor(max_workers=1) as pool:
        with view.pending_save():
            with pytest.raises(LaunchError, match="等待视图目录的锁"):
                pool.submit(update, "b").result(timeout=5)
            record.write_text('{"a": true}', encoding="utf-8")
        pool.submit(update, "b").result(timeout=5)
    assert json.loads(record.read_text(encoding="utf-8")) == {"a": True, "b": True}


def test_session_permission_kept_and_main_addition_flows(
    main_claude: MainClaude,
) -> None:
    view.sync()
    doc = _view_doc()
    doc["permissions"] = {"allow": ["Bash(ls:*)", "Bash(git status)"]}
    _write_view_settings(doc)
    main = _main_doc(main_claude)
    main["permissions"] = {"allow": ["Bash(ls:*)", "Read(./x)"]}
    _edit_main(main_claude, main)
    report = view.sync()
    allow = _view_doc()["permissions"]
    assert isinstance(allow, dict)
    assert sorted(allow["allow"]) == ["Bash(git status)", "Bash(ls:*)", "Read(./x)"]
    assert report.dropped == ()


def test_hook_items_from_both_sides(main_claude: MainClaude) -> None:
    view.sync()
    mine_hook = {"matcher": "", "hooks": [{"type": "command", "command": "a"}]}
    main_hook = {"matcher": "", "hooks": [{"type": "command", "command": "b"}]}
    doc = _view_doc()
    doc["hooks"] = {"UserPromptSubmit": [mine_hook]}
    _write_view_settings(doc)
    main = _main_doc(main_claude)
    main["hooks"] = {"UserPromptSubmit": [main_hook]}
    _edit_main(main_claude, main)
    view.sync()
    hooks = _view_doc()["hooks"]
    assert isinstance(hooks, dict)
    assert hooks["UserPromptSubmit"] == [main_hook, mine_hook]


def test_change_written_into_main_leaves_no_diff(main_claude: MainClaude) -> None:
    view.sync()
    doc = _view_doc()
    doc["permissions"] = {"allow": ["Bash(ls:*)", "Bash(git status)"]}
    _write_view_settings(doc)
    view.sync()
    assert view.inspect().changes != ()
    main = _main_doc(main_claude)
    main["permissions"] = {"allow": ["Bash(ls:*)", "Bash(git status)"]}
    _edit_main(main_claude, main)
    view.sync()
    assert view.inspect().changes == ()


def test_scalar_conflict_main_wins(main_claude: MainClaude) -> None:
    main = _main_doc(main_claude)
    main["theme"] = "light"
    _edit_main(main_claude, main)
    view.sync()
    doc = _view_doc()
    doc["theme"] = "dark"
    _write_view_settings(doc)
    main["theme"] = "solar"
    _edit_main(main_claude, main)
    report = view.sync()
    assert _view_doc()["theme"] == "solar"
    assert report.dropped == (("theme",),)


def test_same_value_both_sides_no_conflict(main_claude: MainClaude) -> None:
    view.sync()
    doc = _view_doc()
    doc["theme"] = "dark"
    _write_view_settings(doc)
    main = _main_doc(main_claude)
    main["theme"] = "dark"
    _edit_main(main_claude, main)
    report = view.sync()
    assert _view_doc()["theme"] == "dark"
    assert report.dropped == ()


@pytest.mark.parametrize(
    ("mine", "theirs", "dropped"),
    [
        # 会话改了整个键（换了类型）、主设置改了它下面的一项
        (
            lambda d: d.update(permissions=["x"]),
            lambda d: d["permissions"]["allow"].append("y"),
            ("permissions",),
        ),
        # 主设置改了整个键、会话改了它下面的一项
        (
            lambda d: d["permissions"]["allow"].append("y"),
            lambda d: d.update(permissions="managed"),
            ("permissions", "allow"),
        ),
        # 主设置删去父键而会话在它下面加了一项
        (
            lambda d: d["permissions"]["allow"].append("z"),
            lambda d: d.pop("permissions"),
            ("permissions", "allow"),
        ),
        # 会话删去父键而主设置改了它下面的一项
        (
            lambda d: d.pop("permissions"),
            lambda d: d["permissions"]["allow"].append("w"),
            ("permissions",),
        ),
    ],
)
def test_nested_conflicts_main_wins(
    main_claude: MainClaude,
    mine: Callable[[dict], object],
    theirs: Callable[[dict], object],
    dropped: tuple[str, ...],
) -> None:
    view.sync()
    doc = _view_doc()
    mine(doc)
    _write_view_settings(doc)
    main = _main_doc(main_claude)
    theirs(main)
    _edit_main(main_claude, main)
    report = view.sync()
    expected = {k: v for k, v in main.items() if k not in view.DROPPED_KEYS}
    expected["env"] = {"OTHER": "1"}
    assert _view_doc() == expected
    assert dropped in report.dropped


def test_main_settings_empty(main_claude: MainClaude) -> None:
    path = main_claude.dir / "settings.json"
    path.write_text("", encoding="utf-8")
    _EXPECTED[-1]["expected"] = b""
    assert view.main_settings() == {}
    view.sync()
    assert _view_doc() == {}
    assert path.read_bytes() == b""


def test_main_settings_absent(main_claude: MainClaude) -> None:
    path = main_claude.dir / "settings.json"
    path.unlink()
    try:
        assert view.main_settings() == {}
        view.sync()
        assert _view_doc() == {}
        assert not path.exists()
    finally:
        path.write_bytes(_EXPECTED[-1]["expected"])


@pytest.mark.parametrize("text", ["{bad", "[1, 2]"])
def test_main_settings_unparsable(main_claude: MainClaude, text: str) -> None:
    path = main_claude.dir / "settings.json"
    path.write_text(text, encoding="utf-8")
    _EXPECTED[-1]["expected"] = text.encode()
    with pytest.raises(LaunchError) as caught:
        view.main_settings()
    assert str(path) in caught.value.message
    with pytest.raises(LaunchError):
        view.sync()
    assert not view.view_dir().exists()


# --------------------------------------------------------------------------
# diff、reconcile、apply 三个纯函数


def test_diff_mapping_shape() -> None:
    base: Doc = {"a": 1, "b": {"c": 2}, "d": 3}
    other: Doc = {"a": 1, "b": {"c": 5, "e": 6}, "f": 7}
    assert set(view.diff(base, other)) == {
        Change(("b", "c"), "replace", 5),
        Change(("b", "e"), "set", 6),
        Change(("d",), "delete", None),
        Change(("f",), "set", 7),
    }


def test_diff_scalar_list_shape() -> None:
    base: Doc = {"l": ["a", "b", "b"]}
    other: Doc = {"l": ["b", "c"]}
    assert set(view.diff(base, other)) == {
        Change(("l",), "add_items", ("c",)),
        Change(("l",), "remove_items", ("a",)),
    }


def test_diff_object_list_shape() -> None:
    first = {"x": 1, "y": [1]}
    second = {"x": 2}
    base: Doc = {"l": [first]}
    other: Doc = {"l": [{"y": [1], "x": 1}, second]}
    assert view.diff(base, other) == (Change(("l",), "add_items", (second,)),)


def test_diff_replace_shape() -> None:
    assert view.diff({"a": [1]}, {"a": {"k": 1}}) == (
        Change(("a",), "replace", {"k": 1}),
    )


def test_reconcile_rules() -> None:
    mine = (
        Change(("theme",), "replace", "dark"),
        Change(("l",), "add_items", ("x",)),
        Change(("p", "q"), "set", 1),
        Change(("same",), "set", 1),
    )
    theirs = (
        Change(("theme",), "replace", "light"),
        Change(("l",), "add_items", ("y",)),
        Change(("p",), "delete", None),
        Change(("same",), "set", 1),
    )
    kept, dropped = view.reconcile(mine, theirs)
    assert kept == (Change(("l",), "add_items", ("x",)), Change(("same",), "set", 1))
    assert dropped == (
        Change(("theme",), "replace", "dark"),
        Change(("p", "q"), "set", 1),
    )


def test_reconcile_list_add_vs_remove_same_item_conflicts() -> None:
    mine = (Change(("l",), "add_items", ("x",)),)
    theirs = (Change(("l",), "remove_items", ("x",)),)
    assert view.reconcile(mine, theirs) == ((), mine)


def test_apply_shapes() -> None:
    base: Doc = {"a": {"b": 1}, "l": ["x"], "o": [{"k": 1}], "r": 1}
    changes = (
        Change(("a", "c"), "set", 2),
        Change(("a", "b"), "delete", None),
        Change(("l",), "add_items", ("x", "y")),
        Change(("o",), "add_items", ({"k": 1}, {"k": 2})),
        Change(("o",), "remove_items", ({"k": 1},)),
        Change(("r",), "replace", [1]),
    )
    assert view.apply(base, changes) == {
        "a": {"c": 2},
        "l": ["x", "y"],
        "o": [{"k": 2}],
        "r": [1],
    }
    assert base == {"a": {"b": 1}, "l": ["x"], "o": [{"k": 1}], "r": 1}


def test_apply_skips_missing_parent() -> None:
    assert view.apply({"a": 1}, (Change(("p", "q"), "set", 1),)) == {"a": 1}


# --------------------------------------------------------------------------
# inspect 与 repair（供诊断）


def test_inspect_is_read_only(main_claude: MainClaude) -> None:
    view.sync()
    target = view.view_dir()
    (target / "CLAUDE.md").unlink()
    (target / "rules").unlink()
    (target / "rules").write_text("x", encoding="utf-8")
    before = _dir_snapshot(target)
    state = view.inspect()
    assert "CLAUDE.md" in state.broken
    assert view.Stranded("rules", "file_exists") in state.stranded
    assert _dir_snapshot(target) == before
    del main_claude


def test_inspect_lists_changes_without_values() -> None:
    view.sync()
    doc = _view_doc()
    doc["theme"] = "secret-looking-value"
    _write_view_settings(doc)
    changes = view.inspect().changes
    assert [(c.path, c.kind) for c in changes] == [(("theme",), "set")]


def test_repair_rebuilds_links(main_claude: MainClaude) -> None:
    view.sync()
    target = view.view_dir()
    (target / "CLAUDE.md").unlink()
    (target / "skills").unlink()
    (target / "skills").symlink_to(main_claude.dir / "rules")
    settings_before = (target / "settings.json").read_bytes()
    assert sorted(view.repair()) == ["CLAUDE.md", "skills"]
    assert (target / "CLAUDE.md").readlink() == main_claude.dir.resolve() / "CLAUDE.md"
    assert (target / "settings.json").read_bytes() == settings_before
    assert view.inspect().broken == ()


def test_constants() -> None:
    assert view.OWN_FILES == ("settings.json", "settings.synced.json")
    assert set(view.DROPPED_KEYS) == {
        "model",
        "availableModels",
        "modelOverrides",
        "modelPicker",
        "apiKeyHelper",
    }
    assert {"model", "effortLevel"} <= set(view.MODEL_KEYS)
    assert "modelSettings" not in view.MODEL_KEYS
