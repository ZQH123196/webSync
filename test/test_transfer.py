"""进度行解析与子进程读取。"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from websync.errors import KIND_TRANSFER, Cancelled, WebSyncError
from websync.transfer import (
    TRANSFER_TIMEOUT,
    CancelToken,
    Progress,
    parse_progress,
    run_command,
)

pytestmark = [pytest.mark.fast]


@pytest.mark.parametrize(
    ("line", "percent"),
    [
        ("上传进度: 37% | 速度: 3.90 MB/s | 剩余: 4m19s", 37.0),
        ("上传进度: 100% | 速度: 17.82 MB/s | 剩余: 0s", 100.0),
        ("上传进度: 1% | 速度: 1.93 MB/s | 剩余: 13m57s", 1.0),
    ],
)
def test_parse_kuake_progress(line: str, percent: float) -> None:
    parsed = parse_progress(line)

    assert parsed is not None
    assert parsed.percent == percent


def test_parse_kuake_progress_keeps_speed_and_eta() -> None:
    parsed = parse_progress("上传进度: 37% | 速度: 3.90 MB/s | 剩余: 4m19s")

    assert parsed == Progress(percent=37.0, speed="3.90 MB/s", eta="4m19s")


def test_parse_goquark_progress() -> None:
    parsed = parse_progress("progress 71.0%  44.14 MiB/s")

    assert parsed is not None
    assert parsed.percent == 71.0
    assert parsed.speed == "44.14 MiB/s"


@pytest.mark.parametrize("line", ["", "OK path=/tmp/a size=1", "下载失败: 超过文件下载大小限制"])
def test_parse_progress_ignores_unrelated_lines(line: str) -> None:
    assert parse_progress(line) is None


def test_run_command_splits_progress_on_carriage_return() -> None:
    seen: list[Progress] = []
    script = (
        "import sys;"
        "sys.stderr.write('progress 10.0%  1.00 MiB/s\\rprogress 50.0%  2.00 MiB/s\\r');"
        "sys.stdout.write('done');"
    )

    result = run_command([sys.executable, "-c", script], on_progress=seen.append)

    assert result.returncode == 0
    assert result.stdout.strip() == "done"
    assert [item.percent for item in seen] == [10.0, 50.0]


# 真 kuake v1.5.0 上传成功后 stdout 的实际形状（2026-10-29 实测捕获）
REAL_OK_ENVELOPE = (
    '{"success": true, "code": "OK", "message": "上传完成（秒传）", "data": '
    '{"fid": "7a7df7618e3847bf80854ce35c0eee87", "finish": true, "md5": "5a5ede98", '
    '"obj_key": "09a14e90", "sha1": "ef91cb51", "size": 1713913856, "task_id": "96489ce1"}}'
)

REAL_SKIPPED_ENVELOPE = (
    '{"success": true, "code": "SKIPPED", "message": "文件已存在，跳过上传"}'
)


def test_real_ok_envelope_passes_verification() -> None:
    from websync.providers.quark import require_upload_ok

    require_upload_ok(REAL_OK_ENVELOPE, 1713913856, "20261029100147-novel.db")


def test_real_ok_envelope_with_wrong_size_is_rejected() -> None:
    from websync.errors import WebSyncError
    from websync.providers.quark import require_upload_ok

    with pytest.raises(WebSyncError):
        require_upload_ok(REAL_OK_ENVELOPE, 1, "20261029100147-novel.db")


def test_real_skipped_envelope_is_rejected_despite_success_true() -> None:
    from websync.errors import KIND_VERIFY, WebSyncError
    from websync.providers.quark import require_upload_ok

    with pytest.raises(WebSyncError) as caught:
        require_upload_ok(REAL_SKIPPED_ENVELOPE, 11108352, "20261029100147-system.db")

    assert caught.value.kind == KIND_VERIFY


def test_run_command_reports_missing_binary_as_websync_error() -> None:
    from websync.errors import WebSyncError

    with pytest.raises(WebSyncError):
        run_command(["/nonexistent/binary-xyz"])


def test_run_command_timeout_kills_hung_process_promptly() -> None:
    script = (
        "import sys, time;"
        "sys.stdout.write('started'); sys.stdout.flush();"
        "sys.stderr.write('err'); sys.stderr.flush();"
        "time.sleep(10)"
    )
    started = time.monotonic()

    with pytest.raises(WebSyncError) as caught:
        run_command([sys.executable, "-c", script], timeout=0.2)

    elapsed = time.monotonic() - started
    assert caught.value.kind == KIND_TRANSFER
    assert caught.value.code == TRANSFER_TIMEOUT
    assert elapsed < 2.0


def test_run_command_timeout_kills_grandchild_holding_pipes() -> None:
    script = (
        "import subprocess, sys, time;"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)']);"
        "sys.stdout.write('parent'); sys.stdout.flush();"
        "sys.stderr.write('parent-err'); sys.stderr.flush();"
        "time.sleep(20)"
    )
    started = time.monotonic()

    with pytest.raises(WebSyncError) as caught:
        run_command([sys.executable, "-c", script], timeout=0.2)

    elapsed = time.monotonic() - started
    assert caught.value.kind == KIND_TRANSFER
    assert caught.value.code == TRANSFER_TIMEOUT
    assert elapsed < 2.0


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


def test_run_command_sigint_kills_process_group_and_logs_actual_exit(
    tmp_path: Path,
) -> None:
    pid_file = tmp_path / "pids.txt"
    child_script = tmp_path / "child.py"
    child_script.write_text(
        "import os, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "grandchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "Path(sys.argv[1]).write_text(\n"
        "    f'{os.getpid()}\\n{grandchild.pid}\\n', encoding='utf-8'\n"
        ")\n"
        "print('child-started', flush=True)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    parent_script = tmp_path / "parent.py"
    parent_script.write_text(
        "import sys\n"
        "from websync.transfer import run_command\n"
        "try:\n"
        "    run_command([sys.executable, sys.argv[1], sys.argv[2]], timeout=30)\n"
        "except KeyboardInterrupt:\n"
        "    print('interrupted', file=sys.stderr, flush=True)\n"
        "    sys.exit(130)\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["XDG_CACHE_HOME"] = str(tmp_path / "cache")
    env["WEBSYNC_HOME"] = str(tmp_path / "app")
    parent = subprocess.Popen(
        [sys.executable, str(parent_script), str(child_script), str(pid_file)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    pids: list[int] = []
    try:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if pid_file.is_file():
                lines = pid_file.read_text(encoding="utf-8").splitlines()
                if len(lines) == 2:
                    pids = [int(line) for line in lines]
                    break
            assert parent.poll() is None, parent.communicate(timeout=1)
            time.sleep(0.02)
        assert len(pids) == 2
        assert all(_process_alive(pid) for pid in pids)

        started = time.monotonic()
        os.killpg(parent.pid, signal.SIGINT)
        _stdout, stderr = parent.communicate(timeout=2.5)
        elapsed = time.monotonic() - started

        assert parent.returncode == 130
        assert b"interrupted" in stderr
        assert elapsed < 2.0
        _wait_processes_gone(pids)
        log_text = (tmp_path / "cache/websync/logs/websync.log").read_text(
            encoding="utf-8"
        )
        assert "END  " in log_text
        assert "rc=-9" in log_text
        assert "rc=-1" not in log_text
    finally:
        if parent.poll() is None:
            os.killpg(parent.pid, signal.SIGKILL)
            try:
                parent.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
        _force_kill_processes(pids)


def test_run_command_cancel_kills_grandchild_holding_pipes() -> None:
    script = (
        "import subprocess, sys, time;"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)']);"
        "sys.stderr.write('progress 10.0%  1.00 MiB/s\\r'); sys.stderr.flush();"
        "time.sleep(20)"
    )
    token = CancelToken()
    started = time.monotonic()

    with pytest.raises(Cancelled):
        run_command(
            [sys.executable, "-c", script],
            timeout=5,
            cancel=token,
            on_progress=lambda _progress: token.cancel(),
        )

    elapsed = time.monotonic() - started
    assert elapsed < 2.0
