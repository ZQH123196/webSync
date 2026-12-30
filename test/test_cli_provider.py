"""非交互 CLI：Provider 切换、新增 upload/download/stat/rm 与退出码。"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest
from typer.testing import CliRunner

from websync.cli import app

from .conftest import Sandbox
from .test_gdrive_ops import PREFIX, write_gdrive_config

pytestmark = [pytest.mark.fast]

RUNNER = CliRunner()


def _lines(output: str) -> list[dict]:
    return [json.loads(line) for line in output.splitlines() if line.strip()]


def test_cli_gdrive_upload_stat_download_rm_json(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)
    local = sandbox.db_dir / "note.txt"
    local.write_text("内容", encoding="utf-8")

    uploaded = RUNNER.invoke(
        app,
        [
            "-c",
            str(gconfig.path),
            "upload",
            str(local),
            "--prefix",
            PREFIX,
            "--json",
        ],
    )
    assert uploaded.exit_code == 0, uploaded.output
    payload = _lines(uploaded.output)[0]
    name = f"{PREFIX}-note.txt"
    assert payload["name"] == name
    assert payload["size"] == local.stat().st_size
    assert payload["archived"] is False
    assert (sandbox.remote / name).read_text(encoding="utf-8") == "内容"

    stat = RUNNER.invoke(app, ["-c", str(gconfig.path), "stat", name, "--json"])
    assert stat.exit_code == 0, stat.output
    info = _lines(stat.output)[0]
    assert info["name"] == name
    assert info["size"] == local.stat().st_size
    assert info["dir"] is False

    target = sandbox.root / "downloads"
    download = RUNNER.invoke(
        app,
        [
            "-c",
            str(gconfig.path),
            "download",
            name,
            "--to",
            str(target),
            "--json",
        ],
    )
    assert download.exit_code == 0, download.output
    fetched = _lines(download.output)[0]
    assert fetched["name"] == name
    assert fetched["path"] == str(target / name)
    assert fetched["sha256_verified"] is True
    assert fetched["extracted"] is False
    assert (target / name).read_text(encoding="utf-8") == "内容"

    removed = RUNNER.invoke(app, ["-c", str(gconfig.path), "rm", name, "--json"])
    assert removed.exit_code == 0, removed.output
    assert _lines(removed.output)[0] == {
        "name": name,
        "deleted": True,
        "recursive": False,
        "sidecar_deleted": True,
    }
    assert not (sandbox.remote / name).exists()
    assert not (sandbox.remote / f"{name}.sha256").exists()


def test_cli_gdrive_upload_directory_archive_and_extract(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)
    folder = sandbox.db_dir / "备份"
    (folder / "子目录").mkdir(parents=True)
    (folder / "a.txt").write_text("A", encoding="utf-8")
    (folder / "子目录" / "b.txt").write_text("B", encoding="utf-8")

    uploaded = RUNNER.invoke(
        app,
        [
            "-c",
            str(gconfig.path),
            "upload",
            str(folder),
            "--prefix",
            PREFIX,
            "--json",
        ],
    )
    assert uploaded.exit_code == 0, uploaded.output
    archive_name = f"{PREFIX}-备份.tar"
    archive_payload = _lines(uploaded.output)[0]
    assert archive_payload["name"] == archive_name
    assert archive_payload["archived"] is True

    download = RUNNER.invoke(
        app,
        [
            "-c",
            str(gconfig.path),
            "download",
            archive_name,
            "--to",
            str(sandbox.root / "inbox"),
            "--json",
        ],
    )
    assert download.exit_code == 0, download.output
    result = _lines(download.output)[0]
    assert result["extracted"] is True
    assert result["sha256_verified"] is True
    extracted = Path(result["path"])
    assert (extracted / "a.txt").read_text(encoding="utf-8") == "A"
    assert (extracted / "子目录" / "b.txt").read_text(encoding="utf-8") == "B"


def test_cli_gdrive_no_archive_upload_per_file(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)
    folder = sandbox.db_dir / "备份"
    folder.mkdir()
    (folder / "a.txt").write_text("A", encoding="utf-8")

    result = RUNNER.invoke(
        app,
        [
            "-c",
            str(gconfig.path),
            "upload",
            str(folder),
            "--prefix",
            PREFIX,
            "--no-archive",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    payload = _lines(result.output)[0]
    assert payload["name"] == "a.txt"
    assert payload["archived"] is False
    assert (sandbox.remote / f"{PREFIX}-备份" / "a.txt").is_file()


def test_cli_errors_use_expected_exit_codes(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)
    cfg = ["-c", str(gconfig.path)]

    missing_upload = RUNNER.invoke(app, [*cfg, "upload", str(sandbox.root / "absent")])
    assert missing_upload.exit_code == 1

    for bad_prefix in ("abc", ""):
        rejected_prefix = RUNNER.invoke(
            app,
            [*cfg, "upload", str(sandbox.db_dir / "system.db"), "--prefix", bad_prefix],
        )
        assert rejected_prefix.exit_code == 2, bad_prefix

    for bad_to in ("", "no-slash", "/a\\b", "/a/../b"):
        rejected_to = RUNNER.invoke(
            app,
            [*cfg, "upload", str(sandbox.db_dir / "system.db"), "--to", bad_to],
        )
        assert rejected_to.exit_code == 2, bad_to

    missing_stat = RUNNER.invoke(app, [*cfg, "stat", "absent.bin"])
    assert missing_stat.exit_code == 1

    missing_download = RUNNER.invoke(app, [*cfg, "download", "absent.bin"])
    assert missing_download.exit_code == 1

    missing_rm = RUNNER.invoke(app, [*cfg, "rm", "absent.bin"])
    assert missing_rm.exit_code == 1

    for bad in ("..", "a*", "q?", "a[1]", "sub/dir"):
        rejected = RUNNER.invoke(app, [*cfg, "rm", bad])
        assert rejected.exit_code == 2, bad

    (sandbox.remote / "旧目录").mkdir()
    (sandbox.remote / "旧目录" / "x.txt").write_text("x", encoding="utf-8")
    refused = RUNNER.invoke(app, [*cfg, "rm", "旧目录"])
    assert refused.exit_code == 2
    removed = RUNNER.invoke(app, [*cfg, "rm", "旧目录", "--recursive"])
    assert removed.exit_code == 0
    assert not (sandbox.remote / "旧目录").exists()

    bad_provider = RUNNER.invoke(app, [*cfg, "--provider", "bogus", "ls"])
    assert bad_provider.exit_code == 2


@pytest.mark.parametrize(
    "bad_to",
    [" /ok", "\t/ok", "/ok\x1c", "/ok\n", " /a/../b", "/a/.."],
)
def test_cli_upload_to_rejects_untrimmed_and_unsafe_dirs(
    config, sandbox: Sandbox, bad_to: str
) -> None:
    """upload --to 按原值严格校验：空白前缀、控制字符与 .. 都按配置错误退出。"""
    gconfig = write_gdrive_config(sandbox)

    result = RUNNER.invoke(
        app,
        [
            "-c",
            str(gconfig.path),
            "upload",
            str(sandbox.db_dir / "system.db"),
            "--prefix",
            PREFIX,
            "--to",
            bad_to,
        ],
    )

    assert result.exit_code == 2, (bad_to, result.output)


def test_cli_upload_to_accepts_strict_valid_path(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)

    result = RUNNER.invoke(
        app,
        [
            "-c",
            str(gconfig.path),
            "upload",
            str(sandbox.db_dir / "system.db"),
            "--prefix",
            PREFIX,
            "--to",
            "/ok",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    assert (sandbox.remote / "ok" / f"{PREFIX}-system.db").is_file()


def test_cli_invalid_provider_in_config_exits_two(tmp_path: Path, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)
    text = gconfig.path.read_text(encoding="utf-8").replace(
        'provider = "gdrive"', 'provider = "unknown"'
    )
    gconfig.path.write_text(text, encoding="utf-8")

    result = RUNNER.invoke(app, ["-c", str(gconfig.path), "ls"])

    assert result.exit_code == 2


def test_cli_provider_override_gdrive_on_quark_config(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)
    text = gconfig.path.read_text(encoding="utf-8").replace(
        'provider = "gdrive"', 'provider = "quark"'
    )
    gconfig.path.write_text(text, encoding="utf-8")
    (sandbox.remote / "remote.txt").write_text("x", encoding="utf-8")

    ls = RUNNER.invoke(
        app,
        ["-c", str(gconfig.path), "--provider", "gdrive", "ls", "--json"],
    )
    upload = RUNNER.invoke(
        app,
        [
            "-c",
            str(gconfig.path),
            "--provider",
            "gdrive",
            "upload",
            str(sandbox.db_dir / "system.db"),
            "--prefix",
            PREFIX,
            "--json",
        ],
    )

    assert ls.exit_code == 0, ls.output
    assert any(item["name"] == "remote.txt" for item in _lines(ls.output))
    assert upload.exit_code == 0, upload.output
    assert (sandbox.remote / f"{PREFIX}-system.db").is_file()


def test_cli_provider_override_quark_on_gdrive_config(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)
    (sandbox.remote / "quark.txt").write_text("x", encoding="utf-8")

    result = RUNNER.invoke(
        app,
        ["-c", str(gconfig.path), "--provider", "quark", "ls", "--json"],
    )

    assert result.exit_code == 0, result.output
    assert any(item["name"] == "quark.txt" for item in _lines(result.output))


def test_cli_quark_stat_and_rm(config, sandbox: Sandbox) -> None:
    (sandbox.remote / "old.txt").write_text("x", encoding="utf-8")

    stat = RUNNER.invoke(
        app, ["-c", str(config.path), "stat", "old.txt", "--json"]
    )
    removed = RUNNER.invoke(app, ["-c", str(config.path), "rm", "old.txt", "--json"])

    assert stat.exit_code == 0, stat.output
    assert _lines(stat.output)[0]["name"] == "old.txt"
    assert removed.exit_code == 0, removed.output
    assert not (sandbox.remote / "old.txt").exists()

    for bad in ("a*", "q?", "a[1]"):
        rejected = RUNNER.invoke(app, ["-c", str(config.path), "rm", bad])
        assert rejected.exit_code == 2, bad


def test_cli_doctor_json_for_gdrive_contains_hints(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)
    sandbox.remote.joinpath("x").write_text("x", encoding="utf-8")

    result = RUNNER.invoke(app, ["-c", str(gconfig.path), "doctor", "--json"])

    assert result.exit_code == 0, result.output
    rows = _lines(result.output)
    names = {row["name"] for row in rows}
    assert {"rclone", "rclone 版本", "rclone 配置", "rclone remote", "远端目录"} <= names
    assert all({"name", "ok", "detail", "scope", "hint"} <= set(row) for row in rows)


def test_cli_doctor_gdrive_missing_rclone_exits_one_with_guidance(
    config, sandbox: Sandbox, monkeypatch
) -> None:
    gconfig = write_gdrive_config(sandbox)
    empty = sandbox.root / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.setenv("HOME", str(sandbox.home))

    result = RUNNER.invoke(app, ["-c", str(gconfig.path), "doctor"])

    assert result.exit_code == 1
    assert "rclone.org/install.sh" in result.output
    assert "apt" in result.output


def test_cli_steps_for_gdrive_uses_config_paths(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)

    result = RUNNER.invoke(app, ["-c", str(gconfig.path), "steps"])

    assert result.exit_code == 0, result.output
    assert "Google Drive" in result.output
    assert str(gconfig.gdrive.rclone_config) in result.output
    assert "--provider gdrive" in result.output
    assert "upload" in result.output and "download" in result.output
    assert "archive_dirs" in result.output


def test_cli_quark_upload_download_stat_rm(config, sandbox: Sandbox) -> None:
    local = sandbox.db_dir / "novel.db"
    cfg = ["-c", str(config.path)]

    uploaded = RUNNER.invoke(
        app, [*cfg, "upload", str(local), "--prefix", PREFIX, "--json"]
    )
    assert uploaded.exit_code == 0, uploaded.output
    name = f"{PREFIX}-novel.db"
    assert _lines(uploaded.output)[0]["name"] == name

    stat = RUNNER.invoke(app, [*cfg, "stat", name, "--json"])
    assert stat.exit_code == 0, stat.output
    assert _lines(stat.output)[0]["dir"] is False

    target = sandbox.root / "inbox"
    download = RUNNER.invoke(
        app, [*cfg, "download", name, "--to", str(target), "--json"]
    )
    assert download.exit_code == 0, download.output
    fetched = _lines(download.output)[0]
    assert fetched["sha256_verified"] is True
    assert (target / name).is_file()

    removed = RUNNER.invoke(app, [*cfg, "rm", name, "--json"])
    assert removed.exit_code == 0, removed.output
    assert not (sandbox.remote / name).exists()


def _process_alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    except OSError:
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True
    state = stat.rsplit(")", 1)[1].split()[0]
    return state != "Z"


def _wait_processes_gone(pids: list[int], *, timeout: float = 1.5) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not any(_process_alive(pid) for pid in pids):
            return
        time.sleep(0.02)
    assert not any(_process_alive(pid) for pid in pids)


def _force_kill_processes(pids: list[int]) -> None:
    for pid in pids:
        if not _process_alive(pid):
            continue
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


@pytest.mark.parametrize(
    ("signum", "expected_code", "expected_message"),
    [
        (signal.SIGINT, 130, "已中断"),
        (signal.SIGTERM, 143, "已终止"),
    ],
)
def test_cli_signal_kills_child_group_and_exits_cleanly(
    sandbox: Sandbox,
    signum: int,
    expected_code: int,
    expected_message: str,
) -> None:
    gconfig = write_gdrive_config(sandbox)
    env = os.environ.copy()
    env["FAKE_RCLONE_HANG"] = "10"
    env["FAKE_RCLONE_HANG_COMMAND"] = "lsjson"
    proc = subprocess.Popen(
        [sys.executable, "-m", "websync.cli", "-c", str(gconfig.path), "ls"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    child_pids: list[int] = []
    try:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            try:
                children = psutil.Process(proc.pid).children(recursive=True)
            except psutil.Error:
                children = []
            for child in children:
                try:
                    cmdline = " ".join(child.cmdline())
                except psutil.Error:
                    continue
                if "lsjson" in cmdline:
                    child_pids.append(child.pid)
            if child_pids:
                break
            assert proc.poll() is None, proc.communicate(timeout=1)
            time.sleep(0.02)
        assert child_pids, "CLI 未启动挂起的 rclone lsjson"

        started = time.monotonic()
        os.killpg(proc.pid, signum)
        _stdout, stderr = proc.communicate(timeout=2.5)
        elapsed = time.monotonic() - started
        output = stderr.decode("utf-8", errors="replace")

        assert proc.returncode == expected_code
        assert expected_message in output
        assert "Traceback" not in output
        assert elapsed < 2.0
        _wait_processes_gone(child_pids)
        log_text = (sandbox.root / "cache/websync/logs/websync.log").read_text(
            encoding="utf-8"
        )
        assert "rc=-9" in log_text
        assert "rc=-1" not in log_text
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
        _force_kill_processes(child_pids)


def test_cli_wildcard_filename_upload_stat_download_and_rm_rejected(
    config, sandbox: Sandbox
) -> None:
    gconfig = write_gdrive_config(sandbox)
    local = sandbox.db_dir / "a[1].txt"
    local.write_text("通配符内容", encoding="utf-8")
    cfg = ["-c", str(gconfig.path)]

    uploaded = RUNNER.invoke(
        app, [*cfg, "upload", str(local), "--prefix", PREFIX, "--json"]
    )
    assert uploaded.exit_code == 0, uploaded.output
    name = f"{PREFIX}-a[1].txt"
    assert _lines(uploaded.output)[0]["name"] == name

    stat = RUNNER.invoke(app, [*cfg, "stat", name, "--json"])
    assert stat.exit_code == 0, stat.output
    assert _lines(stat.output)[0]["name"] == name

    target = sandbox.root / "inbox"
    download = RUNNER.invoke(
        app, [*cfg, "download", name, "--to", str(target), "--json"]
    )
    assert download.exit_code == 0, download.output
    assert (target / name).read_text(encoding="utf-8") == "通配符内容"

    removed = RUNNER.invoke(app, [*cfg, "rm", name])
    assert removed.exit_code == 2
    assert (sandbox.remote / name).is_file()


def test_cli_quark_rm_deletes_sidecar_and_keep_sidecar_preserves_it(
    config, sandbox: Sandbox
) -> None:
    cfg = ["-c", str(config.path)]
    name = f"{PREFIX}-novel.db"
    sidecar = f"{name}.sha256"
    (sandbox.remote / name).write_text("main", encoding="utf-8")
    (sandbox.remote / sidecar).write_text("digest  x\n", encoding="utf-8")

    removed = RUNNER.invoke(app, [*cfg, "rm", name, "--json"])
    assert removed.exit_code == 0, removed.output
    assert _lines(removed.output)[0] == {
        "name": name,
        "deleted": True,
        "recursive": False,
        "sidecar_deleted": True,
    }
    assert not (sandbox.remote / name).exists()
    assert not (sandbox.remote / sidecar).exists()

    kept_name = f"{PREFIX}-system.db"
    kept_sidecar = f"{kept_name}.sha256"
    (sandbox.remote / kept_name).write_text("main", encoding="utf-8")
    (sandbox.remote / kept_sidecar).write_text("digest  x\n", encoding="utf-8")

    kept = RUNNER.invoke(app, [*cfg, "rm", kept_name, "--keep-sidecar", "--json"])
    assert kept.exit_code == 0, kept.output
    assert _lines(kept.output)[0] == {
        "name": kept_name,
        "deleted": True,
        "recursive": False,
        "sidecar_deleted": False,
    }
    assert not (sandbox.remote / kept_name).exists()
    assert (sandbox.remote / kept_sidecar).is_file()

    sha_name = f"{PREFIX}-other.db.sha256"
    (sandbox.remote / sha_name).write_text("digest  x\n", encoding="utf-8")
    (sandbox.remote / f"{sha_name}.sha256").write_text("nested\n", encoding="utf-8")
    only_sha = RUNNER.invoke(app, [*cfg, "rm", sha_name, "--json"])
    assert only_sha.exit_code == 0, only_sha.output
    assert _lines(only_sha.output)[0]["sidecar_deleted"] is False
    assert not (sandbox.remote / sha_name).exists()
    assert (sandbox.remote / f"{sha_name}.sha256").is_file()


def test_cli_quark_rm_recursive_directory_keeps_named_sidecar(
    config, sandbox: Sandbox
) -> None:
    folder = sandbox.remote / "20260101000000-备份"
    folder.mkdir(parents=True)
    (folder / "a.txt").write_text("A", encoding="utf-8")
    sidecar = sandbox.remote / f"{folder.name}.sha256"
    sidecar.write_text("digest  x\n", encoding="utf-8")

    removed = RUNNER.invoke(
        app, ["-c", str(config.path), "rm", folder.name, "--recursive", "--json"]
    )

    assert removed.exit_code == 0, removed.output
    assert _lines(removed.output)[0]["sidecar_deleted"] is False
    assert not folder.exists()
    assert sidecar.is_file()


def test_cli_quark_archive_flag_and_default_false(config, sandbox: Sandbox) -> None:
    folder = sandbox.db_dir / "备份"
    (folder / "子目录").mkdir(parents=True)
    (folder / "a.txt").write_text("A", encoding="utf-8")
    (folder / "子目录" / "b.txt").write_text("B", encoding="utf-8")
    cfg = ["-c", str(config.path)]

    per_file = RUNNER.invoke(
        app, [*cfg, "upload", str(folder), "--prefix", PREFIX, "--json"]
    )
    assert per_file.exit_code == 0, per_file.output
    payload = _lines(per_file.output)[0]
    assert payload["name"] == "a.txt"
    assert payload["archived"] is False
    assert not (sandbox.remote / f"{PREFIX}-备份.tar").exists()
    assert (sandbox.remote / f"{PREFIX}-备份" / "子目录" / "b.txt").is_file()

    archived = RUNNER.invoke(
        app,
        [*cfg, "upload", str(folder), "--prefix", PREFIX, "--archive", "--json"],
    )
    assert archived.exit_code == 0, archived.output
    archive_name = f"{PREFIX}-备份.tar"
    archive_payload = _lines(archived.output)[0]
    assert archive_payload["name"] == archive_name
    assert archive_payload["archived"] is True
    assert (sandbox.remote / archive_name).is_file()
    assert (sandbox.remote / f"{archive_name}.sha256").is_file()

    download = RUNNER.invoke(
        app,
        [*cfg, "download", archive_name, "--to", str(sandbox.root / "inbox"), "--json"],
    )
    assert download.exit_code == 0, download.output
    result = _lines(download.output)[0]
    assert result["extracted"] is True
    assert result["sha256_verified"] is True
    extracted = Path(result["path"])
    assert (extracted / "a.txt").read_text(encoding="utf-8") == "A"
    assert (extracted / "子目录" / "b.txt").read_text(encoding="utf-8") == "B"


def test_cli_quark_archive_enabled_by_config(config, sandbox: Sandbox) -> None:
    config.path.write_text(
        config.path.read_text(encoding="utf-8")
        + "\n[providers.quark]\narchive_dirs = true\n",
        encoding="utf-8",
    )
    folder = sandbox.db_dir / "备份"
    folder.mkdir()
    (folder / "a.txt").write_text("A", encoding="utf-8")

    result = RUNNER.invoke(
        app,
        [
            "-c", str(config.path),
            "upload", str(folder),
            "--prefix", PREFIX,
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    payload = _lines(result.output)[0]
    assert payload["name"] == f"{PREFIX}-备份.tar"
    assert payload["archived"] is True
    assert (sandbox.remote / f"{PREFIX}-备份.tar").is_file()
