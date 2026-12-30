"""业务流程：体检、推库、拉库、查询与删除。

TUI 与 CLI 都只调本模块。渲染层不碰子进程、不碰文件。
核心编排由 :class:`SyncClient` 以 :class:`~websync.providers.base.RemoteProvider`
为一等依赖完成；顶层 ``ops.*`` 函数保留为薄兼容入口，按配置解析 Provider 后
委托给 ``SyncClient``。业务层按配置的 Provider 分派到 :mod:`websync.providers`，
所有外部命令都经 :mod:`websync.transfer`，命令日志因此只有一处。
"""

from __future__ import annotations

import hashlib
import shutil
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import archive as archive_module
from . import export, remote, tools
from .config import Config
from .errors import (
    KIND_CONFIG,
    KIND_TRANSFER,
    KIND_VERIFY,
    Cancelled,
    WebSyncError,
)
from .naming import SHA256_SUFFIX, human_size, make_prefix, snapshot_name
from .paths import cache_root, staging_dir
from .safety import validate_logical_dir
from .providers import (
    SCOPE_ALL,
    SCOPE_PULL,
    SCOPE_PUSH,
    Check,
    RemoteProvider,
    build_provider,
)
from .tools import GOQUARK, KUAKE, RCLONE, SQLITE3, Toolset
from .transfer import CancelToken, Progress

__all__ = [
    "PROGRESS_CALLBACK",
    "STEP_CALLBACK",
    "PullOutcome",
    "PushOutcome",
    "SyncClient",
    "create_remote_dir",
    "delete_remote",
    "doctor",
    "list_remote",
    "pull",
    "pull_named",
    "pull_tree",
    "push",
    "push_tree",
    "resolve_provider",
    "resolve_tools",
    "sha256_of",
    "stat_remote",
    "staging_free",
]

PROGRESS_CALLBACK = Callable[[Progress], None] | None
STEP_CALLBACK = Callable[[str], None] | None

VERIFY_ATTEMPTS = 8
VERIFY_FIRST_DELAY = 1.0
VERIFY_MAX_DELAY = 16.0


@dataclass(frozen=True)
class PushOutcome:
    name: str
    size: int
    sha256: str
    archived: bool = False


@dataclass(frozen=True)
class PullOutcome:
    name: str
    path: Path
    size: int
    sha256_verified: bool
    extracted: bool = False


def resolve_tools(config: Config) -> Toolset:
    return Toolset(
        kuake=tools.detect(KUAKE, config.kuake_bin),
        goquark=tools.detect(GOQUARK, config.goquark_bin),
        sqlite3=tools.detect(SQLITE3, config.sqlite3_bin),
        rclone=tools.detect(RCLONE, config.gdrive.rclone_bin),
    )


def resolve_provider(config: Config, toolset: Toolset | None = None) -> RemoteProvider:
    return build_provider(config, toolset or resolve_tools(config))


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------- 暂存与本地辅助


def _stage(source: Path, token: str) -> Path:
    """把要传的东西准备到暂存目录。

    SQLite 库走 ``.backup`` 拿一致快照；其他文件原样复制。
    暂存名与远端名解耦：文件名里可能有空格或引号，
    而 sqlite3 的 ``.backup`` 是命令行参数，夹带这些字符会直接失败。
    """
    staged = staging_dir() / f"{token}.upload"
    try:
        staged.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise WebSyncError(
            KIND_TRANSFER,
            f"暂存目录不可写：{staged.parent}",
            problems=[str(exc), "可用 XDG_CACHE_HOME 指到可写位置"],
        ) from exc
    return staged


def _cleanup_staged(staged: Path) -> None:
    """删除暂存主文件及其 .part 半成品；成功、失败或中断都调用。"""
    staged.unlink(missing_ok=True)
    staged.with_name(staged.name + ".part").unlink(missing_ok=True)


def _snapshot_name(prefix: str, filename: str) -> str:
    try:
        return snapshot_name(prefix, filename)
    except ValueError as exc:
        raise WebSyncError(KIND_CONFIG, str(exc)) from exc


def _writable(path: Path) -> tuple[bool, str]:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".websync-write-probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        return False, f"{path}：{exc}"
    return True, str(path)


def staging_free() -> int:
    """暂存盘的可用字节数。

    暂存目录可能还没建，那就按最近的已存在上级目录算。不在这里建目录：
    用户可能只是打开确认框看一眼就取消。
    """
    path = staging_dir()
    while not path.exists() and path.parent != path:
        path = path.parent
    return shutil.disk_usage(path).free


class SyncClient:
    """面向 :class:`RemoteProvider` 接口的同步编排。

    ``provider``、``config``、``toolset`` 在构造时固定，后续所有操作都使用同一
    个 Provider 实例。测试可直接注入内存 Provider 适配器，无需拉起外部子进程。
    """

    def __init__(self, provider: RemoteProvider, config: Config, toolset: Toolset) -> None:
        self.provider = provider
        self.config = config
        self.toolset = toolset

    # ------------------------------------------------------------ 远端查询与操作

    def list_remote(
        self,
        remote_dir: str | None = None,
        cancel: CancelToken | None = None,
    ) -> list[remote.RemoteEntry]:
        """读远端一个目录。目录在前，文件按时间倒序。"""
        target = remote_dir or self.config.remote_dir
        return self.provider.list_entries(target, cancel=cancel)

    def create_remote_dir(
        self,
        name: str,
        remote_dir: str,
        cancel: CancelToken | None = None,
    ) -> None:
        """在远端建一个目录。"""
        self.provider.create_dir(remote_dir, name, cancel=cancel)

    def stat_remote(
        self,
        name: str,
        remote_dir: str | None = None,
        cancel: CancelToken | None = None,
    ) -> remote.RemoteEntry | None:
        try:
            remote.validate_entry_name(name)
        except ValueError as exc:
            raise WebSyncError(KIND_CONFIG, str(exc)) from exc
        return self.provider.stat(
            remote_dir or self.config.remote_dir, name, cancel=cancel
        )

    def delete_remote(
        self,
        name: str,
        remote_dir: str | None = None,
        *,
        recursive: bool = False,
        keep_sidecar: bool = False,
        cancel: CancelToken | None = None,
    ) -> bool:
        """删除远端单个目标，返回是否连带删除了同名 ``.sha256`` 旁文件。

        显式删除非 ``.sha256`` 普通文件成功后，默认清理精确同名的
        ``<name>.sha256`` 旁文件；``keep_sidecar=True`` 可保留。目录与
        ``.sha256`` 自身不触发旁文件清理，也不触碰其他旧备份。
        """
        try:
            remote.validate_delete_name(name)
        except ValueError as exc:
            raise WebSyncError(KIND_CONFIG, str(exc)) from exc
        target_dir = remote_dir or self.config.remote_dir
        entries = self.provider.list_entries(
            target_dir,
            cancel=cancel,
            allow_missing=True,
            include_sidecars=True,
        )
        entry = remote.find(entries, name)
        if entry is None:
            raise WebSyncError(KIND_TRANSFER, f"远端不存在：{name}")
        if entry.is_dir and not recursive:
            raise WebSyncError(
                KIND_CONFIG,
                f"目标是目录，需要 --recursive：{name}",
                problems=[f"确认要删除整个目录后再加 --recursive：{name}"],
            )
        self.provider.delete(
            target_dir,
            name,
            is_dir=entry.is_dir,
            recursive=recursive,
            cancel=cancel,
        )
        sidecar_deleted = False
        if (
            not keep_sidecar
            and not entry.is_dir
            and not name.endswith(SHA256_SUFFIX)
        ):
            sidecar_name = f"{name}{SHA256_SUFFIX}"
            sidecar = remote.find(entries, sidecar_name)
            if sidecar is not None and not sidecar.is_dir:
                self.provider.delete(
                    target_dir,
                    sidecar_name,
                    is_dir=False,
                    recursive=False,
                    cancel=cancel,
                )
                sidecar_deleted = True
        return sidecar_deleted

    def _wait_for_remote(
        self,
        name: str,
        expected: int,
        remote_dir: str,
        *,
        attempts: int = VERIFY_ATTEMPTS,
        first_delay: float = VERIFY_FIRST_DELAY,
        on_step: STEP_CALLBACK = None,
        cancel: CancelToken | None = None,
    ) -> int:
        """上传后立刻 list 可能看不到新文件，必须退避重试。

        1.6 GB 上传后索引可能滞后几十秒，所以退避到一分钟量级，
        并把 list 自身的瞬时失败也算作「还没看到」。
        """
        last = -1
        delay = first_delay
        problems: list[str] = []
        for attempt in range(1, attempts + 1):
            if cancel is not None and cancel.cancelled:
                raise Cancelled()
            try:
                files = self.provider.list_entries(
                    remote_dir, cancel=cancel, include_sidecars=True
                )
            except Cancelled:
                raise
            except WebSyncError as exc:
                problems = [exc.message, *exc.problems]
            else:
                found = remote.find(files, name)
                if found is not None:
                    last = found.size
                    if found.size == expected:
                        return found.size
                if on_step:
                    on_step(f"远端还没看到 {name}（第 {attempt} 次），稍后重试")
            if attempt < attempts:
                time.sleep(delay)
                delay = min(delay * 2, VERIFY_MAX_DELAY)
        raise WebSyncError(
            KIND_VERIFY,
            f"远端字节数与本地不一致：{name}",
            problems=[
                f"本地 {expected} B，远端 {last if last >= 0 else '缺文件'} B",
                *problems,
            ],
        )

    # ------------------------------------------------------------ 上传

    def _stage_file(
        self,
        source: Path,
        display: str,
        *,
        on_step: STEP_CALLBACK = None,
        cancel: CancelToken | None = None,
        announce_plain: bool = True,
    ) -> Path:
        """准备单个待传文件到暂存区。SQLite 走快照，其他原样复制。

        ``display`` 是日志里展示的名字（``push`` 用文件名，``push_tree``
        用相对路径）。准备失败时自行清理暂存文件。
        ``announce_plain`` 保留 ``push_tree`` 非 SQLite 文件的原有日志行为。
        """
        staged = _stage(source, uuid.uuid4().hex)
        try:
            if on_step:
                on_step(f"准备 {display}")
            if export.is_sqlite(source):
                if on_step:
                    on_step(f"{display} 是 SQLite 库：导出快照后上传，源库可继续读写")
                sqlite3 = self.toolset.require(SQLITE3)
                export.export_snapshot(sqlite3.path, source, staged, cancel=cancel)
                if on_step:
                    on_step(f"快照通过完整性检查：{human_size(staged.stat().st_size)}")
            else:
                if on_step and announce_plain:
                    on_step(f"{display} 不是 SQLite：原样上传，不做快照")
                shutil.copyfile(source, staged)
        except BaseException:
            _cleanup_staged(staged)
            raise
        return staged

    def _upload_staged(
        self,
        staged: Path,
        remote_dir: str,
        name: str,
        *,
        on_progress: PROGRESS_CALLBACK = None,
        on_step: STEP_CALLBACK = None,
        cancel: CancelToken | None = None,
        verify_attempts: int = VERIFY_ATTEMPTS,
        verify_delay: float = VERIFY_FIRST_DELAY,
        archived: bool = False,
        replace: bool = False,
    ) -> PushOutcome:
        """把一个准备好的文件传到远端：先传 sha256 旁文件，再传主文件，最后核对字节数。

        ``replace=True`` 时先删除同名主文件与旁文件再上传（只用于 ``push_tree`` 的合并模式）。
        """
        provider = self.provider
        sidecar_name = f"{name}{SHA256_SUFFIX}"

        if on_step:
            on_step(f"检查远端是否已有 {name}")
        entries = provider.list_entries(
            remote_dir,
            cancel=cancel,
            allow_missing=True,
            include_sidecars=True,
        )
        existing = remote.find(entries, name)
        existing_sidecar = remote.find(entries, sidecar_name)
        if existing is not None and not replace:
            raise WebSyncError(
                KIND_VERIFY,
                f"远端已有同名文件：{name}",
                problems=[provider.same_name_hint],
            )
        if replace:
            if existing is not None:
                if existing.is_dir:
                    raise WebSyncError(
                        KIND_TRANSFER,
                        f"远端同名目录挡住了文件上传：{remote.join(remote_dir, name)}",
                    )
                provider.delete(remote_dir, name, is_dir=False, recursive=False, cancel=cancel)
            if existing_sidecar is not None:
                if existing_sidecar.is_dir:
                    raise WebSyncError(
                        KIND_TRANSFER,
                        f"远端同名目录挡住了校验文件上传：{remote.join(remote_dir, sidecar_name)}",
                    )
                provider.delete(
                    remote_dir, sidecar_name, is_dir=False, recursive=False, cancel=cancel
                )

        size = staged.stat().st_size
        digest = sha256_of(staged)
        sidecar = staged.with_name(staged.name + SHA256_SUFFIX)
        try:
            # 先传校验文件再传主文件：远端不会出现「有主文件、没有校验文件」的状态。
            # 反过来失败一次，之后拉库就只能核对字节数。
            if on_step:
                on_step("上传校验文件")
            sidecar.write_text(f"{digest}  {name}\n", encoding="utf-8")
            sidecar_size = sidecar.stat().st_size
            provider.upload_file(sidecar, remote_dir, sidecar_name, cancel=cancel)
            self._wait_for_remote(
                sidecar_name,
                sidecar_size,
                remote_dir,
                attempts=verify_attempts,
                first_delay=verify_delay,
                on_step=on_step,
                cancel=cancel,
            )

            if on_step:
                on_step(f"上传 {name}（{human_size(size)}）")
            provider.upload_file(
                staged,
                remote_dir,
                name,
                on_progress=on_progress,
                cancel=cancel,
            )

            if on_step:
                on_step("核对远端字节数")
            self._wait_for_remote(
                name,
                size,
                remote_dir,
                attempts=verify_attempts,
                first_delay=verify_delay,
                on_step=on_step,
                cancel=cancel,
            )
        finally:
            sidecar.unlink(missing_ok=True)

        return PushOutcome(name=name, size=size, sha256=digest, archived=archived)

    def push(
        self,
        source: Path,
        remote_dir: str | None = None,
        *,
        prefix: str | None = None,
        on_progress: PROGRESS_CALLBACK = None,
        on_step: STEP_CALLBACK = None,
        cancel: CancelToken | None = None,
        verify_attempts: int = VERIFY_ATTEMPTS,
        verify_delay: float = VERIFY_FIRST_DELAY,
    ) -> PushOutcome:
        """上传一个文件。SQLite 库先做一致快照，其他文件原样上传。"""
        target_dir = remote_dir or self.config.remote_dir
        source = source.expanduser()
        if not source.is_file():
            raise WebSyncError(KIND_TRANSFER, f"本地文件不存在：{source}")

        stamp = prefix if prefix is not None else make_prefix()
        name = _snapshot_name(stamp, source.name)
        staged = self._stage_file(source, source.name, on_step=on_step, cancel=cancel)
        try:
            return self._upload_staged(
                staged,
                target_dir,
                name,
                on_progress=on_progress,
                on_step=on_step,
                cancel=cancel,
                verify_attempts=verify_attempts,
                verify_delay=verify_delay,
            )
        finally:
            # 暂存文件不复用：失败重做只要几秒，留着会白占 1.6 GB。
            _cleanup_staged(staged)

    def _ensure_remote_dir(
        self,
        remote_dir: str,
        *,
        cancel: CancelToken | None = None,
        listing_cache: dict[str, list[remote.RemoteEntry]] | None = None,
    ) -> None:
        """递归确保逻辑远端目录存在（已存在不改动，缺失逐段创建）。

        ``listing_cache`` 在一次批量建目录（目录合并上传）内复用父目录列表结果，
        避免为每个子目录从根重列一遍；非合并调用不传缓存，行为不变。
        """
        validate_logical_dir(remote_dir)
        if remote_dir == "/":
            return
        provider = self.provider
        current = "/"
        for part in (item for item in remote_dir.split("/") if item):
            entries = listing_cache.get(current) if listing_cache is not None else None
            if entries is None:
                entries = provider.list_entries(current, cancel=cancel, include_sidecars=True)
                if listing_cache is not None:
                    listing_cache[current] = entries
            found = remote.find(entries, part)
            if found is None:
                provider.create_dir(current, part, cancel=cancel)
                entries.append(remote.RemoteEntry(name=part, size=0, is_dir=True, mtime=0.0))
                if listing_cache is not None:
                    listing_cache[remote.join(current, part)] = []
            elif not found.is_dir:
                raise WebSyncError(
                    KIND_TRANSFER,
                    f"远端路径中同名文件挡住了目录：{remote.join(current, part)}",
                )
            current = remote.join(current, part)

    def push_tree(
        self,
        source: Path,
        remote_dir: str | None = None,
        *,
        prefix: str | None = None,
        archive: bool | None = None,
        merge: bool = False,
        on_progress: PROGRESS_CALLBACK = None,
        on_step: STEP_CALLBACK = None,
        cancel: CancelToken | None = None,
        verify_attempts: int = VERIFY_ATTEMPTS,
        verify_delay: float = VERIFY_FIRST_DELAY,
    ) -> list[PushOutcome]:
        """上传整个目录。

        gdrive 默认打包为不压缩 ``.tar`` 并带 ``.sha256`` 旁文件；
        关闭归档或 quota 时逐文件上传，保留目录结构和文件名。
        ``merge=True`` 时把目录内容直接合并到目标目录（不加时间戳前缀与源目录层），
        同名文件先删后传；目录结构与远端其他文件保留。
        """
        target_dir = remote_dir or self.config.remote_dir
        source = source.expanduser()
        if not source.is_dir():
            raise WebSyncError(KIND_TRANSFER, f"本地目录不存在：{source}")
        provider = self.provider
        if merge:
            if archive is True:
                raise WebSyncError(
                    KIND_CONFIG,
                    "--merge 不能与 --archive 同时使用",
                    problems=["合并模式逐文件上传；去掉 --archive 或改用普通目录上传"],
                )
            if prefix is not None:
                raise WebSyncError(
                    KIND_CONFIG,
                    "--merge 不接受 --prefix",
                    problems=["合并模式直接使用 --to 作为目标目录，不加时间戳前缀"],
                )
            listing_cache: dict[str, list[remote.RemoteEntry]] = {}
            self._ensure_remote_dir(
                target_dir, cancel=cancel, listing_cache=listing_cache
            )
            for directory in sorted(path for path in source.rglob("*") if path.is_dir()):
                relative_dir = directory.relative_to(source).as_posix()
                self._ensure_remote_dir(
                    remote.join(target_dir, relative_dir),
                    cancel=cancel,
                    listing_cache=listing_cache,
                )
            outcomes: list[PushOutcome] = []
            for path in sorted(source.rglob("*")):
                if cancel is not None and cancel.cancelled:
                    raise Cancelled()
                if not path.is_file():
                    continue
                relative = path.relative_to(source)
                parent_rel = relative.parent.as_posix()
                sub_dir = (
                    remote.join(target_dir, parent_rel)
                    if parent_rel and parent_rel != "."
                    else target_dir
                )
                staged = self._stage_file(
                    path,
                    relative.as_posix(),
                    on_step=on_step,
                    cancel=cancel,
                    announce_plain=False,
                )
                try:
                    uploaded = self._upload_staged(
                        staged,
                        sub_dir,
                        path.name,
                        on_progress=on_progress,
                        on_step=on_step,
                        cancel=cancel,
                        verify_attempts=verify_attempts,
                        verify_delay=verify_delay,
                        replace=True,
                    )
                    outcomes.append(
                        PushOutcome(
                            name=relative.as_posix(),
                            size=uploaded.size,
                            sha256=uploaded.sha256,
                            archived=uploaded.archived,
                        )
                    )
                finally:
                    _cleanup_staged(staged)
            return outcomes
        if archive is True and not provider.supports_archive:
            raise WebSyncError(
                KIND_CONFIG,
                f"{provider.label} 不支持目录归档",
                problems=["当前 Provider 未开放目录归档；去掉 --archive 即可"],
            )

        stamp = prefix if prefix is not None else make_prefix()
        use_archive = provider.supports_archive and (
            provider.default_archive_dirs if archive is None else archive
        )
        if use_archive:
            name = _snapshot_name(stamp, f"{source.name}.tar")
            if on_step:
                on_step(f"目录归档：把 {source.name} 打包成不压缩 {name}")
            staged = _stage(source, uuid.uuid4().hex)
            try:
                archive_module.build_tar(source, staged, cancel=cancel)
                outcome = self._upload_staged(
                    staged,
                    target_dir,
                    name,
                    on_progress=on_progress,
                    on_step=on_step,
                    cancel=cancel,
                    verify_attempts=verify_attempts,
                    verify_delay=verify_delay,
                    archived=True,
                )
            finally:
                _cleanup_staged(staged)
            return [outcome]

        root = _snapshot_name(stamp, source.name)
        if on_step:
            on_step(f"建远端目录 {remote.join(target_dir, root)}")
        self.create_remote_dir(root, target_dir, cancel=cancel)

        outcomes: list[PushOutcome] = []
        for path in sorted(source.rglob("*")):
            if cancel is not None and cancel.cancelled:
                raise Cancelled()
            relative = path.relative_to(source)
            parent_rel = "/".join(relative.parts[:-1])
            sub_dir = (
                remote.join(remote.join(target_dir, root), parent_rel)
                if parent_rel
                else remote.join(target_dir, root)
            )
            if path.is_dir():
                self.create_remote_dir(path.name, sub_dir, cancel=cancel)
                continue
            if not path.is_file():
                continue

            staged = self._stage_file(
                path,
                str(relative),
                on_step=on_step,
                cancel=cancel,
                announce_plain=False,
            )
            try:
                outcomes.append(
                    self._upload_staged(
                        staged,
                        sub_dir,
                        path.name,
                        on_progress=on_progress,
                        on_step=on_step,
                        cancel=cancel,
                        verify_attempts=verify_attempts,
                        verify_delay=verify_delay,
                    )
                )
            finally:
                _cleanup_staged(staged)
        return outcomes

    # ------------------------------------------------------------ 下载

    def pull(
        self,
        target: remote.RemoteEntry,
        local_dir: Path,
        remote_dir: str | None = None,
        *,
        on_progress: PROGRESS_CALLBACK = None,
        on_step: STEP_CALLBACK = None,
        cancel: CancelToken | None = None,
    ) -> PullOutcome:
        """把一个远端文件下载到 ``local_dir``。归档约定的 .tar 自动安全解包。"""
        remote.checked_entry_name(target.name, source="远端条目")
        provider = self.provider
        source_dir = remote_dir or self.config.remote_dir

        local_dir = local_dir.expanduser()
        try:
            local_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise WebSyncError(
                KIND_TRANSFER, f"落地目录不可写：{local_dir}", problems=[str(exc)]
            ) from exc

        final = local_dir / target.name
        part = local_dir / f"{target.name}.part"
        sidecar_part = local_dir / f"{target.name}{SHA256_SUFFIX}.part"
        part.unlink(missing_ok=True)
        sidecar_part.unlink(missing_ok=True)

        verified = False
        try:
            if on_step:
                on_step(f"下载 {target.name}（{human_size(target.size)}）")
            provider.download_file(
                source_dir,
                target.name,
                part,
                on_progress=on_progress,
                cancel=cancel,
            )
            if not part.is_file() or part.stat().st_size == 0:
                raise WebSyncError(KIND_TRANSFER, f"下载产物为空：{part}")

            size = part.stat().st_size
            if target.size > 0 and size != target.size:
                raise WebSyncError(
                    KIND_VERIFY,
                    f"下载字节数与远端不一致：{target.name}",
                    problems=[f"远端 {target.size} B，本地 {size} B"],
                )

            sidecar_name = f"{target.name}{SHA256_SUFFIX}"
            files = provider.list_entries(
                source_dir, cancel=cancel, include_sidecars=True
            )
            if remote.find(files, sidecar_name) is not None:
                if on_step:
                    on_step("校验 sha256")
                provider.download_file(
                    source_dir, sidecar_name, sidecar_part, cancel=cancel
                )
                if not sidecar_part.is_file():
                    raise WebSyncError(
                        KIND_TRANSFER,
                        f"下载校验文件失败：{sidecar_name}",
                        problems=[f"缺少下载产物 {sidecar_part}"],
                    )
                expected = sidecar_part.read_text(
                    encoding="utf-8", errors="replace"
                ).split()
                if not expected:
                    raise WebSyncError(
                        KIND_VERIFY,
                        f"校验文件为空：{sidecar_name}",
                        problems=["远端 .sha256 旁文件没有摘要"],
                    )
                actual = sha256_of(part)
                if expected[0] != actual:
                    raise WebSyncError(
                        KIND_VERIFY,
                        f"sha256 不匹配：{target.name}",
                        problems=[f"期望 {expected[0]}", f"实际 {actual}"],
                    )
                verified = True

            archive_name = archive_module.archive_dir_name(target.name)
            if archive_name is not None:
                if on_step:
                    on_step(f"解包归档 {target.name}")
                destination = local_dir / archive_name
                extracted = archive_module.safe_extract_tar(part, destination)
                part.unlink(missing_ok=True)
                return PullOutcome(
                    name=target.name,
                    path=extracted,
                    size=size,
                    sha256_verified=verified,
                    extracted=True,
                )

            part.replace(final)
            return PullOutcome(
                name=target.name, path=final, size=size, sha256_verified=verified
            )
        finally:
            part.unlink(missing_ok=True)
            sidecar_part.unlink(missing_ok=True)

    def pull_tree(
        self,
        target: remote.RemoteEntry,
        local_dir: Path,
        remote_dir: str | None = None,
        *,
        on_progress: PROGRESS_CALLBACK = None,
        on_step: STEP_CALLBACK = None,
        cancel: CancelToken | None = None,
    ) -> list[PullOutcome]:
        """下载整个远端目录。逐个文件下载，本地结构照搬。"""
        remote.checked_entry_name(target.name, source="远端条目")
        source_dir = remote.join(remote_dir or self.config.remote_dir, target.name)
        destination = local_dir.expanduser() / target.name
        if on_step:
            on_step(f"读远端目录 {source_dir}")
        entries = self.list_remote(source_dir, cancel=cancel)
        if not entries:
            raise WebSyncError(KIND_TRANSFER, f"远端目录是空的：{source_dir}")

        outcomes: list[PullOutcome] = []
        for entry in entries:
            if cancel is not None and cancel.cancelled:
                raise Cancelled()
            remote.checked_entry_name(entry.name, source="远端目录列表")
            if entry.is_dir:
                outcomes.extend(
                    self.pull_tree(
                        entry,
                        destination,
                        source_dir,
                        on_progress=on_progress,
                        on_step=on_step,
                        cancel=cancel,
                    )
                )
                continue
            outcomes.append(
                self.pull(
                    remote.RemoteEntry(
                        name=entry.name,
                        size=entry.size,
                        mtime=entry.mtime,
                    ),
                    destination,
                    source_dir,
                    on_progress=on_progress,
                    on_step=on_step,
                    cancel=cancel,
                )
            )
        return outcomes

    def pull_named(
        self,
        name: str,
        local_dir: Path,
        remote_dir: str | None = None,
        *,
        on_progress: PROGRESS_CALLBACK = None,
        on_step: STEP_CALLBACK = None,
        cancel: CancelToken | None = None,
    ) -> list[PullOutcome]:
        """按远端条目名下载文件或目录；归档 .tar 会自动解包。"""
        target_dir = remote_dir or self.config.remote_dir
        entry = self.stat_remote(name, target_dir, cancel=cancel)
        if entry is None:
            raise WebSyncError(
                KIND_TRANSFER,
                f"远端不存在：{name}",
                problems=[
                    f"远端目录 {target_dir} 里没有这个名字",
                    "用 websync ls 查看远端列表",
                ],
            )
        if entry.is_dir:
            return self.pull_tree(
                entry,
                local_dir,
                target_dir,
                on_progress=on_progress,
                on_step=on_step,
                cancel=cancel,
            )
        return [
            self.pull(
                entry,
                local_dir,
                target_dir,
                on_progress=on_progress,
                on_step=on_step,
                cancel=cancel,
            )
        ]

    # ------------------------------------------------------------ 体检

    def doctor(self) -> list[Check]:
        """一次性收集全部环境问题。不做短路，一次报完。"""
        config = self.config
        toolset = self.toolset
        checks: list[Check] = [Check("配置文件", True, str(config.path))]
        checks.extend(self.provider.doctor())

        sqlite3 = toolset.sqlite3
        if sqlite3 is None:
            checks.append(Check(SQLITE3, False, "未找到可执行文件", SCOPE_PUSH))
        else:
            version = tools.probe_version(sqlite3)
            checks.append(
                Check(
                    SQLITE3,
                    True,
                    f"{sqlite3.path}" + (f"（{version}）" if version else ""),
                    SCOPE_PUSH,
                )
            )

        if config.db_dir is None:
            checks.append(
                Check(
                    "上传目录",
                    False,
                    "未配置 [local].db_dir（只有推库的机子需要）",
                    SCOPE_PUSH,
                )
            )
            need = 0
        else:
            files = config.upload_files()
            names = "、".join(entry.name for entry in files[:4]) or "空"
            checks.append(
                Check(
                    "上传目录",
                    bool(files),
                    f"{config.db_dir}，{len(files)} 个文件：{names}",
                    SCOPE_PUSH,
                )
            )
            need = sum(entry.stat().st_size for entry in files)

        staging = staging_dir()
        writable, detail = _writable(staging)
        if writable:
            free = shutil.disk_usage(staging).free
            checks.append(
                Check(
                    "暂存目录",
                    free > need,
                    f"{detail}，可用 {human_size(free)}，导出需要 {human_size(need)}",
                    SCOPE_PUSH,
                )
            )
        else:
            checks.append(Check("暂存目录", False, detail, SCOPE_PUSH))

        download = config.start_dir()
        writable, detail = _writable(download)
        checks.append(Check("下载目录", writable, detail, SCOPE_PULL))
        if writable:
            checks.append(
                Check(
                    "下载目录余量",
                    True,
                    f"可用 {human_size(shutil.disk_usage(download).free)}",
                    SCOPE_PULL,
                )
            )

        writable, detail = _writable(cache_root())
        checks.append(Check("缓存目录", writable, detail, SCOPE_ALL))
        return checks


def _client(config: Config, toolset: Toolset | None = None) -> SyncClient:
    resolved = toolset or resolve_tools(config)
    return SyncClient(resolve_provider(config, resolved), config, resolved)


# ---------------------------------------------------------------- 顶层兼容入口


def list_remote(
    config: Config,
    toolset: Toolset,
    remote_dir: str | None = None,
    cancel: CancelToken | None = None,
) -> list[remote.RemoteEntry]:
    """读远端一个目录。目录在前，文件按时间倒序。"""
    return _client(config, toolset).list_remote(remote_dir, cancel=cancel)


def create_remote_dir(
    config: Config,
    toolset: Toolset,
    name: str,
    remote_dir: str,
    cancel: CancelToken | None = None,
) -> None:
    """在远端建一个目录。"""
    _client(config, toolset).create_remote_dir(name, remote_dir, cancel=cancel)


def stat_remote(
    config: Config,
    toolset: Toolset,
    name: str,
    remote_dir: str | None = None,
    cancel: CancelToken | None = None,
) -> remote.RemoteEntry | None:
    return _client(config, toolset).stat_remote(name, remote_dir, cancel=cancel)


def delete_remote(
    config: Config,
    toolset: Toolset,
    name: str,
    remote_dir: str | None = None,
    *,
    recursive: bool = False,
    keep_sidecar: bool = False,
    cancel: CancelToken | None = None,
) -> bool:
    """删除远端单个目标，返回是否连带删除了同名 ``.sha256`` 旁文件。"""
    return _client(config, toolset).delete_remote(
        name,
        remote_dir,
        recursive=recursive,
        keep_sidecar=keep_sidecar,
        cancel=cancel,
    )


def push(
    config: Config,
    toolset: Toolset,
    source: Path,
    remote_dir: str | None = None,
    *,
    prefix: str | None = None,
    on_progress: PROGRESS_CALLBACK = None,
    on_step: STEP_CALLBACK = None,
    cancel: CancelToken | None = None,
    verify_attempts: int = VERIFY_ATTEMPTS,
    verify_delay: float = VERIFY_FIRST_DELAY,
) -> PushOutcome:
    """上传一个文件。SQLite 库先做一致快照，其他文件原样上传。"""
    return _client(config, toolset).push(
        source,
        remote_dir,
        prefix=prefix,
        on_progress=on_progress,
        on_step=on_step,
        cancel=cancel,
        verify_attempts=verify_attempts,
        verify_delay=verify_delay,
    )


def push_tree(
    config: Config,
    toolset: Toolset,
    source: Path,
    remote_dir: str | None = None,
    *,
    prefix: str | None = None,
    archive: bool | None = None,
    merge: bool = False,
    on_progress: PROGRESS_CALLBACK = None,
    on_step: STEP_CALLBACK = None,
    cancel: CancelToken | None = None,
    verify_attempts: int = VERIFY_ATTEMPTS,
    verify_delay: float = VERIFY_FIRST_DELAY,
) -> list[PushOutcome]:
    """上传整个目录。"""
    return _client(config, toolset).push_tree(
        source,
        remote_dir,
        prefix=prefix,
        archive=archive,
        merge=merge,
        on_progress=on_progress,
        on_step=on_step,
        cancel=cancel,
        verify_attempts=verify_attempts,
        verify_delay=verify_delay,
    )


def pull(
    config: Config,
    toolset: Toolset,
    target: remote.RemoteEntry,
    local_dir: Path,
    remote_dir: str | None = None,
    *,
    on_progress: PROGRESS_CALLBACK = None,
    on_step: STEP_CALLBACK = None,
    cancel: CancelToken | None = None,
) -> PullOutcome:
    """把一个远端文件下载到 ``local_dir``。归档约定的 .tar 自动安全解包。"""
    return _client(config, toolset).pull(
        target,
        local_dir,
        remote_dir,
        on_progress=on_progress,
        on_step=on_step,
        cancel=cancel,
    )


def pull_tree(
    config: Config,
    toolset: Toolset,
    target: remote.RemoteEntry,
    local_dir: Path,
    remote_dir: str | None = None,
    *,
    on_progress: PROGRESS_CALLBACK = None,
    on_step: STEP_CALLBACK = None,
    cancel: CancelToken | None = None,
) -> list[PullOutcome]:
    """下载整个远端目录。逐个文件下载，本地结构照搬。"""
    return _client(config, toolset).pull_tree(
        target,
        local_dir,
        remote_dir,
        on_progress=on_progress,
        on_step=on_step,
        cancel=cancel,
    )


def pull_named(
    config: Config,
    toolset: Toolset,
    name: str,
    local_dir: Path,
    remote_dir: str | None = None,
    *,
    on_progress: PROGRESS_CALLBACK = None,
    on_step: STEP_CALLBACK = None,
    cancel: CancelToken | None = None,
) -> list[PullOutcome]:
    """按远端条目名下载文件或目录；归档 .tar 会自动解包。"""
    return _client(config, toolset).pull_named(
        name,
        local_dir,
        remote_dir,
        on_progress=on_progress,
        on_step=on_step,
        cancel=cancel,
    )


def doctor(config: Config, toolset: Toolset | None = None) -> list[Check]:
    """一次性收集全部环境问题。不做短路，一次报完。"""
    return _client(config, toolset).doctor()
