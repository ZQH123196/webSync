"""TUI 在 gdrive Provider 下的标题、提示、确认框与帮助。"""

from __future__ import annotations

import asyncio
import time

import pytest
from textual.widgets import DataTable, Static

from websync.app import HelpScreen, UploadConfirmScreen, WebSyncApp

from .conftest import Sandbox
from .test_gdrive_ops import write_gdrive_config

pytestmark = [pytest.mark.ui, pytest.mark.slow]


def _row_index(app: WebSyncApp, table: str, name: str) -> int:
    rows = app.remote_rows if table == "remote" else app.local_rows
    for index, row in enumerate(rows):
        if row.name == name:
            return index
    raise AssertionError(f"{table} 里没有 {name}：{[row.name for row in rows]}")


async def _wait_until(pilot, predicate, *, timeout: float = 5.0) -> None:  # noqa: ANN001
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return
        if time.monotonic() >= deadline:
            raise AssertionError("等待 TUI 条件超时")
        await pilot.pause(0.02)


async def _wait_remote_initialized(pilot, app: WebSyncApp) -> None:  # noqa: ANN001
    await _wait_until(
        pilot,
        lambda: any("远端目录是空的" in line for line in app._log_lines),
    )


def test_gdrive_tui_titles_and_archive_hint(sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)
    folder = sandbox.db_dir / "备份"
    folder.mkdir()
    (folder / "a.txt").write_text("A", encoding="utf-8")

    async def scenario() -> tuple[str, str, str]:
        app = WebSyncApp(gconfig)
        async with app.run_test(size=(160, 40)) as pilot:
            await _wait_remote_initialized(pilot, app)
            app._goto_local(sandbox.db_dir)
            await _wait_until(
                pilot, lambda: any(row.name == "备份" for row in app.local_rows)
            )
            await pilot.press("2")
            app.query_one("#local-table", DataTable).move_cursor(
                row=_row_index(app, "local", "备份")
            )
            await _wait_until(
                pilot,
                lambda: ".tar" in str(app.query_one("#hint-bar", Static).content)
                and "归档" in str(app.query_one("#hint-bar", Static).content),
            )
            return (
                str(app.query_one("#remote-title").content),
                str(app.query_one("#inbox-bar", Static).content),
                str(app.query_one("#hint-bar", Static).content),
            )

    title, bar, hint = asyncio.run(scenario())

    assert "Google Drive" in title
    assert "Google Drive" in bar
    assert ".tar" in hint
    assert "归档" in hint


def test_gdrive_tui_help_and_confirm_mention_rclone(sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)

    async def scenario() -> tuple[str, str]:
        app = WebSyncApp(gconfig)
        async with app.run_test(size=(160, 40)) as pilot:
            await _wait_remote_initialized(pilot, app)
            await pilot.press("question_mark")
            await _wait_until(pilot, lambda: isinstance(app.screen, HelpScreen))
            help_body = str(app.screen.query_one("#help-body", Static).content)
            await pilot.press("escape")
            await _wait_until(pilot, lambda: not isinstance(app.screen, HelpScreen))
            app._goto_local(sandbox.db_dir)
            await _wait_until(
                pilot, lambda: any(row.name == "novel.db" for row in app.local_rows)
            )
            await pilot.press("2")
            app.query_one("#local-table", DataTable).move_cursor(
                row=_row_index(app, "local", "novel.db")
            )
            await _wait_until(
                pilot,
                lambda: "导出快照" in str(app.query_one("#hint-bar", Static).content),
            )
            await pilot.press("u")
            await _wait_until(pilot, lambda: isinstance(app.screen, UploadConfirmScreen))
            confirm_body = str(app.screen.query_one("#confirm-body", Static).content)
            await pilot.press("escape")
            await _wait_until(
                pilot, lambda: not isinstance(app.screen, UploadConfirmScreen)
            )
            return help_body, confirm_body

    help_body, confirm_body = asyncio.run(scenario())

    assert "rclone" in help_body
    assert "归档" in help_body
    assert "Google Drive" in confirm_body
    assert "rclone" in confirm_body
    assert "sqlite3 .backup" in confirm_body


def test_gdrive_tui_non_archive_dir_named_tar_is_not_logged_as_archived(
    sandbox: Sandbox,
) -> None:
    gconfig = write_gdrive_config(sandbox, archive_dirs=False)
    folder = sandbox.db_dir / "x.tar"
    folder.mkdir()
    (folder / "a.txt").write_text("A", encoding="utf-8")

    async def scenario() -> list[str]:
        app = WebSyncApp(gconfig)
        async with app.run_test(size=(160, 40)) as pilot:
            await _wait_remote_initialized(pilot, app)
            app._goto_local(sandbox.db_dir)
            await _wait_until(
                pilot, lambda: any(row.name == "x.tar" for row in app.local_rows)
            )
            await pilot.press("2")
            app.query_one("#local-table", DataTable).move_cursor(
                row=_row_index(app, "local", "x.tar")
            )
            await _wait_until(
                pilot,
                lambda: "x.tar" in str(app.query_one("#hint-bar", Static).content),
            )
            await pilot.press("u")
            await _wait_until(
                pilot,
                lambda: any("x.tar 完成：" in line for line in app._log_lines),
                timeout=10.0,
            )
            return list(app._log_lines)

    lines = asyncio.run(scenario())

    assert any("x.tar 完成：1 个文件" in line for line in lines)
    assert not any("已归档" in line for line in lines)
    assert list(sandbox.remote.glob("*-x.tar/a.txt"))
