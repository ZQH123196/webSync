"""目录归档与安全解包。

Google Drive 适合传大包：目录默认打成不压缩的 ``.tar``。
归档只包含普通文件与目录，成员按相对路径排序，不带绝对路径或 ``..``。
解包先落到目标同级的临时目录，逐项校验后再原子改名，
路径穿越、绝对路径、符号链接与校验失败都不会污染目标目录。
"""

from __future__ import annotations

import shutil
import tarfile
import uuid
from pathlib import Path, PurePosixPath

from .errors import KIND_TRANSFER, KIND_VERIFY, WebSyncError
from .naming import parse_snapshot


def archive_dir_name(remote_name: str) -> str | None:
    """按归档约定拆出解包后的目录名。

    约定：``<14位时间戳>-<目录名>.tar``。不匹配就返回 ``None``，
    普通文件下载不受影响。
    """
    parsed = parse_snapshot(remote_name)
    if parsed is None:
        return None
    _prefix, stem = parsed
    if not stem.endswith(".tar") or len(stem) <= len(".tar"):
        return None
    return remote_name[: -len(".tar")]


def _has_control(text: str) -> bool:
    return any(ord(char) < 32 or ord(char) == 127 for char in text)


def _sorted_members(source: Path) -> list[tuple[Path, PurePosixPath]]:
    members: list[tuple[Path, PurePosixPath]] = []
    for path in source.rglob("*"):
        relative = PurePosixPath(*path.relative_to(source).parts)
        if any(_has_control(part) for part in relative.parts):
            raise WebSyncError(
                KIND_TRANSFER,
                f"本地名称包含控制字符，拒绝打包：{relative.as_posix()!r}",
            )
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            continue
        if relative.is_absolute() or any(part in ("", ".", "..") for part in relative.parts):
            continue
        members.append((path, relative))
    members.sort(key=lambda item: item[1].as_posix())
    return members


def build_tar(source: Path, destination: Path, *, cancel=None) -> Path:  # noqa: ANN001
    """把目录打成不压缩 tar。返回归档路径，失败不留下半成品。"""
    if cancel is not None and cancel.cancelled:
        from .errors import Cancelled

        raise Cancelled()
    source = source.expanduser()
    if not source.is_dir():
        raise WebSyncError(KIND_TRANSFER, f"本地目录不存在：{source}")
    part = destination.with_name(destination.name + ".part")
    # 先清掉上次残留的半成品，再做成员校验；校验失败也不留下旧 .part。
    part.unlink(missing_ok=True)
    members = _sorted_members(source)
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(part, "w", format=tarfile.PAX_FORMAT) as archive:
            for path, relative in members:
                if cancel is not None and cancel.cancelled:
                    from .errors import Cancelled

                    raise Cancelled()
                info = archive.gettarinfo(str(path), arcname=relative.as_posix())
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                if path.is_dir():
                    archive.addfile(info)
                elif path.is_file():
                    with path.open("rb") as handle:
                        archive.addfile(info, handle)
        part.replace(destination)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    return destination


def _safe_member_path(member: tarfile.TarInfo, root: Path) -> Path:
    name = member.name
    if not name:
        raise WebSyncError(KIND_VERIFY, "归档成员名为空")
    if any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise WebSyncError(KIND_VERIFY, f"归档成员名包含控制字符：{name!r}")
    normalized = name.replace("\\", "/")
    pure = PurePosixPath(normalized)
    if pure.is_absolute() or normalized.startswith("/"):
        raise WebSyncError(KIND_VERIFY, f"归档包含绝对路径：{name}")
    parts = [part for part in pure.parts if part not in (".", "")]
    if not parts or any(part == ".." for part in parts):
        raise WebSyncError(KIND_VERIFY, f"归档包含非法路径：{name}")
    if member.issym() or member.islnk():
        raise WebSyncError(KIND_VERIFY, f"归档包含符号链接：{name}")
    if not (member.isdir() or member.isfile()):
        raise WebSyncError(KIND_VERIFY, f"归档包含不支持的成员类型：{name}")
    target = root.joinpath(*parts)
    resolved_root = root.resolve()
    resolved_target = target.resolve(strict=False)
    if not resolved_target.is_relative_to(resolved_root):
        raise WebSyncError(KIND_VERIFY, f"归档成员越出目标目录：{name}")
    return target


def safe_extract_tar(tar_path: Path, destination: Path) -> Path:
    """安全解包 tar 到 destination。

    先在同一文件系统的临时目录解包并校验，再改名为 destination。
    任一步失败都删除临时目录，已有 destination 不受影响。
    """
    tar_path = tar_path.expanduser()
    if not tar_path.is_file() or tar_path.stat().st_size == 0:
        raise WebSyncError(KIND_TRANSFER, f"下载产物为空：{tar_path}")
    destination = destination.expanduser()
    if destination.exists():
        raise WebSyncError(
            KIND_VERIFY,
            f"本地已有同名目录：{destination}",
            problems=["不覆盖已有目录；先移走或换一个目标目录"],
        )
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp_root = destination.parent / f".websync-extract-{uuid.uuid4().hex}"
    temp_root.mkdir(parents=True, exist_ok=False)
    try:
        try:
            archive = tarfile.open(tar_path, "r:*")
        except (tarfile.TarError, OSError) as exc:
            raise WebSyncError(
                KIND_VERIFY, f"无法读取归档：{tar_path.name}", problems=[str(exc)]
            ) from exc
        with archive:
            for member in archive.getmembers():
                target = _safe_member_path(member, temp_root)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                source = archive.extractfile(member)
                if source is None:
                    raise WebSyncError(KIND_VERIFY, f"无法读取归档成员：{member.name}")
                with source, target.open("wb") as handle:
                    shutil.copyfileobj(source, handle)
                mode = member.mode & 0o777
                if mode:
                    target.chmod(mode)
        if destination.exists():
            raise WebSyncError(
                KIND_VERIFY,
                f"解包目标已出现：{destination}",
            )
        temp_root.replace(destination)
    except (OSError, tarfile.TarError, ValueError) as exc:
        raise WebSyncError(
            KIND_VERIFY, f"解包失败：{tar_path.name}", problems=[str(exc)]
        ) from exc
    finally:
        if temp_root.exists():
            shutil.rmtree(temp_root, ignore_errors=True)
    return destination
