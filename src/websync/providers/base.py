"""统一中转仓 Provider 契约。

TUI、CLI 与 ops 只依赖本模块定义的操作，不直接调用某个网盘的子进程。
Provider 负责单文件/单目录的底层读写与自检；命名、快照、旁文件、
校验与重试策略由 :mod:`websync.ops` 按统一流程编排。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..remote import RemoteEntry
from ..transfer import CancelToken, Progress

SCOPE_ALL = "all"
SCOPE_PUSH = "push"
SCOPE_PULL = "pull"

ProgressCallback = Callable[[Progress], None] | None


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str
    scope: str = SCOPE_ALL
    hint: str = ""


class RemoteProvider(ABC):
    """中转仓 Provider 公共接口。"""

    name: str = ""
    label: str = ""
    display_label: str = ""
    supports_archive: bool = False
    same_name_hint: str = "远端同名文件不会被覆盖，换一个时间戳前缀重来"

    @property
    def default_archive_dirs(self) -> bool:
        """目录默认是否归档上传。由 Provider 自己决定，编排层不读配置细节。"""
        return False

    @abstractmethod
    def list_entries(
        self,
        remote_dir: str,
        *,
        cancel: CancelToken | None = None,
        allow_missing: bool = False,
        include_sidecars: bool = False,
    ) -> list[RemoteEntry]:
        """列出逻辑远端目录，返回已排序结果。"""

    def stat(
        self,
        remote_dir: str,
        name: str,
        *,
        cancel: CancelToken | None = None,
    ) -> RemoteEntry | None:
        """查询远端目录下的单个条目；不存在返回 None。"""
        from ..remote import find

        return find(
            self.list_entries(
                remote_dir,
                cancel=cancel,
                allow_missing=True,
                include_sidecars=True,
            ),
            name,
        )

    def exists(
        self,
        remote_dir: str,
        name: str,
        *,
        cancel: CancelToken | None = None,
    ) -> bool:
        return self.stat(remote_dir, name, cancel=cancel) is not None

    @abstractmethod
    def create_dir(
        self,
        remote_dir: str,
        name: str,
        *,
        cancel: CancelToken | None = None,
    ) -> None:
        """在逻辑远端目录下创建子目录。"""

    @abstractmethod
    def upload_file(
        self,
        local: Path,
        remote_dir: str,
        name: str,
        *,
        on_progress: ProgressCallback = None,
        cancel: CancelToken | None = None,
    ) -> None:
        """把一个本地文件上传到逻辑远端目录下的指定名字。"""

    @abstractmethod
    def download_file(
        self,
        remote_dir: str,
        name: str,
        local_part: Path,
        *,
        on_progress: ProgressCallback = None,
        cancel: CancelToken | None = None,
    ) -> None:
        """把远端文件下载到 local_part 指定的临时路径。"""

    @abstractmethod
    def delete(
        self,
        remote_dir: str,
        name: str,
        *,
        is_dir: bool,
        recursive: bool = False,
        cancel: CancelToken | None = None,
    ) -> None:
        """删除远端目录下的单个目标。

        存在性与 ``is_dir``/递归判定由 :func:`websync.ops.delete_remote` 统一完成，
        并把已知的 ``is_dir`` 交给 Provider 执行，避免 Provider 再次 ``stat``。
        """

    @abstractmethod
    def doctor(self) -> list[Check]:
        """该 Provider 相关的自检项。"""

    def target_label(self, remote_dir: str) -> str:
        """给界面与说明用的目标描述，禁止包含凭证。"""
        return f"{self.label}:{remote_dir}"
