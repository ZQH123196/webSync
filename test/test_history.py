"""历史的记录与截断。纯文件操作，不碰 UI。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from websync import history

pytestmark = [pytest.mark.fast]


def test_record_dir_counts_and_floats_up(tmp_path: Path) -> None:
    store = history.History(path=tmp_path / "history.json")
    store.record_dir(history.PANE_REMOTE, "/a")
    store.record_dir(history.PANE_REMOTE, "/b")
    store.record_dir(history.PANE_REMOTE, "/a")

    assert [entry.path for entry in store.recent_dirs()] == ["/a", "/b"]
    assert store.recent_dirs()[0].count == 2


def test_two_panes_are_tracked_separately(tmp_path: Path) -> None:
    store = history.History(path=tmp_path / "history.json")
    store.record_dir(history.PANE_REMOTE, "/远端")
    store.record_dir(history.PANE_LOCAL, "/home/zqh")

    assert {entry.path for entry in store.recent_dirs()} == {"/远端", "/home/zqh"}


def test_dir_history_is_capped(tmp_path: Path) -> None:
    store = history.History(path=tmp_path / "history.json")
    for index in range(history.DIR_LIMIT + 10):
        store.record_dir(history.PANE_REMOTE, f"/d{index}")

    assert len(store.dirs) == history.DIR_LIMIT


def test_transfer_history_keeps_latest_first(tmp_path: Path) -> None:
    store = history.History(path=tmp_path / "history.json")
    store.record_transfer(history.KIND_UPLOAD, "/db/a.db", "/远端", "a.db")
    store.record_transfer(history.KIND_DOWNLOAD, "/down", "/远端", "b.db")

    assert [entry.name for entry in store.recent_transfers()] == ["b.db", "a.db"]


def test_same_transfer_is_not_duplicated(tmp_path: Path) -> None:
    store = history.History(path=tmp_path / "history.json")
    store.record_transfer(history.KIND_UPLOAD, "/db/a.db", "/远端", "a.db")
    store.record_transfer(history.KIND_UPLOAD, "/db/a.db", "/远端", "a.db")

    assert len(store.transfers) == 1


def test_save_and_reopen_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "history.json"
    store = history.History(path=path)
    store.record_dir(history.PANE_LOCAL, "/tmp/x")
    store.record_transfer(history.KIND_DOWNLOAD, "/down", "/远端", "x.db")
    store.save()

    reopened = history.History.open(path)

    assert [entry.path for entry in reopened.recent_dirs()] == ["/tmp/x"]
    assert [entry.name for entry in reopened.recent_transfers()] == ["x.db"]


def test_broken_file_is_reported_not_raised(tmp_path: Path) -> None:
    path = tmp_path / "history.json"
    path.write_text("这不是 JSON", encoding="utf-8")

    store = history.History.open(path)

    assert store.broken
    assert store.dirs == []


def test_unknown_entries_are_dropped(tmp_path: Path) -> None:
    path = tmp_path / "history.json"
    path.write_text(
        json.dumps(
            {
                "dirs": [{"pane": "远端", "path": "/x"}, {"pane": "remote", "path": "/y"}],
                "transfers": [{"kind": "move", "local": "", "remote_dir": "", "name": "x"}],
            }
        ),
        encoding="utf-8",
    )

    store = history.History.open(path)

    assert [entry.path for entry in store.dirs] == ["/y"]
    assert store.transfers == []


def test_legacy_history_without_provider_loads_without_error(tmp_path: Path) -> None:
    """旧 history.json 没有 provider 字段：读取不报错，按历史遗留归给夸克。"""
    path = tmp_path / "history.json"
    path.write_text(
        json.dumps(
            {
                "dirs": [{"pane": "remote", "path": "/旧目录", "count": 2, "last": 1.0}],
                "transfers": [
                    {
                        "kind": "download",
                        "local": "/down",
                        "remote_dir": "/旧目录",
                        "name": "a.db",
                        "last": 2.0,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    store = history.History.open(path)

    assert not store.broken
    assert store.dirs[0].provider == ""
    assert store.transfers[0].provider == ""
    assert [entry.path for entry in store.dirs_for("quark")] == ["/旧目录"]
    assert [entry.name for entry in store.transfers_for("quark")] == ["a.db"]
    assert store.dirs_for("gdrive") == []
    assert store.transfers_for("gdrive") == []


def test_provider_round_trips_and_isolation(tmp_path: Path) -> None:
    path = tmp_path / "history.json"
    store = history.History(path=path)
    store.record_dir(history.PANE_REMOTE, "/夸克目录", "quark")
    store.record_dir(history.PANE_REMOTE, "/云端目录", "gdrive")
    store.record_dir(history.PANE_LOCAL, "/本地目录")
    store.record_transfer(history.KIND_DOWNLOAD, "/down", "/夸克目录", "a.db", "quark")
    store.record_transfer(history.KIND_DOWNLOAD, "/down", "/云端目录", "b.db", "gdrive")
    store.save()

    reopened = history.History.open(path)

    assert [entry.provider for entry in reopened.dirs] == [
        "",
        "gdrive",
        "quark",
    ]
    assert [entry.provider for entry in reopened.transfers] == ["gdrive", "quark"]
    assert [entry.path for entry in reopened.dirs_for("quark")] == ["/本地目录", "/夸克目录"]
    assert [entry.path for entry in reopened.dirs_for("gdrive")] == ["/本地目录", "/云端目录"]
    assert [entry.name for entry in reopened.transfers_for("quark")] == ["a.db"]
    assert [entry.name for entry in reopened.transfers_for("gdrive")] == ["b.db"]


def test_same_transfer_under_two_providers_are_kept_apart(tmp_path: Path) -> None:
    store = history.History(path=tmp_path / "history.json")
    store.record_transfer(history.KIND_DOWNLOAD, "/down", "/同一路径", "a.db", "quark")
    store.record_transfer(history.KIND_DOWNLOAD, "/down", "/同一路径", "a.db", "gdrive")

    assert len(store.transfers) == 2
    assert len(store.transfers_for("quark")) == 1
    assert len(store.transfers_for("gdrive")) == 1


def test_legacy_entry_does_not_duplicate_quark_entry(tmp_path: Path) -> None:
    """旧无 provider 记录与夸克新记录视为同一归属，重复访问只累加次数。"""
    store = history.History(path=tmp_path / "history.json")
    store.record_dir(history.PANE_REMOTE, "/旧目录")
    store.record_dir(history.PANE_REMOTE, "/旧目录", "quark")

    assert len(store.dirs) == 1
    assert store.dirs[0].provider == "quark"
    assert store.dirs[0].count == 2
