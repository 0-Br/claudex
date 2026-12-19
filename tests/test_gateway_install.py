"""`claudex.gateway.install`：网关二进制的下载、校验、解包与版本的切换（设计 §7.3）。

发布页与下载地址指到进程内的假服务；版本号都是虚构的。
"""

import hashlib
import io
import stat
import tarfile
from pathlib import Path

import pytest

from claudex import cli, paths
from claudex.gateway import install
from claudex.output import GatewayError
from fake_services import FakeServices

API_PATH = "/repos/router-for-me/CLIProxyAPI/releases/latest"


def _asset(version: str) -> str:
    return f"CLIProxyAPI_{version}_linux_amd64.tar.gz"


def _archive(members: list[tuple[str, bytes | None, str | None]]) -> bytes:
    """造一个 tar.gz：每项是（名字、文件内容、符号链接的目标）。"""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, content, link in members:
            info = tarfile.TarInfo(name)
            if link is not None:
                info.type = tarfile.SYMTYPE
                info.linkname = link
                archive.addfile(info)
            else:
                data = content or b""
                info.size = len(data)
                info.mode = 0o755
                archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _binary(version: str) -> bytes:
    return f"#!/bin/sh\necho fake gateway {version}\n".encode()


def _publish(
    services: FakeServices,
    version: str,
    archive: bytes | None = None,
    *,
    checksum: str | None = None,
) -> None:
    data = (
        archive
        if archive is not None
        else _archive(
            [("cli-proxy-api", _binary(version), None), ("LICENSE", b"license", None)]
        )
    )
    digest = checksum or hashlib.sha256(data).hexdigest()
    base = f"/download/v{version}"
    services.releases.reply_raw("GET", f"{base}/{_asset(version)}", data)
    services.releases.reply_raw(
        "GET",
        f"{base}/checksums.txt",
        f"{digest}  {_asset(version)}\n0000  other.tar.gz\n".encode(),
        content_type="text/plain",
    )


@pytest.fixture
def releases(
    fake_services: FakeServices, monkeypatch: pytest.MonkeyPatch
) -> FakeServices:
    """把发布页与下载地址指到假服务，最新的正式发布是 2.0.0。"""
    url = fake_services.releases.url
    monkeypatch.setattr(install, "LATEST_RELEASE_URL", f"{url}{API_PATH}")
    monkeypatch.setattr(install, "DOWNLOAD_BASE_URL", f"{url}/download")
    fake_services.releases.reply("GET", API_PATH, {"tag_name": "v2.0.0"})
    _publish(fake_services, "2.0.0")
    _publish(fake_services, "1.0.0")
    return fake_services


def _downloads(services: FakeServices) -> int:
    return sum(1 for r in services.releases.requests if r.path.endswith(".tar.gz"))


def test_latest_release(releases: FakeServices) -> None:
    assert install.latest_release() == "2.0.0"
    del releases


def test_latest_release_bad_tag(releases: FakeServices) -> None:
    releases.releases.reply("GET", API_PATH, {"tag_name": "nightly"})
    with pytest.raises(GatewayError):
        install.latest_release()


def test_latest_release_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(install, "LATEST_RELEASE_URL", "http://127.0.0.1:9/none")
    with pytest.raises(GatewayError):
        install.latest_release()


def test_latest_release_truncated_response_fails_without_retry(
    releases: FakeServices,
) -> None:
    releases.releases.reply_truncated("GET", API_PATH, b'{"tag_name":')
    with pytest.raises(GatewayError, match=r"下载 .* 失败"):
        install.latest_release()
    assert [r.path for r in releases.releases.requests] == [API_PATH]


def test_install_truncated_asset_fails_before_writing(releases: FakeServices) -> None:
    asset = f"/download/v2.0.0/{_asset('2.0.0')}"
    releases.releases.reply_truncated("GET", asset, b"short asset")
    with pytest.raises(GatewayError, match=r"下载 .* 失败"):
        install.install("2.0.0")
    assert [r.path for r in releases.releases.requests] == [
        "/download/v2.0.0/checksums.txt",
        asset,
    ]
    assert not paths.gateway_versions_dir().exists()
    assert not paths.gateway_link().exists()


def test_install_latest(releases: FakeServices) -> None:
    installed = install.install(None)
    assert installed.version == "2.0.0"
    assert installed.switched is True
    expected = paths.gateway_versions_dir() / "2.0.0" / "cli-proxy-api"
    assert installed.path == expected
    assert expected.read_bytes() == _binary("2.0.0")
    assert stat.S_IMODE(expected.stat().st_mode) & 0o100
    assert paths.gateway_link().readlink() == expected
    # 只取出二进制，归档里其余的文件不解出
    assert [p.name for p in expected.parent.iterdir()] == ["cli-proxy-api"]
    del releases


def test_install_switches_and_keeps_old(releases: FakeServices) -> None:
    install.install("1.0.0")
    newer = install.install("v2.0.0")
    assert newer.switched is True
    assert paths.gateway_link().readlink() == newer.path
    assert (paths.gateway_versions_dir() / "1.0.0" / "cli-proxy-api").is_file()
    count = _downloads(releases)
    back = install.install("1.0.0")
    assert back.switched is True
    assert paths.gateway_link().readlink() == back.path
    assert _downloads(releases) == count
    same = install.install("1.0.0")
    assert same.switched is False


def _assert_nothing_installed(version: str) -> None:
    assert not (paths.gateway_versions_dir() / version).exists()
    assert not paths.gateway_link().is_symlink()


def test_checksum_mismatch_not_extracted(releases: FakeServices) -> None:
    _publish(releases, "3.0.0", checksum="0" * 64)
    with pytest.raises(GatewayError) as caught:
        install.install("3.0.0")
    assert "3.0.0" in caught.value.message
    _assert_nothing_installed("3.0.0")


def test_checksum_missing_entry(releases: FakeServices) -> None:
    releases.releases.reply_raw(
        "GET", "/download/v1.0.0/checksums.txt", b"abc  other.tar.gz\n"
    )
    with pytest.raises(GatewayError):
        install.install("1.0.0")
    _assert_nothing_installed("1.0.0")


@pytest.mark.parametrize(
    "members",
    [
        [("cli-proxy-api", b"x", None), ("../escape", b"x", None)],
        [("cli-proxy-api", b"x", None), ("/abs/escape", b"x", None)],
        [("cli-proxy-api", None, "/etc/passwd")],
        [("cli-proxy-api", b"x", None), ("sub/link", None, "../../x")],
        [("LICENSE", b"x", None)],
    ],
)
def test_bad_archives_rejected(
    releases: FakeServices,
    tmp_path: Path,
    members: list[tuple[str, bytes | None, str | None]],
) -> None:
    _publish(releases, "4.0.0", _archive(members))
    with pytest.raises(GatewayError):
        install.install("4.0.0")
    _assert_nothing_installed("4.0.0")
    assert not (tmp_path / "escape").exists()
    assert not (paths.gateway_versions_dir() / "escape").exists()


def test_bad_version_argument(releases: FakeServices) -> None:
    with pytest.raises(GatewayError):
        install.install("latest-please")
    del releases


def test_cli_gateway_install(
    releases: FakeServices, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["gateway", "install", "1.0.0"]) == 0
    out = capsys.readouterr().out
    assert "1.0.0" in out
    assert paths.gateway_link().readlink().parent.name == "1.0.0"
    del releases


def test_cli_status_shows_latest(
    releases: FakeServices,
    write_config: object,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert callable(write_config)
    write_config(_CONFIG)
    assert cli.main(["gateway", "status"]) == 0
    assert "最新的正式发布：2.0.0" in capsys.readouterr().out
    del releases


def test_cli_status_when_latest_unknown(
    write_config: object,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert callable(write_config)
    write_config(_CONFIG)
    monkeypatch.setattr(install, "LATEST_RELEASE_URL", "http://127.0.0.1:9/none")
    assert cli.main(["gateway", "status"]) == 0
    assert "最新的正式发布：未取得" in capsys.readouterr().out


_CONFIG = """
[sources.sub]
type = "codex"

[profiles.main]
main = "sub/model-a"
fable = "sub/model-a"
opus = "sub/model-a"
sonnet = "sub/model-a"
haiku = "sub/model-a"
"""
