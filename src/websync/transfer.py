"""子进程执行与进度解析。

两个上游工具的进度都只写在 stderr，且用 ``\\r`` 覆盖刷新。
本模块把两条流都收集起来，并按行切分交给回调。
所有外部命令都从这里过，日志因此只有一处。
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from . import log as command_log
from .errors import KIND_TRANSFER, Cancelled, WebSyncError

KUAKE_UPLOAD_RE = re.compile(
    r"上传进度[:：]\s*(?P<pct>\d+)%"
    r"(?:\s*\|\s*速度[:：]\s*(?P<speed>[^|\r\n]*))?"
    r"(?:\s*\|\s*剩余[:：]\s*(?P<eta>[^|\r\n]*))?"
)
GOQUARK_RE = re.compile(
    r"progress\s+(?P<pct>[\d.]+)%(?:\s+(?P<speed>[\d.]+\s*[KMG]iB/s))?"
)
RCLONE_PROGRESS_RE = re.compile(
    r"Transferred:\s*(?P<done>[^/]+?)\s*/\s*(?P<total>[^,]+),\s*"
    r"(?P<pct>\d+(?:\.\d+)?)%"
    r"(?:,\s*(?P<speed>[^,]+))?"
    r"(?:,\s*ETA\s*(?P<eta>[^\r\n]+))?"
)

DEFAULT_TIMEOUT = 300.0
TRANSFER_TIMEOUT = "transfer_timeout"
LINE_SPLIT_RE = re.compile(r"[\r\n]+")


@dataclass(frozen=True)
class Progress:
    percent: float = field(default=0.0)
    speed: str = ""
    eta: str = ""


@dataclass(frozen=True)
class CommandResult:
    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str

    @property
    def combined(self) -> str:
        return f"{self.stdout}\n{self.stderr}"

    @property
    def tail(self) -> str:
        return self.combined.strip()[-400:] or f"退出码 {self.returncode}"


def parse_progress(line: str) -> Progress | None:
    """从一行输出里取进度。认不出就返回 ``None``。"""
    matched = KUAKE_UPLOAD_RE.search(line)
    if matched:
        return Progress(
            percent=float(matched.group("pct")),
            speed=(matched.group("speed") or "").strip(),
            eta=(matched.group("eta") or "").strip(),
        )
    matched = GOQUARK_RE.search(line)
    if matched:
        return Progress(
            percent=float(matched.group("pct")),
            speed=(matched.group("speed") or "").strip(),
        )
    matched = RCLONE_PROGRESS_RE.search(line)
    if matched:
        speed = (matched.group("speed") or "").strip()
        if speed in ("-", ""):
            speed = ""
        eta = (matched.group("eta") or "").strip()
        if eta == "-":
            eta = ""
        return Progress(
            percent=float(matched.group("pct")),
            speed=speed,
            eta=eta,
        )
    return None


_active_processes: set[subprocess.Popen[bytes]] = set()
_abort_listeners: set[Callable[[], None]] = set()


def register_abort_listener(listener: Callable[[], None]) -> None:
    """登记终止通知，供 TUI 在信号清理时先置关闭标记。"""
    _abort_listeners.add(listener)


def unregister_abort_listener(listener: Callable[[], None]) -> None:
    _abort_listeners.discard(listener)


def terminate_active_commands() -> bool:
    """通知终止并杀掉当前所有活跃命令的进程组。

    无锁快照依赖 GIL，可在信号处理器中安全调用；
    只杀进程，不清理调用栈，由各自线程的 finally 收尾。
    返回是否有 UI 监听器接管了退出流程。
    """
    handled = False
    for listener in tuple(_abort_listeners):
        try:
            listener()
        except Exception:
            pass
        else:
            handled = True
    for proc in tuple(_active_processes):
        _kill_process_tree(proc)
    return handled


def _kill_process_tree(proc: subprocess.Popen[bytes]) -> None:
    """杀掉整个子进程组；POSIX 下用 killpg 覆盖继承管道的孙进程。"""
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _kill_process_tree_and_wait(
    proc: subprocess.Popen[bytes], *, timeout: float = 1.0
) -> int:
    """杀掉整个子进程组并等待直接子进程退出，返回实际退出码。"""
    _kill_process_tree(proc)
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            return proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            _kill_process_tree(proc)
    return proc.returncode if proc.returncode is not None else -1


class CancelToken:
    """中断句柄。传输期间绑定当前进程组，取消时整组杀掉。"""

    def __init__(self) -> None:
        self._proc: subprocess.Popen[bytes] | None = None
        self._cancelled = False

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    def bind(self, proc: subprocess.Popen[bytes] | None) -> None:
        self._proc = proc

    def cancel(self) -> None:
        self._cancelled = True
        proc = self._proc
        if proc is not None:
            _kill_process_tree(proc)


def _decode(chunk: bytes) -> str:
    return chunk.decode("utf-8", errors="replace")


def run_command(
    argv: Sequence[str],
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    timeout: float | None = DEFAULT_TIMEOUT,
    on_progress: Callable[[Progress], None] | None = None,
    cancel: CancelToken | None = None,
) -> CommandResult:
    """执行命令，边跑边回报进度。退出码非零不抛错，由调用方判定。"""
    args = list(argv)
    if cancel is not None and cancel.cancelled:
        # 已经中断过就不要再起进程，否则会在用户以为停下之后继续上传
        raise Cancelled()

    begin = command_log.started(args, cwd)
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    out_reader: threading.Thread | None = None
    err_reader: threading.Thread | None = None
    returncode = -1
    timed_out = False
    proc: subprocess.Popen[bytes] | None = None
    try:
        try:
            proc = subprocess.Popen(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(cwd) if cwd else None,
                env=env,
                bufsize=0,
                start_new_session=os.name == "posix",
            )
        except OSError as exc:
            raise WebSyncError(
                KIND_TRANSFER, f"无法启动命令：{args[0]}", problems=[str(exc)]
            ) from exc

        _active_processes.add(proc)

        if cancel is not None:
            cancel.bind(proc)
            if cancel.cancelled:
                _kill_process_tree(proc)

        stdout_pipe = proc.stdout
        stderr_pipe = proc.stderr
        assert stdout_pipe is not None and stderr_pipe is not None

        def pump_stdout() -> None:
            try:
                while True:
                    chunk = stdout_pipe.read(4096)
                    if not chunk:
                        break
                    out_chunks.append(chunk)
            except (OSError, ValueError):
                return

        def pump_stderr() -> None:
            buffer = ""
            try:
                while True:
                    chunk = stderr_pipe.read(4096)
                    if not chunk:
                        break
                    err_chunks.append(chunk)
                    if on_progress is None:
                        continue
                    buffer += _decode(chunk)
                    parts = LINE_SPLIT_RE.split(buffer)
                    buffer = parts.pop()
                    for part in parts:
                        parsed = parse_progress(part)
                        if parsed is not None:
                            on_progress(parsed)
                if on_progress is not None and buffer:
                    parsed = parse_progress(buffer)
                    if parsed is not None:
                        on_progress(parsed)
            except (OSError, ValueError):
                return

        out_reader = threading.Thread(target=pump_stdout, daemon=True)
        err_reader = threading.Thread(target=pump_stderr, daemon=True)
        out_reader.start()
        err_reader.start()

        try:
            returncode = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            returncode = _kill_process_tree_and_wait(proc)
    except BaseException:
        # Ctrl-C、SystemExit 与其它异常都可能打断等待；先回收整个进程组再抛出。
        if proc is not None:
            if proc.poll() is None:
                returncode = _kill_process_tree_and_wait(proc)
            elif proc.returncode is not None:
                returncode = proc.returncode
        raise
    finally:
        if proc is not None:
            _active_processes.discard(proc)
            readers = [
                (reader, stream)
                for reader, stream in ((out_reader, proc.stdout), (err_reader, proc.stderr))
                if reader is not None
            ]
            deadline = time.monotonic() + 1.0
            for reader, _stream in readers:
                remaining = max(0.0, deadline - time.monotonic())
                reader.join(timeout=remaining)
            readers_by_stream = {id(stream): reader for reader, stream in readers}
            for stream in (proc.stdout, proc.stderr):
                # 仍阻塞的 reader 不关闭底层流：对 BufferedReader 跨线程 close 可能继续卡锁。
                if stream is None or stream.closed:
                    continue
                reader = readers_by_stream.get(id(stream))
                if reader is None or not reader.is_alive():
                    try:
                        stream.close()
                    except OSError:
                        pass
            if cancel is not None:
                cancel.bind(None)
            command_log.finished(args, returncode, begin)
        else:
            command_log.finished(args, -1, begin)

    if timed_out:
        raise WebSyncError(
            KIND_TRANSFER,
            f"命令超时：{' '.join(args[:2])}",
            code=TRANSFER_TIMEOUT,
        )

    result = CommandResult(
        argv=tuple(args),
        returncode=returncode,
        stdout=b"".join(out_chunks).decode("utf-8", errors="replace"),
        stderr=b"".join(err_chunks).decode("utf-8", errors="replace"),
    )
    if cancel is not None and cancel.cancelled:
        raise Cancelled()
    return result


def build_env(overrides: dict[str, str], *, base: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(base if base is not None else os.environ)
    env.update(overrides)
    return env
