"""业务流程：体检、推库、拉库、查询与删除。

TUI 与 CLI 都只调本模块。渲染层不碰子进程、不碰文件。
业务层按配置的 Provider 分派到 :mod:`websync.providers`，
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
from .providers import (
    SCOPE_ALL,
    SCOPE_PULL,
    SCOPE_PUSH,
    Check,
    RemoteProvider,
    build_provider,
)
from .providers.quark import (
    goquark_cookies,  # noqa: F401 - 兼容入口，历史调用方从 ops 取
    goquark_env,  # noqa: F401
    kuake_credential_source,  # noqa: F401
    kuake_env,  # noqa: F401
    parse_kuake_envelope,  # noqa: F401
    require_upload_ok,  # noqa: F401
)
from .tools import GOQUARK, KUAKE, RCLONE, SQLITE3, Toolset
from .transfer import CancelToken, Progress

__all__ = [
    "PROGRESS_CALLBACK",
    "STEP_CALLBACK",
    "PullOutcome",
    "PushOutcome",
    "create_remote_dir",
    "delete_remote",
    "doctor",
    "goquark_cookies",
    "goquark_env",
    "kuake_credential_source",
    "kuake_env",
    "list_remote",
    "parse_kuake_envelope",
    "pull",
    "pull_named",
    "pull_tree",
    "push",
    "push_tree",
    "remote_join",
    "require_upload_ok",
    "resolve_provider",
    "resolve_tools",
    "sha256_of",
    "stat_remote",
    "staging_free",
]

PROGRESS_CALLBACK = Callable[[Progress], None] | None
STEP_CALLBACK = Callable[[str], None] | None

VERIFY_ATTEMPTS = 8
REMOTE_TIMEOUT = 120.0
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


def remote_join(remote_dir: str, name: str) -> str:
    return f"{remote_dir.rstrip('/')}/{name}"


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------- 远端查询与操作


def list_remote(
    config: Config,
    toolset: Toolset,
    remote_dir: str | None = None,
    cancel: CancelToken | None = None,
) -> list[remote.RemoteEntry]:
    """读远端一个目录。目录在前，文件按时间倒序。"""
    provider = resolve_provider(config, toolset)
    target = remote_dir or config.remote_dir
    return provider.list_entries(target, cancel=cancel)


def create_remote_dir(
    config: Config,
    toolset: Toolset,
    name: str,
    remote_dir: str,
    cancel: CancelToken | None = None,
) -> None:
    """在远端建一个目录。"""
    provider = resolve_provider(config, toolset)
    provider.create_dir(remote_dir, name, cancel=cancel)


def stat_remote(
    config: Config,
    toolset: Toolset,
    name: str,
    remote_dir: str | None = None,
    cancel: CancelToken | None = None,
) -> remote.RemoteEntry | None:
    try:
        remote.validate_entry_name(name)
    except ValueError as exc:
        raise WebSyncError(KIND_CONFIG, str(exc)) from exc
    provider = resolve_provider(config, toolset)
    return provider.stat(remote_dir or config.remote_dir, name, cancel=cancel)


def delete_remote(
    config: Config,
    toolset: Toolset,
    name: str,
    remote_dir: str | None = None,
    *,
    recursive: bool = False,
    cancel: CancelToken | None = None,
) -> None:
    try:
        remote.validate_delete_name(name)
    except ValueError as exc:
        raise WebSyncError(KIND_CONFIG, str(exc)) from exc
    provider = resolve_provider(config, toolset)
    target_dir = remote_dir or config.remote_dir
    entry = provider.stat(target_dir, name, cancel=cancel)
    if entry is None:
        raise WebSyncError(KIND_TRANSFER, f"远端不存在：{name}")
    if entry.is_dir and not recursive:
        raise WebSyncError(
            KIND_CONFIG,
            f"目标是目录，需要 --recursive：{name}",
            problems=[f"确认要删除整个目录后再加 --recursive：{name}"],
        )
    provider.delete(target_dir, name, recursive=recursive, cancel=cancel)


def _wait_for_remote(
    config: Config,
    toolset: Toolset,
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
    provider = resolve_provider(config, toolset)
    last = -1
    delay = first_delay
    problems: list[str] = []
    for attempt in range(1, attempts + 1):
        if cancel is not None and cancel.cancelled:
            raise Cancelled()
        try:
            files = provider.list_entries(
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
        problems=[f"本地 {expected} B，远端 {last if last >= 0 else '缺文件'} B", *problems],
    )


# ---------------------------------------------------------------- 暂存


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


# ---------------------------------------------------------------- 上传


def _upload_staged(
    config: Config,
    toolset: Toolset,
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
) -> PushOutcome:
    """把一个准备好的文件传到远端：先传 sha256 旁文件，再传主文件，最后核对字节数。"""
    provider = resolve_provider(config, toolset)
    sidecar_name = f"{name}{SHA256_SUFFIX}"

    if on_step:
        on_step(f"检查远端是否已有 {name}")
    existing = remote.find(
        provider.list_entries(
            remote_dir,
            cancel=cancel,
            allow_missing=True,
            include_sidecars=True,
        ),
        name,
    )
    if existing is not None:
        hint = (
            "kuake 遇同名会静默跳过且不比对大小，换一个时间戳前缀重来"
            if provider.name == "quark"
            else "远端同名文件不会被覆盖，换一个时间戳前缀重来"
        )
        raise WebSyncError(
            KIND_VERIFY,
            f"远端已有同名文件：{name}",
            problems=[hint],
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
        _wait_for_remote(
            config,
            toolset,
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
        _wait_for_remote(
            config,
            toolset,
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
    target_dir = remote_dir or config.remote_dir
    source = source.expanduser()
    if not source.is_file():
        raise WebSyncError(KIND_TRANSFER, f"本地文件不存在：{source}")

    stamp = prefix if prefix is not None else make_prefix()
    name = _snapshot_name(stamp, source.name)
    staged = _stage(source, uuid.uuid4().hex)
    try:
        if on_step:
            on_step(f"准备 {source.name}")
        if export.is_sqlite(source):
            if on_step:
                on_step(f"{source.name} 是 SQLite 库：导出快照后上传，源库可继续读写")
            sqlite3 = toolset.require(SQLITE3)
            export.export_snapshot(sqlite3.path, source, staged, cancel=cancel)
            if on_step:
                on_step(f"快照通过完整性检查：{human_size(staged.stat().st_size)}")
        else:
            if on_step:
                on_step(f"{source.name} 不是 SQLite：原样上传，不做快照")
            shutil.copyfile(source, staged)
        return _upload_staged(
            config,
            toolset,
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


def push_tree(
    config: Config,
    toolset: Toolset,
    source: Path,
    remote_dir: str | None = None,
    *,
    prefix: str | None = None,
    archive: bool | None = None,
    on_progress: PROGRESS_CALLBACK = None,
    on_step: STEP_CALLBACK = None,
    cancel: CancelToken | None = None,
    verify_attempts: int = VERIFY_ATTEMPTS,
    verify_delay: float = VERIFY_FIRST_DELAY,
) -> list[PushOutcome]:
    """上传整个目录。

    gdrive 默认打包为不压缩 ``.tar`` 并带 ``.sha256`` 旁文件；
    关闭归档或 quota 时逐文件上传，保留目录结构和文件名。
    """
    target_dir = remote_dir or config.remote_dir
    source = source.expanduser()
    if not source.is_dir():
        raise WebSyncError(KIND_TRANSFER, f"本地目录不存在：{source}")
    provider = resolve_provider(config, toolset)
    if archive is True and not provider.supports_archive:
        raise WebSyncError(
            KIND_CONFIG,
            f"{provider.label} 不支持目录归档",
            problems=["目录归档只用于 gdrive；去掉 --archive 即可"],
        )

    stamp = prefix if prefix is not None else make_prefix()
    use_archive = provider.supports_archive and (
        config.gdrive.archive_dirs if archive is None else archive
    )
    if use_archive:
        name = _snapshot_name(stamp, f"{source.name}.tar")
        if on_step:
            on_step(f"目录归档：把 {source.name} 打包成不压缩 {name}")
        staged = _stage(source, uuid.uuid4().hex)
        try:
            archive_module.build_tar(source, staged, cancel=cancel)
            outcome = _upload_staged(
                config,
                toolset,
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
        on_step(f"建远端目录 {remote_join(target_dir, root)}")
    create_remote_dir(config, toolset, root, target_dir, cancel=cancel)

    outcomes: list[PushOutcome] = []
    for path in sorted(source.rglob("*")):
        if cancel is not None and cancel.cancelled:
            raise Cancelled()
        relative = path.relative_to(source)
        parent_rel = "/".join(relative.parts[:-1])
        sub_dir = (
            remote_join(remote_join(target_dir, root), parent_rel)
            if parent_rel
            else remote_join(target_dir, root)
        )
        if path.is_dir():
            create_remote_dir(config, toolset, path.name, sub_dir, cancel=cancel)
            continue
        if not path.is_file():
            continue

        staged = _stage(path, uuid.uuid4().hex)
        try:
            if on_step:
                on_step(f"准备 {relative}")
            if export.is_sqlite(path):
                if on_step:
                    on_step(f"{relative} 是 SQLite 库：导出快照后上传，源库可继续读写")
                sqlite3 = toolset.require(SQLITE3)
                export.export_snapshot(sqlite3.path, path, staged, cancel=cancel)
                if on_step:
                    on_step(f"快照通过完整性检查：{human_size(staged.stat().st_size)}")
            else:
                shutil.copyfile(path, staged)
            outcomes.append(
                _upload_staged(
                    config,
                    toolset,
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


# ---------------------------------------------------------------- 下载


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
    remote.checked_entry_name(target.name, source="远端条目")
    provider = resolve_provider(config, toolset)
    source_dir = remote_dir or config.remote_dir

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
            provider.download_file(source_dir, sidecar_name, sidecar_part, cancel=cancel)
            if not sidecar_part.is_file():
                raise WebSyncError(
                    KIND_TRANSFER,
                    f"下载校验文件失败：{sidecar_name}",
                    problems=[f"缺少下载产物 {sidecar_part}"],
                )
            expected = sidecar_part.read_text(encoding="utf-8", errors="replace").split()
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
        return PullOutcome(name=target.name, path=final, size=size, sha256_verified=verified)
    finally:
        part.unlink(missing_ok=True)
        sidecar_part.unlink(missing_ok=True)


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
    remote.checked_entry_name(target.name, source="远端条目")
    source_dir = remote_join(remote_dir or config.remote_dir, target.name)
    destination = local_dir.expanduser() / target.name
    if on_step:
        on_step(f"读远端目录 {source_dir}")
    entries = list_remote(config, toolset, source_dir, cancel=cancel)
    if not entries:
        raise WebSyncError(KIND_TRANSFER, f"远端目录是空的：{source_dir}")

    outcomes: list[PullOutcome] = []
    for entry in entries:
        if cancel is not None and cancel.cancelled:
            raise Cancelled()
        remote.checked_entry_name(entry.name, source="远端目录列表")
        if entry.is_dir:
            outcomes.extend(
                pull_tree(
                    config,
                    toolset,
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
            pull(
                config,
                toolset,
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
    target_dir = remote_dir or config.remote_dir
    entry = stat_remote(config, toolset, name, target_dir, cancel=cancel)
    if entry is None:
        raise WebSyncError(
            KIND_TRANSFER,
            f"远端不存在：{name}",
            problems=[f"远端目录 {target_dir} 里没有这个名字", "用 websync ls 查看远端列表"],
        )
    if entry.is_dir:
        return pull_tree(
            config,
            toolset,
            entry,
            local_dir,
            target_dir,
            on_progress=on_progress,
            on_step=on_step,
            cancel=cancel,
        )
    return [
        pull(
            config,
            toolset,
            entry,
            local_dir,
            target_dir,
            on_progress=on_progress,
            on_step=on_step,
            cancel=cancel,
        )
    ]


# ---------------------------------------------------------------- 体检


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


def doctor(config: Config, toolset: Toolset | None = None) -> list[Check]:
    """一次性收集全部环境问题。不做短路，一次报完。"""
    toolset = toolset or resolve_tools(config)
    provider = resolve_provider(config, toolset)
    checks: list[Check] = [Check("配置文件", True, str(config.path))]
    checks.extend(provider.doctor())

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
            Check("上传目录", False, "未配置 [local].db_dir（只有推库的机子需要）", SCOPE_PUSH)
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
