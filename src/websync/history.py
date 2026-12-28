"""操作历史。

记两样东西：走过哪些目录、传过哪些东西。两样都按最近使用排序，
常用的往上浮。历史坏了不影响主流程：读不出来就当空的，并留一条日志。
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .paths import cache_root

DIR_LIMIT = 40
TRANSFER_LIMIT = 20
PANE_REMOTE = "remote"
PANE_LOCAL = "local"
KIND_UPLOAD = "upload"
KIND_DOWNLOAD = "download"
LEGACY_PROVIDER = "quark"


def effective_provider(provider: str) -> str:
    """旧记录没有 provider 字段，只可能出自多 Provider 之前的夸克版本。

    远端目录条目与传输记录在读取、过滤和重放前都按这个归属判断：
    默认配置（夸克）仍能看到旧记录，Google Drive 下旧记录不会跨 Provider 重放。
    本地目录条目与 Provider 无关，不参与过滤。
    """
    return provider or LEGACY_PROVIDER


@dataclass
class DirEntry:
    pane: str
    path: str
    count: int = 1
    last: float = 0.0
    provider: str = ""


@dataclass
class TransferEntry:
    kind: str
    local: str
    remote_dir: str
    name: str
    last: float = 0.0
    provider: str = ""


@dataclass
class History:
    """内存里的历史。写盘只在 :meth:`save`。"""

    path: Path
    dirs: list[DirEntry] = field(default_factory=list)
    transfers: list[TransferEntry] = field(default_factory=list)
    broken: str = ""

    @classmethod
    def open(cls, path: Path | None = None) -> History:
        target = path or (cache_root() / "history.json")
        history = cls(path=target)
        if not target.is_file():
            return history
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            history.broken = str(exc)
            return history
        if not isinstance(payload, dict):
            history.broken = "顶层不是对象"
            return history
        history.dirs = _parse_dirs(payload.get("dirs"))
        history.transfers = _parse_transfers(payload.get("transfers"))
        return history

    def save(self) -> None:
        payload = {
            "dirs": [asdict(entry) for entry in self.dirs[:DIR_LIMIT]],
            "transfers": [asdict(entry) for entry in self.transfers[:TRANSFER_LIMIT]],
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError as exc:
            self.broken = str(exc)

    # ---------------- 记录 ----------------

    def record_dir(self, pane: str, path: str, provider: str = "") -> None:
        if pane not in (PANE_REMOTE, PANE_LOCAL) or not path:
            return
        # 本地目录不属于任何一个 Provider，不记录 provider。
        stored_provider = provider if pane == PANE_REMOTE else ""
        now = time.time()
        for entry in self.dirs:
            same_provider = (
                pane == PANE_LOCAL
                or effective_provider(entry.provider) == effective_provider(stored_provider)
            )
            if entry.pane == pane and entry.path == path and same_provider:
                entry.count += 1
                entry.last = now
                if pane == PANE_REMOTE and not entry.provider:
                    # 旧的夸克条目被再次访问时补上 Provider 归属。
                    entry.provider = stored_provider
                break
        else:
            self.dirs.append(
                DirEntry(
                    pane=pane,
                    path=path,
                    count=1,
                    last=now,
                    provider=stored_provider,
                )
            )
        self.dirs.sort(key=lambda entry: (entry.count, entry.last), reverse=True)
        del self.dirs[DIR_LIMIT:]

    def record_transfer(
        self,
        kind: str,
        local: str,
        remote_dir: str,
        name: str,
        provider: str = "",
    ) -> None:
        if kind not in (KIND_UPLOAD, KIND_DOWNLOAD) or not name:
            return
        now = time.time()
        target_provider = effective_provider(provider)
        self.transfers = [
            entry
            for entry in self.transfers
            if not (
                entry.kind == kind
                and entry.local == local
                and entry.remote_dir == remote_dir
                and entry.name == name
                and effective_provider(entry.provider) == target_provider
            )
        ]
        self.transfers.insert(
            0,
            TransferEntry(
                kind=kind,
                local=local,
                remote_dir=remote_dir,
                name=name,
                last=now,
                provider=provider,
            ),
        )
        del self.transfers[TRANSFER_LIMIT:]

    # ---------------- 读取 ----------------

    def recent_dirs(self) -> list[DirEntry]:
        return sorted(self.dirs, key=lambda entry: (entry.count, entry.last), reverse=True)

    def recent_transfers(self) -> list[TransferEntry]:
        return sorted(self.transfers, key=lambda entry: entry.last, reverse=True)

    def dirs_for(self, provider: str) -> list[DirEntry]:
        """当前 Provider 可见的目录历史：本地目录全可见，远端目录按 Provider 隔离。"""
        wanted = effective_provider(provider)
        return [
            entry
            for entry in self.recent_dirs()
            if entry.pane == PANE_LOCAL or effective_provider(entry.provider) == wanted
        ]

    def transfers_for(self, provider: str) -> list[TransferEntry]:
        """当前 Provider 可见的传输历史；旧无 provider 记录按夸克归属，不串到其他 Provider。"""
        wanted = effective_provider(provider)
        return [
            entry
            for entry in self.recent_transfers()
            if effective_provider(entry.provider) == wanted
        ]


def _parse_dirs(raw: object) -> list[DirEntry]:
    if not isinstance(raw, list):
        return []
    picked: list[DirEntry] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        pane = item.get("pane")
        path = item.get("path")
        if pane not in (PANE_REMOTE, PANE_LOCAL) or not isinstance(path, str) or not path:
            continue
        count = item.get("count")
        last = item.get("last")
        provider = item.get("provider")
        picked.append(
            DirEntry(
                pane=pane,
                path=path,
                count=count if isinstance(count, int) and count > 0 else 1,
                last=float(last) if isinstance(last, (int, float)) else 0.0,
                provider=provider if isinstance(provider, str) else "",
            )
        )
    return picked[:DIR_LIMIT]


def _parse_transfers(raw: object) -> list[TransferEntry]:
    if not isinstance(raw, list):
        return []
    picked: list[TransferEntry] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        name = item.get("name")
        local = item.get("local")
        remote_dir = item.get("remote_dir")
        if kind not in (KIND_UPLOAD, KIND_DOWNLOAD):
            continue
        if not all(isinstance(value, str) for value in (name, local, remote_dir)):
            continue
        last = item.get("last")
        provider = item.get("provider")
        picked.append(
            TransferEntry(
                kind=kind,
                local=str(local),
                remote_dir=str(remote_dir),
                name=str(name),
                last=float(last) if isinstance(last, (int, float)) else 0.0,
                provider=provider if isinstance(provider, str) else "",
            )
        )
    return picked[:TRANSFER_LIMIT]
