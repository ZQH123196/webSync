"""ops 通过注入内存 RemoteProvider 适配器验证核心编排。"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from websync import ops, remote
from websync.config import Config
from websync.errors import KIND_CONFIG, KIND_VERIFY, WebSyncError
from websync.providers.base import Check, RemoteProvider

pytestmark = [pytest.mark.fast]

PREFIX = "20260101000000"
MAIN = f"{PREFIX}-system.db"


@dataclass
class MemoryProvider(RemoteProvider):
    """只实现 RemoteProvider 接口的内存适配器。"""

    root: Path
    name: str = "memory"
    label: str = "内存适配器"
    supports_archive: bool = False
    same_name_hint: str = "远端同名文件不会被覆盖，换一个时间戳前缀重来"
    _default_archive_dirs: bool = False
    transient_list_failures: int = 0
    calls: list[tuple] = field(default_factory=list)

    @property
    def default_archive_dirs(self) -> bool:
        return self._default_archive_dirs

    def _path(self, remote_dir: str, name: str) -> Path:
        relative = remote.join(remote_dir, name).strip("/")
        return self.root / relative if relative else self.root

    def list_entries(
        self,
        remote_dir: str,
        *,
        cancel=None,
        allow_missing: bool = False,
        include_sidecars: bool = False,
    ) -> list[remote.RemoteEntry]:
        self.calls.append(("list", remote_dir))
        # 同名预检（allow_missing）成功，随后核对阶段的 list 先失败几次。
        list_checks = sum(1 for call in self.calls if call[0] == "list")
        if (
            not allow_missing
            and list_checks > 1
            and self.transient_list_failures > 0
        ):
            self.transient_list_failures -= 1
            raise WebSyncError(KIND_VERIFY, "临时失败")
        relative = remote_dir.strip("/")
        directory = self.root / relative if relative else self.root
        if not directory.is_dir():
            if allow_missing:
                return []
            raise WebSyncError(KIND_VERIFY, f"读取远端目录失败：{remote_dir}")
        entries = [
            remote.RemoteEntry(
                name=entry.name,
                size=0 if entry.is_dir() else entry.stat().st_size,
                is_dir=entry.is_dir(),
                mtime=int(entry.stat().st_mtime),
            )
            for entry in directory.iterdir()
        ]
        return remote.sorted_entries(entries, include_sidecars=include_sidecars)

    def create_dir(self, remote_dir: str, name: str, *, cancel=None) -> None:
        self.calls.append(("create_dir", remote_dir, name))
        self._path(remote_dir, name).mkdir(parents=True, exist_ok=True)

    def upload_file(
        self,
        local: Path,
        remote_dir: str,
        name: str,
        *,
        on_progress=None,
        cancel=None,
    ) -> None:
        self.calls.append(("upload", remote_dir, name))
        target = self._path(remote_dir, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(local, target)

    def download_file(
        self,
        remote_dir: str,
        name: str,
        local_part: Path,
        *,
        on_progress=None,
        cancel=None,
    ) -> None:
        self.calls.append(("download", remote_dir, name))
        source = self._path(remote_dir, name)
        if not source.is_file():
            raise WebSyncError(KIND_VERIFY, f"远端不存在：{name}")
        shutil.copyfile(source, local_part)

    def delete(
        self,
        remote_dir: str,
        name: str,
        *,
        is_dir: bool,
        recursive: bool = False,
        cancel=None,
    ) -> None:
        self.calls.append(("delete", remote_dir, name, is_dir, recursive))
        target = self._path(remote_dir, name)
        if not target.exists():
            raise WebSyncError(KIND_VERIFY, f"远端不存在：{name}")
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()

    def doctor(self) -> list[Check]:
        return [Check("内存适配器", True, str(self.root))]


def _provider(sandbox, monkeypatch: pytest.MonkeyPatch, **kwargs) -> MemoryProvider:  # noqa: ANN001
    root = sandbox.root / "memory-remote"
    root.mkdir(exist_ok=True)
    monkeypatch.setenv("XDG_CACHE_HOME", str(sandbox.root / "cache"))
    return MemoryProvider(root=root, **kwargs)


def _client(config: Config, provider: MemoryProvider) -> ops.SyncClient:
    return ops.SyncClient(provider, config, ops.resolve_tools(config))


def _push(config: Config, provider: MemoryProvider, **kwargs):  # noqa: ANN001
    return _client(config, provider).push(
        config.db_dir / "system.db",
        prefix=kwargs.pop("prefix", PREFIX),
        verify_attempts=kwargs.pop("attempts", 1),
        verify_delay=0,
        **kwargs,
    )


def test_ops_retries_when_provider_list_is_transient(config, sandbox, monkeypatch) -> None:
    provider = _provider(sandbox, monkeypatch, transient_list_failures=2)

    outcome = _push(config, provider, attempts=4)

    assert outcome.name == MAIN
    assert provider.transient_list_failures == 0
    assert (provider.root / MAIN).is_file()
    assert "list" in [call[0] for call in provider.calls]


def test_ops_rejects_same_name_with_provider_hint(config, sandbox, monkeypatch) -> None:
    provider = _provider(sandbox, monkeypatch)
    (provider.root / MAIN).write_bytes(b"existing")

    with pytest.raises(WebSyncError) as caught:
        _push(config, provider)

    assert caught.value.kind == KIND_VERIFY
    assert list(caught.value.problems) == [provider.same_name_hint]
    assert (provider.root / MAIN).read_bytes() == b"existing"


def test_ops_uploads_sidecar_before_main_file(config, sandbox, monkeypatch) -> None:
    provider = _provider(sandbox, monkeypatch)

    outcome = _push(config, provider)

    uploads = [call for call in provider.calls if call[0] == "upload"]
    assert uploads[0][2] == f"{MAIN}.sha256"
    assert uploads[1][2] == MAIN
    assert outcome.size == (provider.root / MAIN).stat().st_size
    assert outcome.sha256 == ops.sha256_of(provider.root / MAIN)


def test_ops_verifies_bytes_with_provider_listing(config, sandbox, monkeypatch) -> None:
    provider = _provider(sandbox, monkeypatch)
    original_upload = provider.upload_file

    def truncating_upload(local, remote_dir, name, *, on_progress=None, cancel=None):  # noqa: ANN001
        original_upload(local, remote_dir, name, on_progress=on_progress, cancel=cancel)
        if not name.endswith(".sha256"):
            target = provider._path(remote_dir, name)
            target.write_bytes(target.read_bytes()[:10])

    provider.upload_file = truncating_upload  # type: ignore[method-assign]

    with pytest.raises(WebSyncError) as caught:
        _push(config, provider, attempts=2)

    assert caught.value.kind == KIND_VERIFY
    assert "字节数" in caught.value.message


def test_ops_delete_stats_only_once_and_passes_is_dir(config, sandbox, monkeypatch) -> None:
    provider = _provider(sandbox, monkeypatch)
    folder = provider.root / "旧目录"
    folder.mkdir()
    (folder / "a.txt").write_text("A", encoding="utf-8")
    client = _client(config, provider)

    with pytest.raises(WebSyncError) as caught:
        client.delete_remote("旧目录")
    assert caught.value.kind == KIND_CONFIG
    assert folder.is_dir()

    calls_before = len(provider.calls)
    client.delete_remote("旧目录", recursive=True)

    recent = provider.calls[calls_before:]
    assert [call[0] for call in recent].count("list") == 1
    delete_calls = [call for call in recent if call[0] == "delete"]
    assert delete_calls == [("delete", config.remote_dir, "旧目录", True, True)]
    assert not folder.exists()

    file = provider.root / "a.txt"
    file.write_text("A", encoding="utf-8")
    calls_before = len(provider.calls)
    client.delete_remote("a.txt")
    delete_calls = [call for call in provider.calls[calls_before:] if call[0] == "delete"]
    assert delete_calls == [("delete", config.remote_dir, "a.txt", False, False)]


def test_ops_push_tree_uses_provider_archive_default(config, sandbox, monkeypatch) -> None:
    provider = _provider(sandbox, monkeypatch, supports_archive=True, _default_archive_dirs=False)
    folder = sandbox.db_dir / "普通目录"
    folder.mkdir()
    (folder / "a.txt").write_text("A", encoding="utf-8")

    outcomes = _client(config, provider).push_tree(
        folder,
        prefix=PREFIX,
        verify_attempts=1,
        verify_delay=0,
    )

    assert [outcome.name for outcome in outcomes] == ["a.txt"]
    assert (provider.root / f"{PREFIX}-普通目录" / "a.txt").is_file()


def test_ops_push_tree_rejects_archive_when_provider_unsupported(
    config, sandbox, monkeypatch
) -> None:
    provider = _provider(sandbox, monkeypatch, supports_archive=False)
    folder = sandbox.db_dir / "备份"
    folder.mkdir()

    with pytest.raises(WebSyncError) as caught:
        _client(config, provider).push_tree(folder, prefix=PREFIX, archive=True)

    assert caught.value.kind == KIND_CONFIG
    assert "不支持目录归档" in caught.value.message


def test_ops_pull_with_memory_provider_verifies_sidecar(config, sandbox, monkeypatch) -> None:
    provider = _provider(sandbox, monkeypatch)
    local = sandbox.db_dir / "system.db"
    target = provider.root / MAIN
    shutil.copyfile(local, target)
    digest = ops.sha256_of(target)
    (provider.root / f"{MAIN}.sha256").write_text(f"{digest}  {MAIN}\n", encoding="utf-8")
    inbox = sandbox.root / "inbox"

    outcome = _client(config, provider).pull(
        remote.RemoteEntry(MAIN, target.stat().st_size),
        inbox,
    )

    assert outcome.sha256_verified is True
    assert outcome.path == inbox / MAIN
    assert ops.sha256_of(outcome.path) == digest
