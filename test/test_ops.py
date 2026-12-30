"""推库与拉库的完整行为。外部工具全部是 test/fakes 下的替身。"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from websync import ops, remote
from websync.providers.base import RemoteProvider
from websync.providers.quark import goquark_cookies, kuake_env
from websync.errors import KIND_CONFIG, KIND_TRANSFER, KIND_VERIFY, WebSyncError

from .conftest import Sandbox

pytestmark = [pytest.mark.fast]

PREFIX = "20260101000000"
MAIN = f"{PREFIX}-system.db"


def _toolset(config):  # noqa: ANN001 - 夹具返回类型在 conftest
    return ops.resolve_tools(config)


def _push(config, *, prefix: str = PREFIX, attempts: int = 1):  # noqa: ANN001
    return ops.push(
        config,
        _toolset(config),
        config.db_dir / "system.db",
        prefix=prefix,
        verify_attempts=attempts,
        verify_delay=0,
    )


# ---------------------------------------------------------------- push


def test_push_uploads_snapshot_and_sidecar(config, sandbox: Sandbox) -> None:
    outcome = _push(config)

    uploaded = sandbox.remote / MAIN
    sidecar = sandbox.remote / f"{MAIN}.sha256"

    assert uploaded.is_file()
    assert outcome.name == MAIN
    assert outcome.size == uploaded.stat().st_size
    assert sidecar.read_text(encoding="utf-8").split()[0] == outcome.sha256
    assert outcome.sha256 == ops.sha256_of(uploaded)


def test_push_uploads_any_file_without_snapshot(config, sandbox: Sandbox) -> None:
    """不是 SQLite 就原样上传。用户传什么就传什么。"""
    note = sandbox.db_dir / "报告 2026.txt"
    note.write_text("不是数据库", encoding="utf-8")

    outcome = ops.push(
        config,
        _toolset(config),
        note,
        prefix=PREFIX,
        verify_attempts=1,
        verify_delay=0,
    )

    uploaded = sandbox.remote / f"{PREFIX}-报告 2026.txt"
    assert outcome.name == f"{PREFIX}-报告 2026.txt"
    assert uploaded.read_bytes() == note.read_bytes()


def test_push_cleans_staging_after_success(config, sandbox: Sandbox) -> None:
    _push(config)

    leftovers = list(ops.staging_dir().glob("*")) if ops.staging_dir().is_dir() else []

    assert leftovers == []


def test_push_cleans_staged_part_after_interrupt(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupted_export(sqlite3_bin, source, destination, cancel=None):
        destination.with_name(destination.name + ".part").write_bytes(b"partial")
        destination.write_bytes(b"partial staging")
        raise KeyboardInterrupt

    monkeypatch.setattr(ops.export, "export_snapshot", interrupted_export)

    with pytest.raises(KeyboardInterrupt):
        _push(config)

    leftovers = list(ops.staging_dir().glob("*")) if ops.staging_dir().is_dir() else []
    assert leftovers == []


def test_push_cleans_staging_after_failure(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """失败也不能把 1.6 GB 的临时文件留在盘上。"""
    monkeypatch.setenv("FAKE_KUAKE_FAIL_UPLOAD", "1")

    with pytest.raises(WebSyncError):
        _push(config)

    leftovers = list(ops.staging_dir().glob("*")) if ops.staging_dir().is_dir() else []
    assert leftovers == []


def test_push_refuses_when_remote_already_has_same_name(config, sandbox: Sandbox) -> None:
    (sandbox.remote / MAIN).write_bytes(b"existing")

    with pytest.raises(WebSyncError) as caught:
        _push(config)

    assert caught.value.kind == KIND_VERIFY
    assert "同名" in caught.value.message


def test_push_treats_skipped_as_failure(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """kuake 遇同名返回 success:true + SKIPPED，退出码 0。只看退出码会把静默跳过当成功。"""
    monkeypatch.setenv("FAKE_KUAKE_MODE", "skipped")

    with pytest.raises(WebSyncError) as caught:
        _push(config)

    assert caught.value.kind == KIND_VERIFY
    assert "SKIPPED" in caught.value.message


def test_push_detects_remote_size_mismatch(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_KUAKE_TRUNCATE", "100")

    with pytest.raises(WebSyncError) as caught:
        _push(config)

    assert caught.value.kind == KIND_VERIFY
    assert "字节数" in caught.value.message


def test_push_reports_upload_failure(config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_KUAKE_FAIL_UPLOAD", "1")

    with pytest.raises(WebSyncError) as caught:
        _push(config)

    assert "上传" in caught.value.message


def test_push_fails_when_remote_never_lists_file(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_KUAKE_LIST_HIDES", MAIN)

    with pytest.raises(WebSyncError) as caught:
        _push(config, attempts=2)

    assert caught.value.kind == KIND_VERIFY


# ---------------------------------------------------------------- 远端列表


def test_list_snapshots_rejects_partial_listing(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """退出码非零时哪怕解析出条目也不能用：少一条会被当成「远端没有」。"""
    (sandbox.remote / MAIN).write_bytes(b"x")
    monkeypatch.setenv("FAKE_KUAKE_LIST_FAIL", "1")

    with pytest.raises(WebSyncError) as caught:
        ops.list_remote(config, _toolset(config))

    assert caught.value.kind == KIND_TRANSFER


def test_wait_for_remote_retries_transient_list_errors(config) -> None:
    """编排层只依赖 RemoteProvider 接口：注入内存适配器即可测重试。"""
    calls: list[int] = []

    class FlakyProvider(RemoteProvider):
        name = "in-memory"
        label = "内存适配器"

        def list_entries(self, remote_dir, *, cancel=None, allow_missing=False, include_sidecars=False):
            calls.append(1)
            if len(calls) < 3:
                raise WebSyncError(KIND_TRANSFER, "临时失败")
            return [remote.RemoteEntry(MAIN, 42)]

        def create_dir(self, remote_dir, name, *, cancel=None): ...  # noqa: E704
        def upload_file(self, local, remote_dir, name, *, on_progress=None, cancel=None): ...  # noqa: E704
        def download_file(self, remote_dir, name, local_part, *, on_progress=None, cancel=None): ...  # noqa: E704
        def delete(self, remote_dir, name, *, is_dir, recursive=False, cancel=None): ...  # noqa: E704
        def doctor(self):  # noqa: E704
            return []

    client = ops.SyncClient(FlakyProvider(), config, _toolset(config))

    size = client._wait_for_remote(
        MAIN,
        42,
        config.remote_dir,
        attempts=5,
        first_delay=0,
    )

    assert size == 42
    assert len(calls) == 3


# ---------------------------------------------------------------- pull


def _seed_remote(sandbox: Sandbox, name: str) -> Path:
    target = sandbox.remote / name
    shutil.copyfile(sandbox.db_dir / "system.db", target)
    return target


def test_pull_verifies_sha256(config, sandbox: Sandbox) -> None:
    stored = _seed_remote(sandbox, MAIN)
    digest = ops.sha256_of(stored)
    (sandbox.remote / f"{MAIN}.sha256").write_text(f"{digest}  {MAIN}\n", encoding="utf-8")
    target = remote.RemoteEntry(MAIN, stored.stat().st_size)

    outcome = ops.pull(config, _toolset(config), target, sandbox.root / "inbox")

    assert outcome.sha256_verified is True
    assert outcome.path.is_file()
    assert ops.sha256_of(outcome.path) == digest
    assert not outcome.path.with_name(outcome.path.name + ".part").exists()


def test_pull_without_sidecar_falls_back_to_size_check(config, sandbox: Sandbox) -> None:
    stored = _seed_remote(sandbox, MAIN)
    target = remote.RemoteEntry(MAIN, stored.stat().st_size)

    outcome = ops.pull(config, _toolset(config), target, sandbox.root / "inbox")

    assert outcome.sha256_verified is False
    assert outcome.size == stored.stat().st_size


def test_pull_rejects_when_ok_line_missing(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """goquark 失败时退出码仍是 0，只能认 OK 行。"""
    stored = _seed_remote(sandbox, MAIN)
    target = remote.RemoteEntry(MAIN, stored.stat().st_size)
    monkeypatch.setenv("FAKE_GOQUARK_NO_OK", "1")

    with pytest.raises(WebSyncError) as caught:
        ops.pull(config, _toolset(config), target, sandbox.root / "inbox")

    assert "下载失败" in caught.value.message


def test_pull_removes_part_file_on_failure(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored = _seed_remote(sandbox, MAIN)
    target = remote.RemoteEntry(MAIN, stored.stat().st_size)
    monkeypatch.setenv("FAKE_GOQUARK_TRUNCATE", "1")
    inbox = sandbox.root / "inbox"

    with pytest.raises(WebSyncError):
        ops.pull(config, _toolset(config), target, inbox)

    assert list(inbox.glob("*.part")) == []
    assert list(inbox.iterdir()) == []


def test_pull_rejects_truncated_file(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored = _seed_remote(sandbox, MAIN)
    target = remote.RemoteEntry(MAIN, stored.stat().st_size)
    monkeypatch.setenv("FAKE_GOQUARK_TRUNCATE", "1")

    with pytest.raises(WebSyncError) as caught:
        ops.pull(config, _toolset(config), target, sandbox.root / "inbox")

    assert caught.value.kind == KIND_VERIFY


def test_pull_rejects_sha256_mismatch(config, sandbox: Sandbox) -> None:
    stored = _seed_remote(sandbox, MAIN)
    (sandbox.remote / f"{MAIN}.sha256").write_text("deadbeef  x\n", encoding="utf-8")
    target = remote.RemoteEntry(MAIN, stored.stat().st_size)

    with pytest.raises(WebSyncError) as caught:
        ops.pull(config, _toolset(config), target, sandbox.root / "inbox")

    assert "sha256" in caught.value.message


# ---------------------------------------------------------------- 凭证与体检


def test_goquark_cookies_ignores_half_pair(config, sandbox: Sandbox) -> None:
    config.goquark_config.write_text(
        '{"session": {"cookies": {"__pus": "only-pus"}}}', encoding="utf-8"
    )

    assert goquark_cookies(config) == {}


def test_goquark_cookies_survives_broken_shape(config, sandbox: Sandbox) -> None:
    config.goquark_config.write_text('{"session": "不是对象"}', encoding="utf-8")

    assert goquark_cookies(config) == {}


def test_kuake_env_refuses_without_credentials(config, sandbox: Sandbox) -> None:
    """登录态在用户主目录，换机器最容易漏。缺了就报出缺哪个文件。"""
    config.goquark_config.unlink()

    with pytest.raises(WebSyncError) as caught:
        kuake_env(config)

    assert caught.value.kind == KIND_CONFIG
    assert str(config.goquark_config) in " ".join(caught.value.problems)


def test_doctor_passes_in_sandbox(config) -> None:
    checks = ops.doctor(config, _toolset(config))

    failed = [check for check in checks if not check.ok]
    assert failed == []


def test_doctor_flags_missing_kuake(config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = sandbox.root / "empty-bin"
    empty.mkdir(exist_ok=True)
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.setenv("HOME", str(sandbox.home))

    checks = ops.doctor(config)

    kuake = next(check for check in checks if check.name == "kuake")
    assert kuake.ok is False
    # 远端目录这一项也不能假装通过
    remote_check = next(check for check in checks if check.name == "远端目录")
    assert remote_check.ok is False


# ---------------------------------------------------------------- 目录


def test_push_tree_keeps_relative_structure(config, sandbox: Sandbox) -> None:
    folder = sandbox.db_dir / "备份"
    (folder / "子目录").mkdir(parents=True)
    (folder / "a.txt").write_text("A", encoding="utf-8")
    (folder / "子目录" / "b.txt").write_text("B", encoding="utf-8")

    outcomes = ops.push_tree(
        config, _toolset(config), folder, prefix=PREFIX, verify_attempts=1, verify_delay=0
    )

    root = sandbox.remote / f"{PREFIX}-备份"
    assert (root / "a.txt").read_text(encoding="utf-8") == "A"
    assert (root / "子目录" / "b.txt").read_text(encoding="utf-8") == "B"
    assert len(outcomes) == 2


def test_push_tree_merge_uploads_into_exact_target_and_replaces_files(config, sandbox: Sandbox) -> None:
    folder = sandbox.db_dir / "run"
    (folder / "01_audio" / "nested").mkdir(parents=True)
    (folder / "01_audio" / "a.opus").write_text("A1", encoding="utf-8")
    (folder / "01_audio" / "nested" / "b.txt").write_text("B", encoding="utf-8")
    (folder / "provenance.json").write_text('{"v":1}', encoding="utf-8")
    target = "/我的项目/book/zh-Hans/tts-single/prod-20261226_run1"
    (sandbox.remote / target.lstrip("/") / "02_video").mkdir(parents=True)
    (sandbox.remote / target.lstrip("/") / "02_video" / "existing.mp4").write_bytes(b"old")

    outcomes = ops.push_tree(
        config,
        _toolset(config),
        folder,
        target,
        merge=True,
        verify_attempts=1,
        verify_delay=0,
    )

    root = sandbox.remote / target.lstrip("/")
    assert not (sandbox.remote / f"{PREFIX}-run").exists()
    assert (root / "01_audio" / "a.opus").read_text(encoding="utf-8") == "A1"
    assert (root / "01_audio" / "nested" / "b.txt").read_text(encoding="utf-8") == "B"
    assert (root / "provenance.json").read_text(encoding="utf-8") == '{"v":1}'
    assert (root / "02_video" / "existing.mp4").read_bytes() == b"old"
    assert {outcome.name for outcome in outcomes} == {
        "01_audio/a.opus", "01_audio/nested/b.txt", "provenance.json",
    }

    # 第二次合并只带新包与更新后的 provenance：旧音频保留，同名文件替换。
    folder2 = sandbox.db_dir / "run2"
    (folder2 / "02_video").mkdir(parents=True)
    (folder2 / "02_video" / "final.mp4").write_bytes(b"video")
    (folder2 / "provenance.json").write_text('{"v":2,"packages":["audio","video"]}', encoding="utf-8")
    ops.push_tree(
        config,
        _toolset(config),
        folder2,
        target,
        merge=True,
        verify_attempts=1,
        verify_delay=0,
    )

    assert (root / "01_audio" / "a.opus").read_text(encoding="utf-8") == "A1"
    assert (root / "02_video" / "final.mp4").read_bytes() == b"video"
    assert (root / "provenance.json").read_text(encoding="utf-8") == '{"v":2,"packages":["audio","video"]}'
    assert (root / "provenance.json.sha256").is_file()


def test_push_tree_merge_retry_is_idempotent(config, sandbox: Sandbox) -> None:
    folder = sandbox.db_dir / "run"
    folder.mkdir()
    (folder / "a.txt").write_text("same", encoding="utf-8")
    target = "/项目/book/zh-Hans/tts-single/run1"

    for _ in range(2):
        ops.push_tree(
            config,
            _toolset(config),
            folder,
            target,
            merge=True,
            verify_attempts=1,
            verify_delay=0,
        )

    root = sandbox.remote / target.lstrip("/")
    files = sorted(path.name for path in root.iterdir())
    assert files == ["a.txt", "a.txt.sha256"]
    assert (root / "a.txt").read_text(encoding="utf-8") == "same"


def test_push_tree_merge_rejects_archive_and_prefix(config, sandbox: Sandbox) -> None:
    folder = sandbox.db_dir / "run"
    folder.mkdir()
    (folder / "a.txt").write_text("A", encoding="utf-8")

    with pytest.raises(WebSyncError) as caught:
        ops.push_tree(config, _toolset(config), folder, "/项目/run", merge=True, archive=True)
    assert caught.value.kind == KIND_CONFIG

    with pytest.raises(WebSyncError) as caught:
        ops.push_tree(config, _toolset(config), folder, "/项目/run", merge=True, prefix=PREFIX)
    assert caught.value.kind == KIND_CONFIG


def test_pull_tree_rebuilds_directories(config, sandbox: Sandbox) -> None:
    remote_root = sandbox.remote / "旧备份"
    (remote_root / "子目录").mkdir(parents=True)
    (remote_root / "a.txt").write_text("A", encoding="utf-8")
    (remote_root / "子目录" / "b.txt").write_text("B", encoding="utf-8")
    destination = sandbox.root / "inbox"

    outcomes = ops.pull_tree(
        config, _toolset(config), remote.RemoteEntry("旧备份", 0, is_dir=True), destination
    )

    assert (destination / "旧备份" / "a.txt").read_text(encoding="utf-8") == "A"
    assert (destination / "旧备份" / "子目录" / "b.txt").read_text(encoding="utf-8") == "B"
    assert len(outcomes) == 2


def test_push_logs_that_sqlite_files_are_snapshotted(config, sandbox: Sandbox) -> None:
    """日志里要写明「导出快照」，用户才知道没有另跑导出命令。"""
    steps: list[str] = []

    ops.push(
        config,
        _toolset(config),
        config.db_dir / "system.db",
        prefix=PREFIX,
        on_step=steps.append,
        verify_attempts=1,
        verify_delay=0,
    )

    assert any("SQLite" in line and "快照" in line for line in steps)
    assert any("完整性检查" in line for line in steps)


def test_push_logs_plain_upload_for_other_files(config, sandbox: Sandbox) -> None:
    note = sandbox.db_dir / "报告 2026.txt"
    note.write_text("不是数据库", encoding="utf-8")
    steps: list[str] = []

    ops.push(
        config,
        _toolset(config),
        note,
        prefix=PREFIX,
        on_step=steps.append,
        verify_attempts=1,
        verify_delay=0,
    )

    assert any("不做快照" in line for line in steps)


def test_push_rejects_empty_prefix_as_config_error(config, sandbox: Sandbox) -> None:
    with pytest.raises(WebSyncError) as caught:
        ops.push(
            config,
            _toolset(config),
            config.db_dir / "system.db",
            prefix="",
            verify_attempts=1,
            verify_delay=0,
        )

    assert caught.value.kind == KIND_CONFIG


def test_push_tree_rejects_empty_prefix_as_config_error(config, sandbox: Sandbox) -> None:
    folder = sandbox.db_dir / "目录"
    folder.mkdir()
    (folder / "a.txt").write_text("A", encoding="utf-8")

    with pytest.raises(WebSyncError) as caught:
        ops.push_tree(
            config,
            _toolset(config),
            folder,
            prefix="",
            verify_attempts=1,
            verify_delay=0,
        )

    assert caught.value.kind == KIND_CONFIG


def test_delete_remote_directory_requires_recursive_as_config_error(
    config, sandbox: Sandbox
) -> None:
    folder = sandbox.remote / "旧目录"
    folder.mkdir()
    (folder / "a.txt").write_text("A", encoding="utf-8")

    with pytest.raises(WebSyncError) as caught:
        ops.delete_remote(config, _toolset(config), "旧目录")

    assert caught.value.kind == KIND_CONFIG
    assert folder.is_dir()


@pytest.mark.parametrize("bad", ["../escape", "a/b", "a\\b", "bad\x01"])
def test_quark_provider_rejects_unsafe_names_as_config_error(
    config, sandbox: Sandbox, bad: str
) -> None:
    provider = ops.resolve_provider(config)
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
def test_quark_wildcard_filename_list_upload_download_roundtrip(
    config, sandbox: Sandbox, name: str
) -> None:
    ops.create_remote_dir(config, _toolset(config), "目录[1]", "/")
    assert (sandbox.remote / "目录[1]").is_dir()
    local = sandbox.db_dir / name
    local.write_text("通配符内容", encoding="utf-8")

    outcome = ops.push(
        config,
        _toolset(config),
        local,
        prefix=PREFIX,
        verify_attempts=1,
        verify_delay=0,
    )
    remote_name = f"{PREFIX}-{name}"

    assert outcome.name == remote_name
    assert (sandbox.remote / remote_name).read_text(encoding="utf-8") == "通配符内容"
    assert (sandbox.remote / f"{remote_name}.sha256").is_file()
    entries = ops.list_remote(config, _toolset(config))
    assert remote_name in [entry.name for entry in entries]

    inbox = sandbox.root / "inbox"
    outcomes = ops.pull_named(config, _toolset(config), remote_name, inbox)

    assert outcomes[0].sha256_verified is True
    assert outcomes[0].path.read_text(encoding="utf-8") == "通配符内容"


def test_pull_named_without_sidecar_still_verifies_size(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """没有 .sha256 旁文件时，仍按远端真实 size 校验字节数；截断必须失败。"""
    stored = _seed_remote(sandbox, MAIN)
    assert not (sandbox.remote / f"{MAIN}.sha256").exists()
    monkeypatch.setenv("FAKE_GOQUARK_TRUNCATE", "1")
    inbox = sandbox.root / "inbox"

    with pytest.raises(WebSyncError) as caught:
        ops.pull_named(config, _toolset(config), MAIN, inbox)

    assert caught.value.kind == KIND_VERIFY
    assert "字节数" in caught.value.message
    assert list(inbox.glob("*.part")) == []
    assert not (inbox / MAIN).exists()
    assert stored.stat().st_size > 100


def test_pull_named_without_sidecar_accepts_matching_size(
    config, sandbox: Sandbox
) -> None:
    stored = _seed_remote(sandbox, MAIN)
    assert not (sandbox.remote / f"{MAIN}.sha256").exists()
    inbox = sandbox.root / "inbox"

    outcomes = ops.pull_named(config, _toolset(config), MAIN, inbox)

    assert len(outcomes) == 1
    assert outcomes[0].sha256_verified is False
    assert outcomes[0].size == stored.stat().st_size
    assert outcomes[0].path == inbox / MAIN


def test_pull_named_directory_walks_pull_tree(config, sandbox: Sandbox) -> None:
    remote_root = sandbox.remote / "旧备份"
    (remote_root / "子目录").mkdir(parents=True)
    (remote_root / "a.txt").write_text("A", encoding="utf-8")
    (remote_root / "子目录" / "b.txt").write_text("B", encoding="utf-8")
    inbox = sandbox.root / "inbox"

    outcomes = ops.pull_named(config, _toolset(config), "旧备份", inbox)

    assert len(outcomes) == 2
    assert (inbox / "旧备份" / "a.txt").read_text(encoding="utf-8") == "A"
    assert (inbox / "旧备份" / "子目录" / "b.txt").read_text(encoding="utf-8") == "B"


def test_quark_archive_flag_roundtrip_and_default_false(config, sandbox: Sandbox) -> None:
    folder = sandbox.db_dir / "备份"
    (folder / "子目录").mkdir(parents=True)
    (folder / "a.txt").write_text("A", encoding="utf-8")
    (folder / "子目录" / "b.txt").write_text("B", encoding="utf-8")
    toolset = _toolset(config)

    per_file = ops.push_tree(
        config, toolset, folder, prefix=PREFIX, verify_attempts=1, verify_delay=0
    )
    assert all(outcome.archived is False for outcome in per_file)
    assert not (sandbox.remote / f"{PREFIX}-备份.tar").exists()
    assert (sandbox.remote / f"{PREFIX}-备份" / "a.txt").is_file()

    archive_prefix = "20260101000001"
    archived = ops.push_tree(
        config,
        toolset,
        folder,
        prefix=archive_prefix,
        archive=True,
        verify_attempts=1,
        verify_delay=0,
    )
    archive_name = f"{archive_prefix}-备份.tar"
    assert [outcome.name for outcome in archived] == [archive_name]
    assert archived[0].archived is True
    assert (sandbox.remote / archive_name).is_file()
    assert (sandbox.remote / f"{archive_name}.sha256").is_file()

    inbox = sandbox.root / "archive-inbox"
    pulled = ops.pull_named(config, toolset, archive_name, inbox)
    assert pulled[0].extracted is True
    assert pulled[0].sha256_verified is True
    assert (pulled[0].path / "a.txt").read_text(encoding="utf-8") == "A"
    assert (pulled[0].path / "子目录" / "b.txt").read_text(encoding="utf-8") == "B"


def test_quark_archive_dirs_config_enables_archive_by_default(
    config, sandbox: Sandbox
) -> None:
    from websync import config as config_module

    config.path.write_text(
        config.path.read_text(encoding="utf-8")
        + "\n[providers.quark]\narchive_dirs = true\n",
        encoding="utf-8",
    )
    loaded = config_module.load(config.path)
    folder = sandbox.db_dir / "备份"
    folder.mkdir()
    (folder / "a.txt").write_text("A", encoding="utf-8")

    outcomes = ops.push_tree(
        loaded,
        _toolset(loaded),
        folder,
        prefix=PREFIX,
        verify_attempts=1,
        verify_delay=0,
    )

    assert [outcome.name for outcome in outcomes] == [f"{PREFIX}-备份.tar"]
    assert outcomes[0].archived is True

    overridden = ops.push_tree(
        loaded,
        _toolset(loaded),
        folder,
        prefix="20260101000002",
        archive=False,
        verify_attempts=1,
        verify_delay=0,
    )
    assert all(outcome.archived is False for outcome in overridden)
    assert (sandbox.remote / "20260101000002-备份" / "a.txt").is_file()


def test_delete_remote_file_removes_matching_sidecar_only(
    config, sandbox: Sandbox
) -> None:
    target = sandbox.remote / MAIN
    sidecar = sandbox.remote / f"{MAIN}.sha256"
    other = sandbox.remote / "20260101000000-other.db"
    other_sidecar = sandbox.remote / f"{other.name}.sha256"
    target.write_text("main", encoding="utf-8")
    sidecar.write_text("digest  x\n", encoding="utf-8")
    other.write_text("other", encoding="utf-8")
    other_sidecar.write_text("digest  y\n", encoding="utf-8")

    deleted = ops.delete_remote(config, _toolset(config), MAIN)

    assert deleted is True
    assert not target.exists()
    assert not sidecar.exists()
    assert other.is_file()
    assert other_sidecar.is_file()


def test_delete_remote_keep_sidecar_preserves_matching_sidecar(
    config, sandbox: Sandbox
) -> None:
    (sandbox.remote / "a.txt").write_text("A", encoding="utf-8")
    sidecar = sandbox.remote / "a.txt.sha256"
    sidecar.write_text("digest  x\n", encoding="utf-8")

    deleted = ops.delete_remote(
        config, _toolset(config), "a.txt", keep_sidecar=True
    )

    assert deleted is False
    assert not (sandbox.remote / "a.txt").exists()
    assert sidecar.is_file()


def test_delete_remote_sha256_target_does_not_cascade(config, sandbox: Sandbox) -> None:
    target = sandbox.remote / f"{MAIN}.sha256"
    nested = sandbox.remote / f"{MAIN}.sha256.sha256"
    target.write_text("digest  x\n", encoding="utf-8")
    nested.write_text("nested\n", encoding="utf-8")

    deleted = ops.delete_remote(config, _toolset(config), target.name)

    assert deleted is False
    assert not target.exists()
    assert nested.is_file()


def test_delete_remote_directory_does_not_clean_parent_sidecar(
    config, sandbox: Sandbox
) -> None:
    folder = sandbox.remote / "旧备份"
    folder.mkdir()
    (folder / "a.txt").write_text("A", encoding="utf-8")
    sidecar = sandbox.remote / "旧备份.sha256"
    sidecar.write_text("digest  x\n", encoding="utf-8")

    deleted = ops.delete_remote(
        config, _toolset(config), "旧备份", recursive=True
    )

    assert deleted is False
    assert not folder.exists()
    assert sidecar.is_file()
