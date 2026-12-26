#!/usr/bin/env python3
"""假 rclone。只支持 WebSync 用到的命令，状态放在 FAKE_RCLONE_ROOT 目录里。

远端目标 ``gdrive:sub/path`` 映射到 ``FAKE_RCLONE_ROOT/sub/path``。
支持 version / listremotes / lsjson / mkdir / copyto / deletefile / purge。

失败开关：
  FAKE_RCLONE_FAIL=<command>              指定命令失败，如 copyto / lsjson
  FAKE_RCLONE_FAIL_UPLOAD=1               上传方向 copyto 失败
  FAKE_RCLONE_FAIL_DOWNLOAD=1             下载方向 copyto 失败
  FAKE_RCLONE_FAIL_<COMMAND>=1            单命令失败，如 FAIL_LSJSON / FAIL_LISTREMOTES
  FAKE_RCLONE_ERROR=<文本>                失败时写到 stderr 的文本
  FAKE_RCLONE_EXIT=<码>                   失败退出码，默认 1
  FAKE_RCLONE_LEAK_CONFIG=1               失败时把 rclone.conf 内容回显到 stderr
  FAKE_RCLONE_LEAK_TOKEN=<值>             失败时把 access_token=<值> 写到 stderr
  FAKE_RCLONE_TRUNCATE_UPLOAD=<字节>      上传后截断远端文件
  FAKE_RCLONE_TRUNCATE_DOWNLOAD=<字节>    下载只写出这么多字节
  FAKE_RCLONE_REMOTES=<逗号分隔 remote>    listremotes 返回的 remote
  FAKE_RCLONE_VERSION=<版本文本>           version 输出
  FAKE_RCLONE_ENV_DUMP=<文件>             把继承到的环境变量写到文件
  FAKE_RCLONE_HANG=<秒>                   模拟挂起并保持 stdout/stderr 打开
  FAKE_RCLONE_HANG_COMMAND=<命令>         只挂起指定命令（逗号分隔），默认全部
"""

import json
import os
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

VALUE_FLAGS = {
    "--config",
    "--transfers",
    "--multi-thread-streams",
    "--drive-chunk-size",
    "--retries",
    "--low-level-retries",
    "--max-depth",
    "--stats",
}
COMMON_FLAGS = {"--config", "--fast-list"}
TRANSFER_FLAGS = {
    "--transfers",
    "--multi-thread-streams",
    "--drive-chunk-size",
    "--retries",
    "--low-level-retries",
}
PROGRESS_FLAGS = {"--progress", "--stats", "--stats-one-line"}
ACTION_SPECS: dict[str, tuple[int, set[str]]] = {
    "version": (0, set(COMMON_FLAGS)),
    "listremotes": (0, set(COMMON_FLAGS)),
    "lsjson": (1, set(COMMON_FLAGS) | {"--max-depth"}),
    "mkdir": (1, set(COMMON_FLAGS)),
    "copyto": (2, set(COMMON_FLAGS) | TRANSFER_FLAGS | PROGRESS_FLAGS),
    "deletefile": (1, set(COMMON_FLAGS)),
    "purge": (1, set(COMMON_FLAGS)),
}


class UsageError(Exception):
    """命令行参数不符合 rclone 用法。"""


def parse_args(argv: list[str]) -> tuple[str, list[str], dict[str, object]]:
    if not argv:
        raise UsageError("missing command")
    action = argv[0]
    if action not in ACTION_SPECS:
        raise UsageError(f"unknown command: {action}")
    expected_positionals, allowed_flags = ACTION_SPECS[action]
    positionals: list[str] = []
    flags: dict[str, object] = {}
    index = 1
    while index < len(argv):
        token = argv[index]
        if token.startswith("-"):
            key, eq, value = token.partition("=")
            if key not in allowed_flags:
                raise UsageError(f"unknown flag: {key}")
            if key in VALUE_FLAGS:
                if eq:
                    if not value:
                        raise UsageError(f"flag {key} needs a value")
                    flags[key] = value
                else:
                    if index + 1 >= len(argv) or argv[index + 1].startswith("--"):
                        raise UsageError(f"flag {key} needs a value")
                    flags[key] = argv[index + 1]
                    index += 1
            else:
                if eq:
                    raise UsageError(f"flag {key} does not take a value")
                flags[key] = True
        else:
            positionals.append(token)
        index += 1
    if len(positionals) != expected_positionals:
        raise UsageError(
            f"{action} expects {expected_positionals} positional argument(s), "
            f"got {len(positionals)}"
        )
    return action, positionals, flags


def maybe_hang(action: str) -> None:
    raw = os.environ.get("FAKE_RCLONE_HANG")
    if not raw:
        return
    commands = os.environ.get("FAKE_RCLONE_HANG_COMMAND", "")
    wanted = {item.strip() for item in commands.split(",") if item.strip()}
    if wanted and action not in wanted:
        return
    time.sleep(float(raw))


def root() -> Path:
    return Path(os.environ["FAKE_RCLONE_ROOT"])


def resolve_remote(target: str) -> Path:
    if ":" not in target:
        raise ValueError(f"不是 remote 路径：{target}")
    _name, _, suffix = target.partition(":")
    relative = suffix.strip("/")
    return root() / relative if relative else root()


def config_path(flags: dict[str, object]) -> Path | None:
    raw = flags.get("--config")
    return Path(str(raw)) if raw else None


def config_exists(flags: dict[str, object]) -> int | None:
    path = config_path(flags)
    if path is not None and not path.is_file():
        print(
            f"Failed to load config file {path}: no such file or directory",
            file=sys.stderr,
        )
        return 1
    return None


def leak_extra(flags: dict[str, object]) -> str:
    extra = ""
    if os.environ.get("FAKE_RCLONE_LEAK_CONFIG"):
        path = config_path(flags)
        if path is not None and path.is_file():
            extra += "\n" + path.read_text(encoding="utf-8", errors="replace")
    token = os.environ.get("FAKE_RCLONE_LEAK_TOKEN")
    if token:
        extra += f"\naccess_token={token}\n"
    return extra


def maybe_fail(
    command: str, flags: dict[str, object], direction: str = ""
) -> int | None:
    candidates = [f"FAKE_RCLONE_FAIL_{command.upper()}"]
    if direction:
        candidates.append(f"FAKE_RCLONE_FAIL_{direction.upper()}")
    candidates.append("FAKE_RCLONE_FAIL")
    for key in candidates:
        value = os.environ.get(key)
        if value and value.upper() not in ("0", "FALSE", "NO"):
            text = os.environ.get(
                "FAKE_RCLONE_ERROR", f"{command} failed: simulated failure"
            )
            code = int(os.environ.get("FAKE_RCLONE_EXIT", "1"))
            print(text + leak_extra(flags), file=sys.stderr)
            return code
    return None


def emit_progress(percent: int) -> None:
    sys.stderr.write(
        f"Transferred:   1.000 MiB / 2.000 MiB, {percent}%, 1.000 MiB/s, ETA 1s\r"
    )
    sys.stderr.flush()


def iso_time(timestamp: float) -> str:
    # 与真实 rclone 的 RFC3339Nano 一致：9 位小数、UTC。
    seconds = int(timestamp)
    nanos = int(round((timestamp - seconds) * 1_000_000_000))
    if nanos >= 1_000_000_000:
        seconds += 1
        nanos -= 1_000_000_000
    base = datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    return f"{base}.{nanos:09d}Z"


def do_version() -> int:
    if maybe_fail("version", {}) is not None:
        return int(os.environ.get("FAKE_RCLONE_EXIT", "1"))
    print(os.environ.get("FAKE_RCLONE_VERSION", "v1.67.0"))
    print("- os/version: linux")
    return 0


def do_listremotes(flags: dict[str, object]) -> int:
    missing = config_exists(flags)
    if missing is not None:
        return missing
    failed = maybe_fail("listremotes", flags)
    if failed is not None:
        return failed
    raw = os.environ.get("FAKE_RCLONE_REMOTES", "gdrive:")
    for item in raw.replace("\n", ",").split(","):
        name = item.strip()
        if not name:
            continue
        print(name if name.endswith(":") else f"{name}:")
    return 0


def do_lsjson(positionals: list[str], flags: dict[str, object]) -> int:
    missing = config_exists(flags)
    if missing is not None:
        return missing
    failed = maybe_fail("lsjson", flags)
    if failed is not None:
        return failed
    if not positionals:
        print("lsjson needs a remote path", file=sys.stderr)
        return 2
    directory = resolve_remote(positionals[0])
    if not directory.is_dir():
        print(f"directory not found: {positionals[0]}", file=sys.stderr)
        return 3
    entries = []
    for entry in sorted(directory.iterdir()):
        is_dir = entry.is_dir()
        stat = entry.stat()
        entries.append(
            {
                "Path": entry.name,
                "Name": entry.name,
                "Size": 0 if is_dir else stat.st_size,
                "IsDir": is_dir,
                "ModTime": iso_time(stat.st_mtime),
            }
        )
    print(json.dumps(entries, ensure_ascii=False))
    return 0


def do_mkdir(positionals: list[str], flags: dict[str, object]) -> int:
    missing = config_exists(flags)
    if missing is not None:
        return missing
    failed = maybe_fail("mkdir", flags)
    if failed is not None:
        return failed
    if not positionals:
        print("mkdir needs a remote path", file=sys.stderr)
        return 2
    resolve_remote(positionals[0]).mkdir(parents=True, exist_ok=True)
    return 0


def do_copyto(positionals: list[str], flags: dict[str, object]) -> int:
    missing = config_exists(flags)
    if missing is not None:
        return missing
    if len(positionals) < 2:
        print("copyto needs source and destination", file=sys.stderr)
        return 2
    source, destination = positionals[0], positionals[1]
    source_remote = ":" in source
    dest_remote = ":" in destination
    if source_remote == dest_remote:
        print("copyto needs one local and one remote path", file=sys.stderr)
        return 2
    direction = "upload" if dest_remote else "download"
    failed = maybe_fail("copyto", flags, direction)
    if failed is not None:
        return failed
    emit_progress(50)
    if direction == "upload":
        local = Path(source)
        if not local.is_file():
            print(f"source not found: {source}", file=sys.stderr)
            return 3
        target = resolve_remote(destination)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(local, target)
        truncate = os.environ.get("FAKE_RCLONE_TRUNCATE_UPLOAD")
        if truncate:
            target.write_bytes(target.read_bytes()[: int(truncate)])
    else:
        target = resolve_remote(source)
        if not target.is_file():
            print(f"object not found: {source}", file=sys.stderr)
            return 3
        data = target.read_bytes()
        truncate = os.environ.get("FAKE_RCLONE_TRUNCATE_DOWNLOAD")
        if truncate:
            data = data[: int(truncate)]
        local = Path(destination)
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(data)
    emit_progress(100)
    return 0


def do_deletefile(positionals: list[str], flags: dict[str, object]) -> int:
    missing = config_exists(flags)
    if missing is not None:
        return missing
    failed = maybe_fail("deletefile", flags)
    if failed is not None:
        return failed
    if not positionals:
        print("deletefile needs a remote path", file=sys.stderr)
        return 2
    target = resolve_remote(positionals[0])
    if not target.is_file():
        print(f"object not found: {positionals[0]}", file=sys.stderr)
        return 3
    target.unlink()
    return 0


def do_purge(positionals: list[str], flags: dict[str, object]) -> int:
    missing = config_exists(flags)
    if missing is not None:
        return missing
    failed = maybe_fail("purge", flags)
    if failed is not None:
        return failed
    if not positionals:
        print("purge needs a remote path", file=sys.stderr)
        return 2
    target = resolve_remote(positionals[0])
    if not target.is_dir():
        print(f"directory not found: {positionals[0]}", file=sys.stderr)
        return 3
    shutil.rmtree(target)
    return 0


def main(argv: list[str]) -> int:
    dump = os.environ.get("FAKE_RCLONE_ENV_DUMP")
    if dump:
        Path(dump).write_text(json.dumps(dict(os.environ)), encoding="utf-8")
    try:
        action, positionals, flags = parse_args(argv)
    except UsageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        print(
            "usage: rclone <version|listremotes|lsjson|mkdir|copyto|deletefile|purge> "
            "[flags] [args]",
            file=sys.stderr,
        )
        return 2
    maybe_hang(action)
    if action == "version":
        return do_version()
    if action == "listremotes":
        return do_listremotes(flags)
    if action == "lsjson":
        return do_lsjson(positionals, flags)
    if action == "mkdir":
        return do_mkdir(positionals, flags)
    if action == "copyto":
        return do_copyto(positionals, flags)
    if action == "deletefile":
        return do_deletefile(positionals, flags)
    if action == "purge":
        return do_purge(positionals, flags)
    print(f"unknown command: {action}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
