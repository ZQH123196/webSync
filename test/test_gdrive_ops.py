"""Google Drive Provider 的传输、归档、安全与错误分类行为（离线 fake rclone）。"""

from __future__ import annotations

import io
import json
import sqlite3
import tarfile
from pathlib import Path

import pytest

from websync import archive as archive_module
from websync import config as config_module
from websync import ops, remote
from websync.providers import rclone
from websync.providers.base import RemoteProvider
from websync.errors import KIND_CONFIG, KIND_TRANSFER, KIND_VERIFY, WebSyncError
from websync.transfer import Progress

from .conftest import Sandbox

pytestmark = [pytest.mark.fast]

PREFIX = "20260101000000"
SECRET_ACCESS = "SENTINEL-ACCESS-TOKEN-123456"
SECRET_REFRESH = "SENTINEL-REFRESH-TOKEN-123456"
SECRET_LITERAL = "SENTINEL-LITERAL-SECRET-123456"


def write_gdrive_config(
    sandbox: Sandbox,
    *,
    archive_dirs: bool = True,
    remote: str = "gdrive:",
    root: str = "",
    rclone_conf: Path | None = None,
    create_conf: bool = True,
    conf_mode: int = 0o600,
    remote_dir: str = "/",
    extra_gdrive: str = "",
    name: str = "gdrive.toml",
):
    conf = rclone_conf or (sandbox.root / "config" / "rclone.conf")
    conf.parent.mkdir(parents=True, exist_ok=True)
    if create_conf:
        conf.write_text(
            "[gdrive]\ntype = drive\n"
            f'token = {{"access_token":"{SECRET_ACCESS}","refresh_token":"{SECRET_REFRESH}"}}\n'
            f'client_secret = "{SECRET_LITERAL}"\n',
            encoding="utf-8",
        )
        conf.chmod(conf_mode)
    config_path = sandbox.root / name
    lines = [
        "[remote]",
        'provider = "gdrive"',
        f'dir = "{remote_dir}"',
        "",
        "[local]",
        f'db_dir = "{sandbox.db_dir}"',
        f'download_dir = "{sandbox.root / "inbox"}"',
        "",
        "[tools]",
        'kuake_bin = ""',
        'goquark_bin = ""',
        'sqlite3_bin = "sqlite3"',
        f'goquark_config = "{sandbox.home / ".config/goquark/config.json"}"',
        "",
        "[providers.gdrive]",
        f'remote = "{remote}"',
        f'root = "{root}"',
        f'rclone_config = "{conf}"',
        f"archive_dirs = {'true' if archive_dirs else 'false'}",
        extra_gdrive,
        "",
    ]
    config_path.write_text("\n".join(lines), encoding="utf-8")
    return config_module.load(config_path)


def _toolset(config):
    return ops.resolve_tools(config)


def _push(config, name: str = "system.db", **kwargs):
    return ops.push(
        config,
        _toolset(config),
        config.db_dir / name,
        prefix=kwargs.pop("prefix", PREFIX),
        verify_attempts=kwargs.pop("attempts", 1),
        verify_delay=0,
        **kwargs,
    )


def test_gdrive_push_snapshot_and_sidecar(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)

    outcome = _push(gconfig)
    main = sandbox.remote / f"{PREFIX}-system.db"
    sidecar = sandbox.remote / f"{PREFIX}-system.db.sha256"

    assert outcome.name == f"{PREFIX}-system.db"
    assert main.is_file()
    assert main.stat().st_size == outcome.size
    assert sidecar.read_text(encoding="utf-8").split()[0] == outcome.sha256
    assert outcome.sha256 == ops.sha256_of(main)


def test_gdrive_push_uploads_non_sqlite_as_is(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)
    note = sandbox.db_dir / "说明.txt"
    note.write_text("不是数据库", encoding="utf-8")

    outcome = _push(gconfig, "说明.txt")

    assert (sandbox.remote / f"{PREFIX}-说明.txt").read_text(encoding="utf-8") == "不是数据库"
    assert outcome.name == f"{PREFIX}-说明.txt"


def test_gdrive_push_refuses_same_name(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)
    (sandbox.remote / f"{PREFIX}-system.db").write_bytes(b"existing")

    with pytest.raises(WebSyncError) as caught:
        _push(gconfig)

    assert caught.value.kind == KIND_VERIFY
    assert "同名" in caught.value.message
    assert (sandbox.remote / f"{PREFIX}-system.db").read_bytes() == b"existing"


def test_gdrive_push_detects_remote_size_mismatch(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    gconfig = write_gdrive_config(sandbox)
    monkeypatch.setenv("FAKE_RCLONE_TRUNCATE_UPLOAD", "50")

    with pytest.raises(WebSyncError) as caught:
        _push(gconfig)

    assert caught.value.kind == KIND_VERIFY
    assert "字节数" in caught.value.message


def test_gdrive_push_classifies_rate_limit(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    gconfig = write_gdrive_config(sandbox)
    monkeypatch.setenv("FAKE_RCLONE_FAIL_UPLOAD", "1")
    monkeypatch.setenv("FAKE_RCLONE_ERROR", "429 rateLimitExceeded: too many requests")

    with pytest.raises(WebSyncError) as caught:
        _push(gconfig)

    assert caught.value.kind == KIND_TRANSFER
    assert caught.value.code == rclone.RCLONE_RATE_LIMIT
    assert "transfers" in " ".join(caught.value.problems)


def test_gdrive_pull_verifies_sha256(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)
    stored = sandbox.remote / f"{PREFIX}-novel.db"
    stored.write_bytes((sandbox.db_dir / "novel.db").read_bytes())
    digest = ops.sha256_of(stored)
    (sandbox.remote / f"{PREFIX}-novel.db.sha256").write_text(
        f"{digest}  {PREFIX}-novel.db\n", encoding="utf-8"
    )
    inbox = sandbox.root / "inbox"

    outcomes = ops.pull_named(
        gconfig,
        _toolset(gconfig),
        f"{PREFIX}-novel.db",
        inbox,
        on_progress=lambda _p: None,
    )

    outcome = outcomes[0]
    assert outcome.sha256_verified is True
    assert outcome.extracted is False
    assert outcome.path == inbox / f"{PREFIX}-novel.db"
    assert ops.sha256_of(outcome.path) == digest
    assert list(inbox.glob("*.part")) == []


def test_gdrive_pull_size_mismatch_cleans_part(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    gconfig = write_gdrive_config(sandbox)
    stored = sandbox.remote / f"{PREFIX}-novel.db"
    stored.write_bytes(b"x" * 1000)
    monkeypatch.setenv("FAKE_RCLONE_TRUNCATE_DOWNLOAD", "10")
    inbox = sandbox.root / "inbox"

    with pytest.raises(WebSyncError) as caught:
        ops.pull(
            gconfig,
            _toolset(gconfig),
            remote.RemoteEntry(f"{PREFIX}-novel.db", 1000),
            inbox,
        )

    assert caught.value.kind == KIND_VERIFY
    assert list(inbox.iterdir()) == []


def test_gdrive_pull_rejects_sha256_mismatch(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)
    stored = sandbox.remote / f"{PREFIX}-novel.db"
    stored.write_bytes(b"content")
    (sandbox.remote / f"{PREFIX}-novel.db.sha256").write_text("deadbeef  x\n", encoding="utf-8")
    inbox = sandbox.root / "inbox"

    with pytest.raises(WebSyncError) as caught:
        ops.pull(
            gconfig,
            _toolset(gconfig),
            remote.RemoteEntry(f"{PREFIX}-novel.db", stored.stat().st_size),
            inbox,
        )

    assert caught.value.kind == KIND_VERIFY
    assert "sha256" in caught.value.message
    assert list(inbox.iterdir()) == []


def test_gdrive_push_classifies_auth_failure(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    gconfig = write_gdrive_config(sandbox)
    monkeypatch.setenv("FAKE_RCLONE_FAIL_UPLOAD", "1")
    monkeypatch.setenv("FAKE_RCLONE_ERROR", 'oauth2: "invalid_grant" Token has been expired or revoked')

    with pytest.raises(WebSyncError) as caught:
        _push(gconfig)

    assert caught.value.code == rclone.RCLONE_AUTH
    assert any("rclone authorize" in item or "reconnect" in item for item in caught.value.problems)


# ---------------------------------------------------------------- 归档


def _make_tree(base: Path) -> Path:
    folder = base / "备份"
    (folder / "子目录").mkdir(parents=True)
    (folder / "a.txt").write_text("A", encoding="utf-8")
    (folder / "子目录" / "b.txt").write_text("B", encoding="utf-8")
    (folder / "空目录").mkdir()
    return folder


def test_gdrive_archive_upload_creates_sorted_tar_and_sidecar(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)
    folder = _make_tree(sandbox.db_dir)

    outcomes = ops.push_tree(
        gconfig,
        _toolset(gconfig),
        folder,
        prefix=PREFIX,
        verify_attempts=1,
        verify_delay=0,
    )

    archive_name = f"{PREFIX}-备份.tar"
    archive_file = sandbox.remote / archive_name
    sidecar = sandbox.remote / f"{archive_name}.sha256"
    assert [outcome.name for outcome in outcomes] == [archive_name]
    assert outcomes[0].archived is True
    assert archive_file.is_file()
    assert sidecar.read_text(encoding="utf-8").split()[0] == ops.sha256_of(archive_file)
    if ops.staging_dir().is_dir():
        assert list(ops.staging_dir().glob("*")) == []

    with tarfile.open(archive_file, "r:") as archive:
        members = archive.getmembers()
        names = [member.name for member in members]
        assert names == sorted(names)
        assert all(not name.startswith("/") and ".." not in Path(name).parts for name in names)
        assert "a.txt" in names and "子目录/b.txt" in names
        assert archive.extractfile("子目录/b.txt").read() == b"B"


def test_gdrive_archive_download_extracts_safely(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)
    folder = _make_tree(sandbox.db_dir)
    ops.push_tree(
        gconfig,
        _toolset(gconfig),
        folder,
        prefix=PREFIX,
        verify_attempts=1,
        verify_delay=0,
    )
    archive_name = f"{PREFIX}-备份.tar"
    inbox = sandbox.root / "inbox"

    outcomes = ops.pull_named(gconfig, _toolset(gconfig), archive_name, inbox)

    outcome = outcomes[0]
    assert outcome.extracted is True
    assert outcome.sha256_verified is True
    target = inbox / f"{PREFIX}-备份"
    assert outcome.path == target
    assert (target / "a.txt").read_text(encoding="utf-8") == "A"
    assert (target / "子目录" / "b.txt").read_text(encoding="utf-8") == "B"
    assert (target / "空目录").is_dir()
    assert not (inbox / archive_name).exists()
    assert list(inbox.glob("*.part")) == []
    assert list(inbox.glob(".websync-extract-*")) == []


def _raw_tar(path: Path, entries: list[tuple[tarfile.TarInfo, bytes | None]]) -> Path:
    with tarfile.open(path, "w") as archive:
        for info, data in entries:
            if data is not None:
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
            else:
                archive.addfile(info)
    return path


def test_gdrive_archive_rejects_path_traversal(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)
    archive_name = f"{PREFIX}-evil.tar"
    tar_path = _raw_tar(
        sandbox.root / "evil.tar",
        [(tarfile.TarInfo("../escape.txt"), b"bad")],
    )
    (sandbox.remote / archive_name).write_bytes(tar_path.read_bytes())
    inbox = sandbox.root / "inbox"

    with pytest.raises(WebSyncError) as caught:
        ops.pull_named(gconfig, _toolset(gconfig), archive_name, inbox)

    assert caught.value.kind == KIND_VERIFY
    assert not (inbox / "escape.txt").exists()
    assert not (sandbox.root / "escape.txt").exists()
    assert not (inbox / f"{PREFIX}-evil").exists()
    assert list(inbox.glob(".websync-extract-*")) == []


def test_gdrive_archive_rejects_symlink(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)
    archive_name = f"{PREFIX}-link.tar"
    link = tarfile.TarInfo("link")
    link.type = tarfile.SYMTYPE
    link.linkname = "/etc/passwd"
    tar_path = _raw_tar(sandbox.root / "link.tar", [(link, None)])
    (sandbox.remote / archive_name).write_bytes(tar_path.read_bytes())
    inbox = sandbox.root / "inbox"

    with pytest.raises(WebSyncError) as caught:
        ops.pull_named(gconfig, _toolset(gconfig), archive_name, inbox)

    assert caught.value.kind == KIND_VERIFY
    assert not (inbox / f"{PREFIX}-link").exists()


def test_gdrive_archive_checksum_mismatch_refuses_extract(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)
    archive_name = f"{PREFIX}-backup.tar"
    tar_path = _raw_tar(
        sandbox.root / "ok.tar", [(tarfile.TarInfo("a.txt"), b"A")]
    )
    (sandbox.remote / archive_name).write_bytes(tar_path.read_bytes())
    (sandbox.remote / f"{archive_name}.sha256").write_text("deadbeef  x\n", encoding="utf-8")
    inbox = sandbox.root / "inbox"

    with pytest.raises(WebSyncError) as caught:
        ops.pull_named(gconfig, _toolset(gconfig), archive_name, inbox)

    assert "sha256" in caught.value.message
    assert not (inbox / f"{PREFIX}-backup").exists()
    assert list(inbox.iterdir()) == []


def test_gdrive_no_archive_uploads_each_file(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox, archive_dirs=False)

    outcomes = ops.push_tree(
        gconfig,
        _toolset(gconfig),
        _make_tree(sandbox.db_dir),
        prefix=PREFIX,
        verify_attempts=1,
        verify_delay=0,
    )

    root = sandbox.remote / f"{PREFIX}-备份"
    assert (root / "a.txt").read_text(encoding="utf-8") == "A"
    assert (root / "子目录" / "b.txt").read_text(encoding="utf-8") == "B"
    assert not (sandbox.remote / f"{PREFIX}-备份.tar").exists()
    assert len(outcomes) == 2
    assert all(outcome.archived is False for outcome in outcomes)


def test_gdrive_push_tree_archive_override(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox, archive_dirs=False)

    outcomes = ops.push_tree(
        gconfig,
        _toolset(gconfig),
        _make_tree(sandbox.db_dir),
        prefix=PREFIX,
        archive=True,
        verify_attempts=1,
        verify_delay=0,
    )

    assert [outcome.name for outcome in outcomes] == [f"{PREFIX}-备份.tar"]
    assert (sandbox.remote / f"{PREFIX}-备份.tar").is_file()


# ---------------------------------------------------------------- 环境、安全、删除


def test_gdrive_inherits_proxy_environment_both_cases(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    gconfig = write_gdrive_config(sandbox)
    dump = sandbox.root / "env.json"
    monkeypatch.setenv("FAKE_RCLONE_ENV_DUMP", str(dump))
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:10808")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:10808")
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    monkeypatch.setenv("no_proxy", "example.com")

    ops.list_remote(gconfig, _toolset(gconfig))

    captured = json.loads(dump.read_text(encoding="utf-8"))
    assert captured["http_proxy"] == "http://127.0.0.1:10808"
    assert captured["HTTPS_PROXY"] == "http://127.0.0.1:10808"
    assert captured["NO_PROXY"] == "localhost,127.0.0.1"
    assert captured["no_proxy"] == "example.com"


def test_gdrive_errors_and_logs_do_not_leak_config_or_token(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    gconfig = write_gdrive_config(sandbox)
    monkeypatch.setenv("FAKE_RCLONE_FAIL_UPLOAD", "1")
    monkeypatch.setenv("FAKE_RCLONE_ERROR", "simulated transfer failure")
    monkeypatch.setenv("FAKE_RCLONE_LEAK_CONFIG", "1")
    monkeypatch.setenv("FAKE_RCLONE_LEAK_TOKEN", "SENTINEL-LEAKED-TOKEN-9999")

    with pytest.raises(WebSyncError) as caught:
        _push(gconfig)

    exposed = "\n".join([caught.value.message, *caught.value.problems])
    for sentinel in (
        SECRET_ACCESS,
        SECRET_REFRESH,
        SECRET_LITERAL,
        "SENTINEL-LEAKED-TOKEN-9999",
    ):
        assert sentinel not in exposed
    log_path = sandbox.root / "cache/websync/logs/websync.log"
    log_text = log_path.read_text(encoding="utf-8") if log_path.is_file() else ""
    assert str(gconfig.gdrive.rclone_config) in log_text
    for sentinel in (SECRET_ACCESS, SECRET_REFRESH, SECRET_LITERAL):
        assert sentinel not in log_text


def test_gdrive_delete_requires_recursive_for_directory(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)
    folder = sandbox.remote / "旧目录"
    folder.mkdir()
    (folder / "a.txt").write_text("A", encoding="utf-8")

    with pytest.raises(WebSyncError) as caught:
        ops.delete_remote(gconfig, _toolset(gconfig), "旧目录")

    assert caught.value.kind == KIND_CONFIG
    assert folder.is_dir()
    ops.delete_remote(gconfig, _toolset(gconfig), "旧目录", recursive=True)
    assert not folder.exists()


def test_gdrive_delete_file_and_safe_name_validation(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)
    (sandbox.remote / "a.txt").write_text("A", encoding="utf-8")

    for bad in ("", ".", "..", "a*", "x/y", "x\\y", "q?", "a[1]"):
        with pytest.raises(WebSyncError) as caught:
            ops.delete_remote(gconfig, _toolset(gconfig), bad)
        assert caught.value.kind == KIND_CONFIG

    ops.delete_remote(gconfig, _toolset(gconfig), "a.txt")
    assert not (sandbox.remote / "a.txt").exists()


def test_gdrive_delete_uses_single_listing_for_stat(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    gconfig = write_gdrive_config(sandbox)
    (sandbox.remote / "a.txt").write_text("A", encoding="utf-8")
    provider = ops.resolve_provider(gconfig, _toolset(gconfig))
    calls: list[str] = []
    real_list_entries = provider.list_entries

    def counting_list(*args, **kwargs):  # noqa: ANN002, ANN003
        calls.append("list")
        return real_list_entries(*args, **kwargs)

    monkeypatch.setattr(provider, "list_entries", counting_list)
    client = ops.SyncClient(provider, gconfig, _toolset(gconfig))

    client.delete_remote("a.txt")

    assert calls == ["list"]
    assert not (sandbox.remote / "a.txt").exists()


def test_gdrive_stat_reports_entry_and_missing(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)
    (sandbox.remote / "a.bin").write_bytes(b"12345")

    found = ops.stat_remote(gconfig, _toolset(gconfig), "a.bin")
    missing = ops.stat_remote(gconfig, _toolset(gconfig), "missing.bin")

    assert found is not None and found.size == 5 and found.is_dir is False
    assert missing is None


def test_gdrive_progress_callback_receives_parsed_progress(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)
    seen: list[Progress] = []

    _push(gconfig, "system.db", on_progress=seen.append)

    assert seen
    assert seen[-1].percent == 100.0
    assert seen[-1].speed


def test_gdrive_push_cleans_staging_after_failure(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    gconfig = write_gdrive_config(sandbox)
    monkeypatch.setenv("FAKE_RCLONE_FAIL_UPLOAD", "1")
    monkeypatch.setenv("FAKE_RCLONE_ERROR", "connection refused")

    with pytest.raises(WebSyncError) as caught:
        _push(gconfig)

    assert caught.value.code == rclone.RCLONE_NETWORK
    leftovers = list(ops.staging_dir().glob("*")) if ops.staging_dir().is_dir() else []
    assert leftovers == []


def test_gdrive_no_archive_snapshots_sqlite_inside_directory(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox, archive_dirs=False)
    folder = sandbox.db_dir / "普通目录"
    folder.mkdir()
    (folder / "system.db").write_bytes((sandbox.db_dir / "system.db").read_bytes())
    steps: list[str] = []

    outcomes = ops.push_tree(
        gconfig,
        _toolset(gconfig),
        folder,
        prefix=PREFIX,
        verify_attempts=1,
        verify_delay=0,
        on_step=steps.append,
    )

    uploaded = sandbox.remote / f"{PREFIX}-普通目录" / "system.db"
    assert uploaded.is_file()
    assert len(outcomes) == 1
    assert outcomes[0].sha256 == ops.sha256_of(uploaded)
    assert any("SQLite 库：导出快照" in step for step in steps)
    connection = sqlite3.connect(uploaded)
    try:
        assert connection.execute("select count(*) from chapter").fetchone()[0] == 5
    finally:
        connection.close()


@pytest.mark.parametrize("bad", ["../escape", "a/b", "a\\b", ".", "..", "bad\x01"])
def test_gdrive_pull_rejects_unsafe_target_names(
    config, sandbox: Sandbox, bad: str
) -> None:
    gconfig = write_gdrive_config(sandbox)
    inbox = sandbox.root / "inbox"

    with pytest.raises(WebSyncError) as caught:
        ops.pull(gconfig, _toolset(gconfig), remote.RemoteEntry(bad, 1), inbox)

    assert caught.value.kind == KIND_VERIFY
    assert not (sandbox.root / "escape").exists()
    assert not inbox.exists()


def test_gdrive_pull_tree_rejects_unsafe_target_and_child_entries(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    gconfig = write_gdrive_config(sandbox)
    inbox = sandbox.root / "inbox"

    with pytest.raises(WebSyncError) as caught:
        ops.pull_tree(
            gconfig,
            _toolset(gconfig),
            remote.RemoteEntry("../escape", 0, is_dir=True),
            inbox,
        )
    assert caught.value.kind == KIND_VERIFY
    assert not inbox.exists()

    class BadListingProvider(RemoteProvider):
        name = "in-memory"
        label = "内存适配器"

        def list_entries(self, remote_dir, *, cancel=None, allow_missing=False, include_sidecars=False):
            return [remote.RemoteEntry("../evil.txt", 3)]

        def create_dir(self, remote_dir, name, *, cancel=None): ...  # noqa: E704
        def upload_file(self, local, remote_dir, name, *, on_progress=None, cancel=None): ...  # noqa: E704
        def download_file(self, remote_dir, name, local_part, *, on_progress=None, cancel=None): ...  # noqa: E704
        def delete(self, remote_dir, name, *, is_dir, recursive=False, cancel=None): ...  # noqa: E704
        def doctor(self):  # noqa: E704
            return []

    client = ops.SyncClient(BadListingProvider(), gconfig, _toolset(gconfig))
    with pytest.raises(WebSyncError) as caught:
        client.pull_tree(
            remote.RemoteEntry("目录", 0, is_dir=True),
            inbox,
        )
    assert caught.value.kind == KIND_VERIFY
    assert not (sandbox.root / "evil.txt").exists()
    assert not (inbox / "evil.txt").exists()
    assert not inbox.exists()


def test_gdrive_archive_rejects_control_char_member(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)
    archive_name = f"{PREFIX}-ctrl.tar"
    tar_path = _raw_tar(
        sandbox.root / "ctrl.tar",
        [(tarfile.TarInfo("bad\x01name.txt"), b"bad")],
    )
    (sandbox.remote / archive_name).write_bytes(tar_path.read_bytes())
    inbox = sandbox.root / "inbox"

    with pytest.raises(WebSyncError) as caught:
        ops.pull_named(gconfig, _toolset(gconfig), archive_name, inbox)

    assert caught.value.kind == KIND_VERIFY
    assert not (inbox / f"{PREFIX}-ctrl").exists()
    assert list(inbox.glob(".websync-extract-*")) == []
    if inbox.exists():
        assert list(inbox.iterdir()) == []


def test_safe_extract_tar_wraps_value_error_and_cleans_temp(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    tar_path = _raw_tar(
        sandbox.root / "ok.tar",
        [(tarfile.TarInfo("a.txt"), b"A")],
    )
    destination = sandbox.root / "out" / "target"

    def explode(member, root):
        raise ValueError(f"bad path: {member.name}")

    monkeypatch.setattr(archive_module, "_safe_member_path", explode)

    with pytest.raises(WebSyncError) as caught:
        archive_module.safe_extract_tar(tar_path, destination)

    assert caught.value.kind == KIND_VERIFY
    assert "解包失败" in caught.value.message
    assert not destination.exists()
    assert list(destination.parent.glob(".websync-extract-*")) == []


@pytest.mark.parametrize("bad", ["../escape", "a/b", "a\\b", "bad\x01"])
def test_gdrive_provider_rejects_unsafe_names_as_config_error(
    config, sandbox: Sandbox, bad: str
) -> None:
    gconfig = write_gdrive_config(sandbox)
    provider = ops.resolve_provider(gconfig)
    local = sandbox.db_dir / "system.db"
    local_out = sandbox.root / "out" / "x.part"

    with pytest.raises(WebSyncError) as caught:
        provider.create_dir("/", bad)
    assert caught.value.kind == KIND_CONFIG

    with pytest.raises(WebSyncError) as caught:
        provider.upload_file(local, "/", bad)
    assert caught.value.kind == KIND_CONFIG

    with pytest.raises(WebSyncError) as caught:
        provider.download_file("/", bad, local_out)
    assert caught.value.kind == KIND_CONFIG


@pytest.mark.parametrize("name", ["a[1].txt", "x*y?.txt"])
def test_gdrive_wildcard_filename_list_upload_download_roundtrip(
    config, sandbox: Sandbox, name: str
) -> None:
    gconfig = write_gdrive_config(sandbox)
    ops.create_remote_dir(gconfig, _toolset(gconfig), "目录[1]", "/")
    assert (sandbox.remote / "目录[1]").is_dir()
    (sandbox.remote / "[已有]1.txt").write_text("old", encoding="utf-8")
    assert "[已有]1.txt" in [
        entry.name for entry in ops.list_remote(gconfig, _toolset(gconfig))
    ]

    local = sandbox.db_dir / name
    local.write_text("通配符内容", encoding="utf-8")
    outcome = ops.push(
        gconfig,
        _toolset(gconfig),
        local,
        prefix=PREFIX,
        verify_attempts=1,
        verify_delay=0,
    )
    remote_name = f"{PREFIX}-{name}"

    assert outcome.name == remote_name
    assert (sandbox.remote / remote_name).read_text(encoding="utf-8") == "通配符内容"
    assert (sandbox.remote / f"{remote_name}.sha256").is_file()
    assert remote_name in [
        entry.name for entry in ops.list_remote(gconfig, _toolset(gconfig))
    ]

    inbox = sandbox.root / "inbox"
    outcomes = ops.pull_named(gconfig, _toolset(gconfig), remote_name, inbox)

    assert outcomes[0].sha256_verified is True
    assert outcomes[0].path.read_text(encoding="utf-8") == "通配符内容"


def test_build_tar_rejects_control_char_filename_and_cleans(sandbox: Sandbox) -> None:
    folder = sandbox.db_dir / "坏名"
    folder.mkdir()
    (folder / "bad\x01name.txt").write_text("x", encoding="utf-8")
    destination = sandbox.root / "out" / "bad.tar"

    with pytest.raises(WebSyncError) as caught:
        archive_module.build_tar(folder, destination)

    assert caught.value.kind == KIND_TRANSFER
    assert not destination.exists()
    assert not destination.with_name(destination.name + ".part").exists()


def test_build_tar_cleans_part_after_base_exception(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = sandbox.db_dir / "正常目录"
    folder.mkdir()
    (folder / "a.txt").write_text("x", encoding="utf-8")
    destination = sandbox.root / "out" / "ok.tar"
    part = destination.with_name(destination.name + ".part")

    class _InterruptingArchive:
        def __init__(self, path: str | Path) -> None:
            self.path = Path(path)

        def __enter__(self) -> None:
            self.path.write_bytes(b"partial")
            raise KeyboardInterrupt

        def __exit__(self, *args: object) -> bool:
            return False

    monkeypatch.setattr(
        archive_module.tarfile,
        "open",
        lambda path, *args, **kwargs: _InterruptingArchive(path),
    )

    with pytest.raises(KeyboardInterrupt):
        archive_module.build_tar(folder, destination)

    assert not destination.exists()
    assert not part.exists()


def test_build_tar_control_char_failure_removes_stale_part(sandbox: Sandbox) -> None:
    folder = sandbox.db_dir / "坏名"
    folder.mkdir()
    (folder / "bad\x01name.txt").write_text("x", encoding="utf-8")
    destination = sandbox.root / "out" / "bad.tar"
    part = destination.with_name(destination.name + ".part")
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(b"stale part")

    with pytest.raises(WebSyncError) as caught:
        archive_module.build_tar(folder, destination)

    assert caught.value.kind == KIND_TRANSFER
    assert not destination.exists()
    assert not part.exists()


def test_build_tar_missing_source_does_not_remove_existing_part(sandbox: Sandbox) -> None:
    destination = sandbox.root / "out" / "missing.tar"
    part = destination.with_name(destination.name + ".part")
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(b"keep me")

    with pytest.raises(WebSyncError) as caught:
        archive_module.build_tar(sandbox.db_dir / "absent", destination)

    assert caught.value.kind == KIND_TRANSFER
    assert part.read_bytes() == b"keep me"


def test_gdrive_archive_build_control_char_failure_cleans_staging(sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)
    folder = sandbox.db_dir / "坏目录"
    folder.mkdir()
    (folder / "bad\x01name.txt").write_text("x", encoding="utf-8")

    with pytest.raises(WebSyncError) as caught:
        ops.push_tree(
            gconfig,
            _toolset(gconfig),
            folder,
            prefix=PREFIX,
            verify_attempts=1,
            verify_delay=0,
        )

    assert caught.value.kind == KIND_TRANSFER
    assert list(sandbox.remote.iterdir()) == []
    if ops.staging_dir().is_dir():
        assert list(ops.staging_dir().glob("*")) == []


def test_gdrive_push_tree_archive_cleans_staged_part_after_interrupt(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    gconfig = write_gdrive_config(sandbox)
    folder = _make_tree(sandbox.db_dir)

    def interrupted_build_tar(source, destination, *, cancel=None):
        destination.with_name(destination.name + ".part").write_bytes(b"partial")
        raise KeyboardInterrupt

    monkeypatch.setattr(ops.archive_module, "build_tar", interrupted_build_tar)

    with pytest.raises(KeyboardInterrupt):
        ops.push_tree(
            gconfig,
            _toolset(gconfig),
            folder,
            prefix=PREFIX,
            verify_attempts=1,
            verify_delay=0,
        )

    leftovers = list(ops.staging_dir().glob("*")) if ops.staging_dir().is_dir() else []
    assert leftovers == []


def test_gdrive_push_tree_loop_cleans_staged_part_after_interrupt(
    sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    gconfig = write_gdrive_config(sandbox, archive_dirs=False)
    folder = sandbox.db_dir / "普通目录"
    folder.mkdir()
    (folder / "system.db").write_bytes((sandbox.db_dir / "system.db").read_bytes())

    def interrupted_export(sqlite3_bin, source, destination, cancel=None):
        destination.with_name(destination.name + ".part").write_bytes(b"partial")
        raise KeyboardInterrupt

    monkeypatch.setattr(ops.export, "export_snapshot", interrupted_export)

    with pytest.raises(KeyboardInterrupt):
        ops.push_tree(
            gconfig,
            _toolset(gconfig),
            folder,
            prefix=PREFIX,
            verify_attempts=1,
            verify_delay=0,
        )

    leftovers = list(ops.staging_dir().glob("*")) if ops.staging_dir().is_dir() else []
    assert leftovers == []


def test_gdrive_archive_wildcard_names_roundtrip(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)
    folder = sandbox.db_dir / "备份[1]"
    (folder / "子目录[2]").mkdir(parents=True)
    (folder / "a[1].txt").write_text("A", encoding="utf-8")
    (folder / "x*y?.txt").write_text("B", encoding="utf-8")
    (folder / "子目录[2]" / "q?.txt").write_text("C", encoding="utf-8")
    archive_name = f"{PREFIX}-备份[1].tar"

    outcomes = ops.push_tree(
        gconfig,
        _toolset(gconfig),
        folder,
        prefix=PREFIX,
        verify_attempts=1,
        verify_delay=0,
    )

    assert [outcome.name for outcome in outcomes] == [archive_name]
    assert outcomes[0].archived is True
    assert (sandbox.remote / archive_name).is_file()

    inbox = sandbox.root / "inbox"
    pulled = ops.pull_named(gconfig, _toolset(gconfig), archive_name, inbox)
    target = inbox / f"{PREFIX}-备份[1]"

    assert pulled[0].extracted is True
    assert pulled[0].path == target
    assert (target / "a[1].txt").read_text(encoding="utf-8") == "A"
    assert (target / "x*y?.txt").read_text(encoding="utf-8") == "B"
    assert (target / "子目录[2]" / "q?.txt").read_text(encoding="utf-8") == "C"


def test_gdrive_pull_named_without_sidecar_rejects_truncated_file(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Google Drive 同样：无旁文件时按真实 size 校验，截断判失败。"""
    gconfig = write_gdrive_config(sandbox)
    stored = sandbox.remote / f"{PREFIX}-novel.db"
    stored.write_bytes((sandbox.db_dir / "novel.db").read_bytes())
    assert not (sandbox.remote / f"{PREFIX}-novel.db.sha256").exists()
    monkeypatch.setenv("FAKE_RCLONE_TRUNCATE_DOWNLOAD", "10")
    inbox = sandbox.root / "inbox"

    with pytest.raises(WebSyncError) as caught:
        ops.pull_named(gconfig, _toolset(gconfig), f"{PREFIX}-novel.db", inbox)

    assert caught.value.kind == KIND_VERIFY
    assert "字节数" in caught.value.message
    assert not (inbox / f"{PREFIX}-novel.db").exists()
    assert list(inbox.glob("*.part")) == []
