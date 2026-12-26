"""TUI 在真实 pty 下收到信号或退出时回收子进程。"""

from __future__ import annotations

import fcntl
import os
import pty
import re
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import psutil
import pytest

from .conftest import Sandbox
from .test_gdrive_ops import write_gdrive_config

pytestmark = [pytest.mark.ui, pytest.mark.slow]

ANSI_RE = re.compile(rb"\x1b\[[0-9;?]*[ -/]*[@-~]")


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


class _TuiSession:
    def __init__(self, config_path: Path, env: dict[str, str]) -> None:
        self.master, self.slave = pty.openpty()
        fcntl.ioctl(
            self.slave,
            termios.TIOCSWINSZ,
            struct.pack("HHHH", 40, 160, 0, 0),
        )
        self.initial_attrs = termios.tcgetattr(self.slave)
        self._chunks: list[bytes] = []
        self._stop = threading.Event()
        self._reader = threading.Thread(target=self._drain, daemon=True)
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "websync.cli", "-c", str(config_path)],
            stdin=self.slave,
            stdout=self.slave,
            stderr=self.slave,
            env=env,
            start_new_session=True,
            close_fds=True,
        )
        self._reader.start()
        self.tracked_pids: list[int] = []

    def _drain(self) -> None:
        os.set_blocking(self.master, False)
        while not self._stop.is_set():
            try:
                chunk = os.read(self.master, 65536)
            except BlockingIOError:
                time.sleep(0.01)
                continue
            except OSError:
                break
            if not chunk:
                break
            self._chunks.append(chunk)

    def output(self) -> str:
        return ANSI_RE.sub(b"", b"".join(self._chunks)).decode(
            "utf-8", errors="replace"
        )

    def wait_output(self, text: str, *, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if text.lower() in self.output().lower():
                return
            assert self.proc.poll() is None
            time.sleep(0.02)
        raise AssertionError(f"等待 TUI 输出超时：{text}")

    def wait_child(self, marker: str, *, timeout: float = 5.0) -> list[int]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                children = psutil.Process(self.proc.pid).children(recursive=True)
            except psutil.Error:
                children = []
            matched: list[int] = []
            for child in children:
                try:
                    cmdline = " ".join(child.cmdline())
                except psutil.Error:
                    continue
                if marker in cmdline:
                    matched.append(child.pid)
            if matched:
                self.tracked_pids = [*self.tracked_pids, *matched]
                return matched
            assert self.proc.poll() is None
            time.sleep(0.02)
        raise AssertionError(f"等待子进程超时：{marker}")

    def send(self, data: bytes) -> None:
        os.write(self.master, data)

    def signal(self, signum: int) -> None:
        os.killpg(self.proc.pid, signum)

    def wait_exit(self, *, timeout: float = 3.0) -> tuple[int, float]:
        started = time.monotonic()
        returncode = self.proc.wait(timeout=timeout)
        return returncode, time.monotonic() - started

    def termios_restored(self) -> bool:
        return termios.tcgetattr(self.slave) == self.initial_attrs

    def close(self) -> None:
        self._stop.set()
        if self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                self.proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
        for pid in self.tracked_pids:
            if not _process_alive(pid):
                continue
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        for fd in (self.master, self.slave):
            try:
                os.close(fd)
            except OSError:
                pass
        self._reader.join(timeout=1)


@contextmanager
def _running_tui(config_path: Path, env: dict[str, str]) -> Iterator[_TuiSession]:
    session = _TuiSession(config_path, env)
    try:
        yield session
    finally:
        session.close()


def _tui_env(*, hang_command: str) -> dict[str, str]:
    env = os.environ.copy()
    env["TERM"] = "xterm-256color"
    env["FAKE_RCLONE_HANG"] = "30"
    env["FAKE_RCLONE_HANG_COMMAND"] = hang_command
    return env


@pytest.mark.parametrize(
    ("signum", "expected_code", "expected_message"),
    [
        (signal.SIGINT, 130, "已中断"),
        (signal.SIGTERM, 143, "已终止"),
    ],
)
def test_tui_signal_kills_initial_refresh_child_and_exits(
    sandbox: Sandbox,
    signum: int,
    expected_code: int,
    expected_message: str,
) -> None:
    gconfig = write_gdrive_config(sandbox)
    with _running_tui(gconfig.path, _tui_env(hang_command="lsjson")) as tui:
        children = tui.wait_child("lsjson")
        tui.signal(signum)
        returncode, elapsed = tui.wait_exit(timeout=3.0)
        time.sleep(0.1)
        output = tui.output()

        assert returncode == expected_code
        assert elapsed < 3.0
        assert expected_message in output
        assert "Traceback" not in output
        assert tui.termios_restored()
        _wait_processes_gone(children)


def test_tui_sigterm_kills_hung_upload_worker_and_exits(sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)
    inbox = sandbox.root / "inbox"
    inbox.mkdir()
    (inbox / "upload.txt").write_text("payload", encoding="utf-8")

    with _running_tui(gconfig.path, _tui_env(hang_command="copyto")) as tui:
        tui.wait_output("upload.txt")
        time.sleep(0.2)
        tui.send(b"2")
        time.sleep(0.15)
        tui.send(b"\x1b[B")
        time.sleep(0.15)
        tui.send(b"u")
        children = tui.wait_child("copyto")

        tui.signal(signal.SIGTERM)
        returncode, elapsed = tui.wait_exit(timeout=3.0)
        time.sleep(0.1)
        output = tui.output()

        assert returncode == 143
        assert elapsed < 3.0
        assert "已终止" in output
        assert "Traceback" not in output
        assert tui.termios_restored()
        _wait_processes_gone(children)


def test_tui_quit_kills_hung_initial_refresh_child(sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)
    with _running_tui(gconfig.path, _tui_env(hang_command="lsjson")) as tui:
        children = tui.wait_child("lsjson")
        tui.send(b"q")
        returncode, elapsed = tui.wait_exit(timeout=3.0)
        time.sleep(0.1)
        output = tui.output()

        assert returncode == 0
        assert elapsed < 3.0
        assert "Traceback" not in output
        assert tui.termios_restored()
        _wait_processes_gone(children)
