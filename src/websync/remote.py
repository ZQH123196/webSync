"""跨 Provider 的远端领域模型与路径原语。

Provider 专属的命令调用与输出解析留在各自实现中：
夸克 ``kuake list --stream`` 在 :mod:`websync.providers.quark`，
Google Drive ``rclone lsjson`` 在 :mod:`websync.providers.rclone`。
"""

from __future__ import annotations

from dataclasses import dataclass

from .errors import KIND_VERIFY, WebSyncError
from .naming import SHA256_SUFFIX
from .safety import (
    validate_delete_name,
    validate_entry_name,
)

__all__ = [
    "RemoteEntry",
    "checked_entry_name",
    "find",
    "join",
    "parent",
    "sorted_entries",
    "validate_delete_name",
    "validate_entry_name",
]


@dataclass(frozen=True)
class RemoteEntry:
    """远端一条目录项。目录的 size 固定是 0。"""

    name: str
    size: int
    is_dir: bool = False
    mtime: float = 0.0


def sorted_entries(
    entries: list[RemoteEntry], *, include_sidecars: bool = False
) -> list[RemoteEntry]:
    """给界面用的顺序：目录在前，文件在后。

    目录按名字升序，文件按时间倒序（最新在最上面）。
    ``.sha256`` 是本工具自己的校验旁文件，默认不展示给用户；
    校验与 stat 流程显式传入 ``include_sidecars=True``。
    """
    if not include_sidecars:
        entries = [item for item in entries if not item.name.endswith(SHA256_SUFFIX)]
    directories = sorted((item for item in entries if item.is_dir), key=lambda item: item.name)
    files = sorted(
        (item for item in entries if not item.is_dir),
        key=lambda item: (item.mtime, item.name),
        reverse=True,
    )
    return [*directories, *files]


def find(entries: list[RemoteEntry], name: str) -> RemoteEntry | None:
    for item in entries:
        if item.name == name:
            return item
    return None


def checked_entry_name(name: str, *, source: str) -> str:
    """校验来自远端目录列表的条目名；非法数据归为校验失败。"""
    try:
        return validate_entry_name(name)
    except ValueError as exc:
        raise WebSyncError(
            KIND_VERIFY,
            f"{source}包含非法名称：{name!r}",
            problems=[str(exc)],
        ) from exc


def join(remote_dir: str, name: str) -> str:
    """拼远端路径。根目录是 ``/``。"""
    return f"{remote_dir.rstrip('/')}/{name}"


def parent(remote_dir: str) -> str:
    """上一级。已经在根就返回根。"""
    trimmed = remote_dir.rstrip("/")
    if not trimmed:
        return "/"
    head, _, _tail = trimmed.rpartition("/")
    return head or "/"
