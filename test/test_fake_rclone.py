"""假 rclone 的参数严格性与输出形状（不经过生产 Provider）。"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from websync.providers import rclone

from .conftest import FAKES

pytestmark = [pytest.mark.fast]

FAKE_RCLONE = FAKES / "rclone.py"
ISO_NANO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{9}Z$")


def _run_fake(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("FAKE_RCLONE_")
    }
    env["FAKE_RCLONE_ROOT"] = str(root)
    return subprocess.run(
        [sys.executable, str(FAKE_RCLONE), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )


@pytest.mark.parametrize(
    "args",
    [
        ("lsjson", "gdrive:", "--bogus"),
        ("lsjson", "gdrive:", "--max-depth"),
        ("lsjson", "gdrive:", "--fast-list=yes"),
        ("copyto", "local.txt", "gdrive:x", "extra"),
        ("copyto", "local.txt"),
        ("lsjson", "gdrive:", "extra"),
        ("no-such-command",),
    ],
)
def test_fake_rclone_rejects_invalid_arguments(tmp_path: Path, args: tuple[str, ...]) -> None:
    result = _run_fake(tmp_path / "remote", *args)

    assert result.returncode != 0
    assert "usage" in result.stderr.lower()


def test_fake_rclone_lists_dotfiles_and_emits_rfc3339nano_mtime(tmp_path: Path) -> None:
    remote = tmp_path / "remote"
    remote.mkdir()
    (remote / ".hidden").write_text("secret", encoding="utf-8")
    (remote / "visible.txt").write_text("hello", encoding="utf-8")

    result = _run_fake(remote, "lsjson", "gdrive:")

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    names = {item["Name"] for item in payload}
    assert names == {".hidden", "visible.txt"}
    assert all(ISO_NANO_RE.match(item["ModTime"]) for item in payload)
    entries = rclone.parse_lsjson(result.stdout)
    assert [entry.name for entry in entries] == [".hidden", "visible.txt"]
    assert all(entry.mtime > 0 for entry in entries)
