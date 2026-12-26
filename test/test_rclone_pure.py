"""rclone 纯函数：参数拼装、进度解析、错误分类与脱敏。"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from websync.config import GdriveConfig
from websync.errors import KIND_CONFIG, KIND_VERIFY, WebSyncError
from websync.providers import rclone
from websync.transfer import Progress, parse_progress

pytestmark = [pytest.mark.fast]


def _settings(**overrides) -> GdriveConfig:
    base = GdriveConfig(
        remote="gdrive:",
        root="",
        rclone_bin="",
        rclone_config=Path("/tmp/rclone.conf"),
        transfers=4,
        multi_thread_streams=8,
        drive_chunk_size="64M",
        fast_list=True,
        retries=3,
        low_level_retries=10,
        archive_dirs=True,
    )
    return replace(base, **overrides)


def test_build_argv_uses_defaults_and_config_path() -> None:
    argv = rclone.build_rclone_argv("/bin/rclone", "copyto", ["a", "gdrive:x"], _settings())

    assert argv[0] == "/bin/rclone"
    assert argv[1] == "copyto"
    assert argv[2:4] == ["a", "gdrive:x"]
    assert "--config" in argv
    assert argv[argv.index("--config") + 1] == "/tmp/rclone.conf"
    assert argv[argv.index("--transfers") + 1] == "4"
    assert argv[argv.index("--multi-thread-streams") + 1] == "8"
    assert argv[argv.index("--drive-chunk-size") + 1] == "64M"
    assert argv[argv.index("--retries") + 1] == "3"
    assert argv[argv.index("--low-level-retries") + 1] == "10"
    assert "--fast-list" in argv


def test_build_argv_honors_overrides_and_progress() -> None:
    argv = rclone.build_rclone_argv(
        "rclone",
        "copyto",
        ["src", "dst"],
        _settings(
            transfers=2,
            multi_thread_streams=16,
            drive_chunk_size="256M",
            fast_list=False,
            retries=9,
            low_level_retries=20,
        ),
        progress=True,
    )

    assert argv[argv.index("--transfers") + 1] == "2"
    assert argv[argv.index("--multi-thread-streams") + 1] == "16"
    assert argv[argv.index("--drive-chunk-size") + 1] == "256M"
    assert argv[argv.index("--retries") + 1] == "9"
    assert argv[argv.index("--low-level-retries") + 1] == "20"
    assert "--fast-list" not in argv
    assert "--progress" in argv
    assert argv[argv.index("--stats") + 1] == "1s"
    assert "--stats-one-line" in argv


def test_build_argv_can_skip_transfer_flags_for_metadata() -> None:
    argv = rclone.build_rclone_argv(
        "rclone",
        "lsjson",
        ["gdrive:"],
        _settings(),
        include_transfer_flags=False,
    )

    assert "--transfers" not in argv
    assert "--drive-chunk-size" not in argv
    assert "--config" in argv


@pytest.mark.parametrize(
    ("remote", "root", "logical", "expected"),
    [
        ("gdrive:", "", "/", "gdrive:"),
        ("gdrive:", "", "/我的项目/db", "gdrive:我的项目/db"),
        ("gdrive:备份", "", "/db", "gdrive:备份/db"),
        ("gdrive:", "/WebSync", "/db", "gdrive:WebSync/db"),
        ("gdrive:base", "/root", "/a/b", "gdrive:base/root/a/b"),
    ],
)
def test_logical_to_rclone(remote: str, root: str, logical: str, expected: str) -> None:
    settings = _settings(remote=remote, root=root)

    assert rclone.logical_to_rclone(settings, logical) == expected


@pytest.mark.parametrize("logical", ["/a/../b", "/a\\..\\b", "/ok\x01bad"])
def test_logical_to_rclone_rejects_traversal_and_control_as_config_error(logical: str) -> None:
    with pytest.raises(WebSyncError) as caught:
        rclone.logical_to_rclone(_settings(), logical)

    assert caught.value.kind == KIND_CONFIG


@pytest.mark.parametrize(
    ("line", "percent", "speed", "eta"),
    [
        (
            "Transferred:   1.500 MiB / 10.000 MiB, 15%, 2.000 MiB/s, ETA 3m0s",
            15.0,
            "2.000 MiB/s",
            "3m0s",
        ),
        (
            "Transferred: 10 MiB / 10 MiB, 100%, 5 MiB/s, ETA 0s",
            100.0,
            "5 MiB/s",
            "0s",
        ),
        (
            "Transferred: 0 / 10 MiB, -, 0 B/s, ETA -",
            None,
            None,
            None,
        ),
        (
            "Transferred:   \t  1.500 MiB / 10.000 MiB, 15%, 2.000 MiB/s, ETA 3m0s",
            15.0,
            "2.000 MiB/s",
            "3m0s",
        ),
        (
            "Transferred:   1.234 GiB / 2.000 GiB, 61%, 10.500 MiB/s, ETA 1m2s",
            61.0,
            "10.500 MiB/s",
            "1m2s",
        ),
    ],
)
def test_parse_rclone_progress(line: str, percent, speed, eta) -> None:
    parsed = parse_progress(line)

    if percent is None:
        assert parsed is None
        return
    assert parsed == Progress(percent=percent, speed=speed, eta=eta)


@pytest.mark.parametrize(
    ("stderr", "code", "kind"),
    [
        ("couldn't find section in config file for 'gdrive'", rclone.RCLONE_REMOTE_MISSING, "tool"),
        ("directory not found: gdrive:missing", rclone.RCLONE_REMOTE_MISSING, "tool"),
        (
            "oauth2: \"invalid_grant\" \"Token has been expired or revoked.\"",
            rclone.RCLONE_AUTH,
            "tool",
        ),
        (
            "googleapi: Error 400: Token has been expired or revoked., invalid_grant",
            rclone.RCLONE_AUTH,
            "tool",
        ),
        (
            'Failed to create file system for "gdrive:/x": didn\'t find section in config file',
            rclone.RCLONE_REMOTE_MISSING,
            "tool",
        ),
        (
            "googleapi: Error 403: User Rate Limit Exceeded, userRateLimitExceeded",
            rclone.RCLONE_RATE_LIMIT,
            "transfer",
        ),
        (
            "dial tcp 142.250.72.74:443: connect: connection refused",
            rclone.RCLONE_NETWORK,
            "transfer",
        ),
        (
            "googleapi: Error 403: The user's Drive storage quota has been exceeded., storageQuotaExceeded",
            rclone.RCLONE_QUOTA,
            "transfer",
        ),
        ("googleapi: Error 403: User Rate Limit Exceeded (rateLimitExceeded)", rclone.RCLONE_RATE_LIMIT, "transfer"),
        ("429 Too Many Requests", rclone.RCLONE_RATE_LIMIT, "transfer"),
        ("dial tcp: i/o timeout", rclone.RCLONE_NETWORK, "transfer"),
        ("connection refused", rclone.RCLONE_NETWORK, "transfer"),
        ("googleapi: Error 403: storageQuotaExceeded", rclone.RCLONE_QUOTA, "transfer"),
        ("No space left on device", rclone.RCLONE_QUOTA, "transfer"),
        ("corrupted on transfer: md5 differ", rclone.RCLONE_INTEGRITY, "verify"),
        (
            'exec: "rclone": executable file not found in $PATH',
            rclone.RCLONE_NOT_INSTALLED,
            "tool",
        ),
        ("something totally unexpected", rclone.RCLONE_TRANSFER, "transfer"),
    ],
)
def test_classify_rclone_failure(stderr: str, code: str, kind: str) -> None:
    failure = rclone.classify_rclone_failure(stderr, 1)

    assert failure is not None
    assert failure.code == code
    assert failure.kind == kind
    assert failure.summary


def test_classify_success_returns_none() -> None:
    assert rclone.classify_rclone_failure("", 0) is None


def test_failure_guidance_has_executable_steps() -> None:
    config = Path("/proj/config/rclone.conf")
    install = rclone.failure_guidance(
        replace(
            rclone.classify_rclone_failure("x", 1),
            code=rclone.RCLONE_NOT_INSTALLED,
        ),
        remote_name="gdrive",
        config_path=config,
    )
    auth = rclone.failure_guidance(
        rclone.classify_rclone_failure("invalid_grant", 1),
        remote_name="gdrive",
        config_path=config,
    )
    remote = rclone.failure_guidance(
        rclone.classify_rclone_failure("couldn't find section in config file", 1),
        remote_name="gdrive",
        config_path=config,
    )

    assert any("rclone.org/install.sh" in line for line in install)
    assert any("apt" in line for line in install)
    assert any('rclone authorize "drive"' in line for line in auth)
    assert any("rclone config reconnect" in line for line in auth)
    assert any("cluster" not in line and "/proj/config/rclone.conf" in line for line in remote)
    assert any("rclone config --config" in line for line in remote)


def test_parse_listremotes() -> None:
    names = rclone.parse_listremotes("gdrive:\nbackup:\n\n")

    assert names == {"gdrive", "backup"}


def test_parse_lsjson_maps_fields() -> None:
    payload = (
        '[{"Name":"a.txt","Path":"a.txt","Size":12,"IsDir":false,'
        '"ModTime":"2026-01-01T00:00:00Z"},'
        '{"Name":"子目录","Size":0,"IsDir":true,"ModTime":"2026-01-02T00:00:00Z"}]'
    )

    entries = rclone.parse_lsjson(payload)

    assert [entry.name for entry in entries] == ["a.txt", "子目录"]
    assert entries[0].size == 12
    assert entries[0].mtime > 0
    assert entries[1].is_dir is True


def test_parse_lsjson_handles_rfc3339_nano_time() -> None:
    payload = json.dumps(
        [
            {
                "Name": "a.txt",
                "Size": 1,
                "IsDir": False,
                "ModTime": "2026-01-01T00:00:00.123456789Z",
            }
        ]
    )

    entries = rclone.parse_lsjson(payload)

    expected = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp() + 0.123456
    assert entries[0].mtime == pytest.approx(expected, abs=1e-5)


@pytest.mark.parametrize("name", ["../evil", "a/b", "a\\b", ".", "..", "", "bad\x01", "bad\x7f"])
def test_parse_lsjson_skips_unsafe_remote_names_and_keeps_valid(name: str) -> None:
    payload = json.dumps(
        [
            {"Name": name, "Size": 1, "IsDir": False},
            {"Name": "合法.txt", "Size": 2, "IsDir": False},
        ]
    )

    entries = rclone.parse_lsjson(payload)

    assert [entry.name for entry in entries] == ["合法.txt"]


@pytest.mark.parametrize("name", ["a[1].txt", "x*y?.txt"])
def test_parse_lsjson_allows_wildcard_filenames(name: str) -> None:
    payload = json.dumps([{"Name": name, "Size": 1, "IsDir": False}])

    entries = rclone.parse_lsjson(payload)

    assert [entry.name for entry in entries] == [name]


def test_parse_lsjson_skips_invalid_item_types_and_keeps_valid() -> None:
    payload = json.dumps(
        [
            "not-an-object",
            {"Size": 1},
            {"Name": 3, "Size": 1},
            {"Name": "../evil", "Size": 1},
            {"Name": "ok.txt", "Size": 2},
        ]
    )

    entries = rclone.parse_lsjson(payload)

    assert [entry.name for entry in entries] == ["ok.txt"]


@pytest.mark.parametrize("payload", ["not json", "{}"])
def test_parse_lsjson_rejects_malformed_top_level_as_verify_error(payload: str) -> None:
    with pytest.raises(WebSyncError) as caught:
        rclone.parse_lsjson(payload)

    assert caught.value.kind == KIND_VERIFY


def test_redaction_removes_config_and_token_values(tmp_path: Path) -> None:
    config = tmp_path / "rclone.conf"
    config.write_text(
        '[gdrive]\ntype = drive\n'
        'token = {"access_token":"SENTINEL-ACCESS-TOKEN","refresh_token":"SENTINEL-REFRESH"}\n',
        encoding="utf-8",
    )
    values = rclone.sensitive_values(config)
    text = (
        config.read_text(encoding="utf-8")
        + "\nAuthorization: Bearer SENTINEL-BEARER\nCookie: __pus=SENTINEL-COOKIE\n"
    )

    redacted = rclone.redact_rclone_text(text, values)

    assert "SENTINEL-ACCESS-TOKEN" not in redacted
    assert "SENTINEL-REFRESH" not in redacted
    assert "SENTINEL-BEARER" not in redacted
    assert "SENTINEL-COOKIE" not in redacted
    assert "[redacted]" in redacted
