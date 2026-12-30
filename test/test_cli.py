"""命令行入口的退出码与输出形状。"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from websync.cli import app

from .conftest import Sandbox

pytestmark = [pytest.mark.fast]

RUNNER = CliRunner()

MAIN = "20260101000000-novel.db"


def _seed(sandbox: Sandbox) -> None:
    target = sandbox.remote / MAIN
    shutil.copyfile(sandbox.db_dir / "novel.db", target)
    (sandbox.remote / f"{MAIN}.sha256").write_text("deadbeef  x\n", encoding="utf-8")


def test_ls_lists_snapshots_newest_first(config, sandbox: Sandbox) -> None:
    _seed(sandbox)
    (sandbox.remote / "20250101000000-system.db").write_bytes(b"old")

    result = RUNNER.invoke(app, ["-c", str(config.path), "ls"])

    assert result.exit_code == 0
    lines = [line for line in result.output.splitlines() if line.strip()]
    assert MAIN in lines[0]
    assert "20250101000000-system.db" in lines[-1]


def test_ls_json_is_line_delimited(config, sandbox: Sandbox) -> None:
    _seed(sandbox)

    result = RUNNER.invoke(app, ["-c", str(config.path), "ls", "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.output.splitlines()[0])
    assert payload["name"] == MAIN


def test_missing_config_exits_with_two(tmp_path: Path) -> None:
    result = RUNNER.invoke(app, ["-c", str(tmp_path / "absent.toml"), "ls"])

    assert result.exit_code == 2
    assert "websync init" in result.output


def test_upload_merge_uses_exact_target_and_json_names(config, sandbox: Sandbox) -> None:
    folder = sandbox.db_dir / "run"
    (folder / "01_audio").mkdir(parents=True)
    (folder / "01_audio" / "a.txt").write_text("A", encoding="utf-8")

    result = RUNNER.invoke(
        app,
        [
            "-c", str(config.path), "upload", str(folder),
            "--to", "/项目/book/zh-Hans/tts-single/run1",
            "--no-archive", "--merge", "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output.splitlines()[0])
    assert payload["name"] == "01_audio/a.txt"
    assert (sandbox.remote / "项目/book/zh-Hans/tts-single/run1/01_audio/a.txt").is_file()


def test_upload_merge_rejects_file_and_archive(config, sandbox: Sandbox) -> None:
    file_result = RUNNER.invoke(
        app,
        ["-c", str(config.path), "upload", str(sandbox.db_dir / "novel.db"), "--merge"],
    )
    assert file_result.exit_code == 2

    folder = sandbox.db_dir / "run"
    folder.mkdir()
    (folder / "a.txt").write_text("A", encoding="utf-8")
    archive_result = RUNNER.invoke(
        app,
        ["-c", str(config.path), "upload", str(folder), "--to", "/项目/run", "--archive", "--merge"],
    )
    assert archive_result.exit_code == 2


def test_doctor_for_pull_ignores_missing_sqlite3(
    config, sandbox: Sandbox, monkeypatch
) -> None:
    """只拉库的机子没有 sqlite3 也不该被判失败。"""
    from websync import tools

    real_detect = tools.detect

    def without_sqlite3(name: str, explicit: str = ""):  # noqa: ANN202
        if name == tools.SQLITE3:
            return None
        return real_detect(name, explicit)

    monkeypatch.setattr(tools, "detect", without_sqlite3)

    result = RUNNER.invoke(app, ["-c", str(config.path), "doctor", "--for", "pull"])

    assert result.exit_code == 0


def test_doctor_rejects_unknown_scope(config) -> None:
    result = RUNNER.invoke(app, ["-c", str(config.path), "doctor", "--for", "sideways"])

    assert result.exit_code == 2


def test_init_refuses_to_overwrite(tmp_path: Path) -> None:
    target = tmp_path / "conf" / "config.toml"
    first = RUNNER.invoke(app, ["-c", str(target), "init"])
    second = RUNNER.invoke(app, ["-c", str(target), "init"])

    assert first.exit_code == 0
    assert second.exit_code == 2


def test_steps_prints_flow_with_configured_paths(config, sandbox: Sandbox) -> None:
    result = RUNNER.invoke(app, ["-c", str(config.path), "steps"])

    assert result.exit_code == 0
    assert "推库（本机 → 网盘）" in result.output
    assert "拉库（网盘 → 本机）" in result.output
    assert str(sandbox.db_dir) in result.output


def test_upload_single_path_json_shape_remains_compatible(
    config, sandbox: Sandbox
) -> None:
    local = sandbox.db_dir / "a.txt"
    local.write_text("A", encoding="utf-8")

    result = RUNNER.invoke(
        app,
        [
            "-c", str(config.path), "upload", str(local),
            "--prefix", "20260101000000", "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    lines = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    assert len(lines) == 1
    assert set(lines[0]) == {"name", "size", "sha256", "archived"}
    assert lines[0]["name"] == "20260101000000-a.txt"
    assert lines[0]["archived"] is False


def test_upload_multiple_paths_share_batch_prefix_and_line_json(
    config, sandbox: Sandbox
) -> None:
    first = sandbox.db_dir / "a.txt"
    second = sandbox.db_dir / "b.txt"
    first.write_text("A", encoding="utf-8")
    second.write_text("B", encoding="utf-8")

    result = RUNNER.invoke(
        app,
        [
            "-c", str(config.path), "upload",
            str(first), str(second), "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    lines = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    assert len(lines) == 2
    names = [line["name"] for line in lines]
    prefixes = [name.split("-", 1)[0] for name in names]
    assert prefixes[0] == prefixes[1]
    assert len(prefixes[0]) == 14 and prefixes[0].isdigit()
    assert names == [f"{prefixes[0]}-a.txt", f"{prefixes[0]}-b.txt"]
    assert all(set(line) == {"name", "size", "sha256", "archived"} for line in lines)
    assert (sandbox.remote / names[0]).is_file()
    assert (sandbox.remote / names[1]).is_file()


def test_upload_multiple_paths_honor_explicit_prefix(
    config, sandbox: Sandbox
) -> None:
    first = sandbox.db_dir / "a.txt"
    second = sandbox.db_dir / "b.txt"
    first.write_text("A", encoding="utf-8")
    second.write_text("B", encoding="utf-8")

    result = RUNNER.invoke(
        app,
        [
            "-c", str(config.path), "upload",
            str(first), str(second),
            "--prefix", "20260101000000", "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    lines = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    assert [line["name"] for line in lines] == [
        "20260101000000-a.txt",
        "20260101000000-b.txt",
    ]


def test_upload_multiple_paths_partial_failure_reports_success_and_exits_nonzero(
    config, sandbox: Sandbox
) -> None:
    good = sandbox.db_dir / "good.txt"
    good.write_text("ok", encoding="utf-8")
    missing = sandbox.root / "missing.txt"

    result = RUNNER.invoke(
        app,
        [
            "-c", str(config.path), "upload",
            str(good), str(missing), "--json",
        ],
    )

    assert result.exit_code == 1
    lines = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    assert len(lines) == 1
    name = lines[0]["name"]
    assert name.endswith("-good.txt")
    assert (sandbox.remote / name).is_file()
    assert "missing.txt" in result.stderr
    assert "已成功 1 项" in result.stderr
    assert name in result.stderr


def test_upload_multiple_paths_invalid_prefix_rejected_before_any_upload(
    config, sandbox: Sandbox
) -> None:
    first = sandbox.db_dir / "a.txt"
    second = sandbox.db_dir / "b.txt"
    first.write_text("A", encoding="utf-8")
    second.write_text("B", encoding="utf-8")

    result = RUNNER.invoke(
        app,
        [
            "-c", str(config.path), "upload",
            str(first), str(second), "--prefix", "bad", "--json",
        ],
    )

    assert result.exit_code == 2
    assert list(sandbox.remote.glob("*-a.txt")) == []
    assert list(sandbox.remote.glob("*-b.txt")) == []
