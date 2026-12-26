"""远端列表解析。"""

from __future__ import annotations

import json

import pytest

from websync import remote
from websync.errors import KIND_VERIFY, WebSyncError

pytestmark = [pytest.mark.fast]


def test_parse_stream_lines() -> None:
    text = "\n".join(
        [
            json.dumps({"file_name": "20261029100147-novel.db", "size": 1713913856, "fid": "a"}),
            json.dumps({"file_name": "readme.md", "size": 12, "fid": "b"}),
        ]
    )

    files = remote.parse_listing(text)

    assert [item.name for item in files] == ["20261029100147-novel.db", "readme.md"]
    assert files[0].size == 1713913856


def test_parse_envelope_form() -> None:
    text = json.dumps(
        {
            "success": True,
            "data": {
                "list": [
                    {"file_name": "20261029100147-system.db", "size": 11108352, "fid": "c"},
                    {"file_name": "子目录", "dir": True},
                ]
            },
        },
        ensure_ascii=False,
    )

    entries = remote.parse_listing(text)

    assert [item.name for item in entries] == ["20261029100147-system.db", "子目录"]
    assert entries[1].is_dir is True


def test_parse_rejects_garbage() -> None:
    with pytest.raises(WebSyncError):
        remote.parse_listing("这不是 JSON")


def test_sorted_entries_puts_directories_first_then_newest() -> None:
    """目录在前，文件按修改时间倒序。"""
    entries = [
        remote.RemoteEntry("旧文件.txt", 1, mtime=1000),
        remote.RemoteEntry("新文件.txt", 5, mtime=3000),
        remote.RemoteEntry("中间文件.txt", 2, mtime=2000),
        remote.RemoteEntry("子目录", 0, is_dir=True),
        remote.RemoteEntry("另一个目录", 0, is_dir=True),
    ]

    picked = remote.sorted_entries(entries)

    assert [item.name for item in picked] == [
        "另一个目录",
        "子目录",
        "新文件.txt",
        "中间文件.txt",
        "旧文件.txt",
    ]


@pytest.mark.parametrize(
    "name",
    ["../evil", "a/b", "a\\b", ".", "..", "", "bad\x01name", "bad\x7fname"],
)
def test_parse_listing_skips_unsafe_remote_names(name: str) -> None:
    text = "\n".join(
        [
            json.dumps({"file_name": name, "size": 1}, ensure_ascii=False),
            json.dumps({"file_name": "合法.txt", "size": 2}, ensure_ascii=False),
        ]
    )

    entries = remote.parse_listing(text)

    assert [entry.name for entry in entries] == ["合法.txt"]


def test_parse_listing_skips_invalid_entry_types_and_keeps_valid() -> None:
    payload = {
        "data": {
            "list": [
                "not-an-object",
                {"file_name": 123, "size": 1},
                {"file_name": "../evil", "size": 1},
                {"file_name": "ok.txt", "size": 2},
            ]
        }
    }

    entries = remote.parse_listing(json.dumps(payload, ensure_ascii=False))

    assert [entry.name for entry in entries] == ["ok.txt"]


def test_parse_listing_returns_empty_when_all_entries_unsafe() -> None:
    text = json.dumps({"file_name": "../evil", "size": 1}, ensure_ascii=False)

    assert remote.parse_listing(text) == []


@pytest.mark.parametrize("name", ["a[1].txt", "x*y?.txt", "普通 文件.txt"])
def test_parse_listing_allows_wildcard_filenames(name: str) -> None:
    text = json.dumps({"file_name": name, "size": 1}, ensure_ascii=False)

    entries = remote.parse_listing(text)

    assert [entry.name for entry in entries] == [name]


def test_parse_listing_rejects_malformed_json_as_verify_error() -> None:
    with pytest.raises(WebSyncError) as caught:
        remote.parse_listing("这不是 JSON")

    assert caught.value.kind == KIND_VERIFY


@pytest.mark.parametrize("name", ["bad\x01", "bad\x1f", "bad\x7f"])
def test_validate_entry_name_rejects_all_control_chars(name: str) -> None:
    with pytest.raises(ValueError):
        remote.validate_entry_name(name)


@pytest.mark.parametrize("name", ["a[1].txt", "x*y?.txt"])
def test_validate_entry_name_allows_wildcard_chars(name: str) -> None:
    assert remote.validate_entry_name(name) == name


@pytest.mark.parametrize("name", ["a*", "q?", "a[1]", "x*y?.txt"])
def test_validate_delete_name_rejects_wildcards(name: str) -> None:
    with pytest.raises(ValueError):
        remote.validate_delete_name(name)


def test_validate_delete_name_rejects_path_escape_too() -> None:
    with pytest.raises(ValueError):
        remote.validate_delete_name("../evil")
