"""rclone 纯函数：参数拼装、输出解析、错误分类与脱敏。

这些函数不启动进程、不读环境变量，便于单测覆盖。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Sequence

from ..config import GdriveConfig
from ..errors import KIND_CONFIG, KIND_TOOL, KIND_TRANSFER, KIND_VERIFY, WebSyncError
from ..remote import RemoteEntry
from ..safety import has_control_chars, has_dotdot_segment, validate_entry_name

# 稳定错误码。与 WebSyncError.kind 正交：kind 决定退出码，code 说明具体原因。
RCLONE_NOT_INSTALLED = "rclone_not_installed"
RCLONE_REMOTE_MISSING = "rclone_remote_missing"
RCLONE_AUTH = "rclone_auth"
RCLONE_RATE_LIMIT = "rclone_rate_limit"
RCLONE_NETWORK = "rclone_network"
RCLONE_QUOTA = "rclone_quota"
RCLONE_INTEGRITY = "rclone_integrity"
RCLONE_TRANSFER = "rclone_transfer"


@dataclass(frozen=True)
class RcloneFailure:
    code: str
    kind: str
    summary: str
    retryable: bool = False


_PATTERNS: tuple[tuple[str, str, str, str, bool], ...] = (
    (
        RCLONE_NOT_INSTALLED,
        KIND_TOOL,
        "未找到 rclone 可执行文件",
        r"executable file not found|command not found|rclone: not found",
        False,
    ),
    (
        RCLONE_REMOTE_MISSING,
        KIND_TOOL,
        "rclone remote 未配置或远端路径不存在",
        r"couldn'?t find section in config|didn'?t find section in config|"
        r"no such remote|remote .*not found|not found in config|"
        r"directory not found|object not found|doesn'?t exist",
        False,
    ),
    (
        RCLONE_AUTH,
        KIND_TOOL,
        "Google Drive 鉴权失败或 OAuth token 已失效",
        r"invalid_grant|token .*(?:expired|revoked)|expired.*token|oauth2|"
        r"unauthorized|\b401\b|invalid credentials|access_denied|"
        r"auth(?:entication|orization)? failed|not authenticated|no token|"
        r"invalid token|refresh token",
        False,
    ),
    (
        RCLONE_RATE_LIMIT,
        KIND_TRANSFER,
        "Google Drive 触发限流或配额速率限制",
        r"\b429\b|rate[\s_-]*limit|userRateLimitExceeded|"
        r"ratelimit|too many requests",
        True,
    ),
    (
        RCLONE_NETWORK,
        KIND_TRANSFER,
        "网络超时或连接失败",
        r"timeout|timed out|connection (?:refused|reset|closed)|"
        r"no such host|network is unreachable|tls handshake|dial tcp|"
        r"proxyconnect|temporary failure|\bi/o timeout\b|broken pipe|"
        r"failed to connect|connection error|\bEOF\b",
        True,
    ),
    (
        RCLONE_QUOTA,
        KIND_TRANSFER,
        "Google Drive 空间不足或账户配额已满",
        r"quotaExceeded|storageQuotaExceeded|storage quota|quota exceeded|"
        r"exceeded.*quota|no space left|insufficient storage|disk full|"
        r"not enough space|drive.*full",
        False,
    ),
    (
        RCLONE_INTEGRITY,
        KIND_VERIFY,
        "文件完整性校验失败",
        r"corrupted on transfer|md5 differ|sha1 differ|hash mismatch|"
        r"checksum mismatch|integrity|size mismatch|corrupt",
        True,
    ),
)


def classify_rclone_failure(stderr: str, returncode: int = 1) -> RcloneFailure | None:
    """把 rclone stderr 与退出码映射成稳定分类。成功返回 None。"""
    if returncode == 0:
        return None
    text = stderr or ""
    for code, kind, summary, pattern, retryable in _PATTERNS:
        if re.search(pattern, text, re.IGNORECASE):
            return RcloneFailure(code=code, kind=kind, summary=summary, retryable=retryable)
    return RcloneFailure(
        code=RCLONE_TRANSFER,
        kind=KIND_TRANSFER,
        summary=f"rclone 传输失败（退出码 {returncode}）",
        retryable=True,
    )


def failure_guidance(
    failure: RcloneFailure,
    *,
    remote_name: str,
    config_path: Path,
    rclone_bin: str = "rclone",
) -> tuple[str, ...]:
    """按分类给出可执行指引。只包含路径与命令，不含任何凭证。"""
    config = str(config_path)
    remote = f"{remote_name}:" if not remote_name.endswith(":") else remote_name
    if failure.code == RCLONE_NOT_INSTALLED:
        return (
            "安装 rclone：curl https://rclone.org/install.sh | sudo bash",
            "或执行：sudo apt-get install -y rclone",
            "或下载官方二进制放到项目 bin/rclone，并在配置写 rclone_bin",
        )
    if failure.code == RCLONE_REMOTE_MISSING:
        return (
            f"先跑：rclone config --config {config}",
            f"确认 remote 名 {remote} 在配置中存在：rclone listremotes --config {config}",
            f"远端目录不存在时先建：rclone mkdir {remote}<目录> --config {config}",
        )
    if failure.code == RCLONE_AUTH:
        return (
            f"重连授权：rclone config reconnect {remote} --config {config}",
            "本机有浏览器：rclone config --config " + config,
            '无浏览器 / Colab：在带浏览器的机器执行 rclone authorize "drive"，'
            f"把返回的 token 粘贴到 rclone config --config {config}",
            f"确认 {config} 权限为 600 且当前用户可读：chmod 600 {config}",
        )
    if failure.code == RCLONE_RATE_LIMIT:
        return (
            "降低 [providers.gdrive].transfers 与 multi_thread_streams 后重试",
            "等待几分钟再传；rclone 会按 --retries 自动重试瞬时限流",
        )
    if failure.code == RCLONE_NETWORK:
        return (
            "本机走代理时确认 http_proxy / https_proxy / no_proxy 已导出"
            "（例如 http://127.0.0.1:10808）",
            "Colab 等海外环境直连时清掉代理变量：unset http_proxy https_proxy no_proxy",
            f"先验证连通：rclone lsd {remote} --config {config}",
        )
    if failure.code == RCLONE_QUOTA:
        return (
            f"检查 Google Drive 剩余空间：rclone about {remote} --config {config}",
            "清理远端文件，或换用有空间的账号 / 共享盘",
        )
    if failure.code == RCLONE_INTEGRITY:
        return (
            "删除本地残留 .part 后重试下载",
            "核对远端 .sha256 与本地文件；仍不一致时重新上传",
        )
    return (
        f"查看 rclone 原始输出并重试：{rclone_bin} version",
        f"核对 remote 与路径：rclone lsd {remote} --config {config}",
    )


def build_rclone_argv(
    rclone_bin: str | Path,
    action: str,
    args: Sequence[str],
    settings: GdriveConfig,
    *,
    include_transfer_flags: bool = True,
    progress: bool = False,
) -> list[str]:
    """拼出 rclone 完整参数。

    含 ``--config`` 路径、传输并发/分块/重试参数与可选进度开关。
    纯函数：不访问文件系统，不读环境变量。
    """
    argv: list[str] = [str(rclone_bin), action, *[str(item) for item in args]]
    argv.extend(["--config", str(settings.rclone_config)])
    if settings.fast_list:
        argv.append("--fast-list")
    if include_transfer_flags:
        argv.extend(
            [
                "--transfers",
                str(settings.transfers),
                "--multi-thread-streams",
                str(settings.multi_thread_streams),
                "--drive-chunk-size",
                settings.drive_chunk_size,
                "--retries",
                str(settings.retries),
                "--low-level-retries",
                str(settings.low_level_retries),
            ]
        )
    if progress:
        argv.extend(["--progress", "--stats", "1s", "--stats-one-line"])
    return argv


def logical_to_rclone(settings: GdriveConfig, logical_dir: str) -> str:
    """把 /... 风格的逻辑远端路径映射成 rclone remote:path。"""
    name, subpath = settings.remote.split(":", 1)
    for label, value in (
        ("remote 子路径", subpath),
        ("root", settings.root),
        ("逻辑远端路径", logical_dir),
    ):
        if has_control_chars(value):
            raise WebSyncError(
                KIND_CONFIG,
                f"远端路径{label}不能包含控制字符：{value!r}",
            )
    combined = "/".join(part for part in (subpath, settings.root, logical_dir) if part)
    if has_dotdot_segment(combined, split_backslash=True):
        raise WebSyncError(KIND_CONFIG, f"远端路径不能包含 ..：{logical_dir}")
    parts: list[str] = []
    for raw in combined.replace("\\", "/").split("/"):
        if raw in ("", "."):
            continue
        parts.append(raw)
    suffix = "/".join(parts)
    return f"{name}:{suffix}" if suffix else f"{name}:"


def parse_listremotes(stdout: str) -> set[str]:
    """解析 ``rclone listremotes`` 输出，返回 remote 名集合。"""
    names: set[str] = set()
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        name = stripped.split(":", 1)[0].strip()
        if name:
            names.add(name)
    return names


def _parse_lsjson_time(raw_time: str) -> float:
    text = raw_time.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    matched = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})\.(\d+)(.*)$", text)
    if matched:
        # rclone 可能输出 RFC3339Nano（9 位小数），fromisoformat 只接受 <=6 位。
        text = f"{matched.group(1)}.{matched.group(2)[:6]}{matched.group(3)}"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return 0.0


def parse_lsjson(stdout: str) -> list[RemoteEntry]:
    """解析 ``rclone lsjson --max-depth 1`` 输出。"""
    text = stdout.strip()
    if not text:
        return []
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise WebSyncError(
            KIND_VERIFY,
            "无法解析 rclone 目录列表",
            problems=[str(exc), text[:200]],
        ) from exc
    if not isinstance(payload, list):
        raise WebSyncError(
            KIND_VERIFY,
            "rclone 目录列表不是数组",
            problems=[text[:200]],
        )
    entries: list[RemoteEntry] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        raw_name = item.get("Name") or item.get("Path")
        if not isinstance(raw_name, str) or not raw_name:
            continue
        try:
            name = validate_entry_name(raw_name)
        except ValueError:
            continue
        size = item.get("Size")
        raw_time = item.get("ModTime")
        mtime = _parse_lsjson_time(raw_time) if isinstance(raw_time, str) and raw_time else 0.0
        entries.append(
            RemoteEntry(
                name=name,
                size=size if isinstance(size, int) else 0,
                is_dir=bool(item.get("IsDir")),
                mtime=mtime,
            )
        )
    return entries


_BEARER_RE = re.compile(r"(?i)(authorization\s*:\s*bearer\s+)\S+")
_SECRET_RE = re.compile(
    r"(?i)(access_token|refresh_token|client_secret|password|cookie|__pus|__puus|token)"
    r"\s*[=:]\s*(\"[^\"]*\"|'[^']*'|[^\s,;}\[\]]+)"
)


def sensitive_values(config_path: Path) -> tuple[str, ...]:
    """从 rclone.conf 提取需要从输出中抹掉的敏感值。

    只用于脱敏，不返回文件内容，也不打印任何值。
    """
    try:
        text = config_path.read_text(encoding="utf-8")
    except OSError:
        return ()
    found: set[str] = set()
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", ";", "[")) or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        lowered = key.strip().lower()
        if not any(
            marker in lowered
            for marker in ("token", "secret", "password", "cookie", "credential", "auth")
        ):
            continue
        value = value.strip()
        if len(value) >= 4:
            found.add(value)
        try:
            payload = json.loads(value)
        except json.JSONDecodeError:
            payload = None
        if payload is not None:
            _collect_json_strings(payload, found)
        else:
            for quoted in re.findall(r'"([^"]{4,})"', value):
                found.add(quoted)
            for quoted in re.findall(r"'([^']{4,})'", value):
                found.add(quoted)
    return tuple(sorted(found, key=len, reverse=True))


def _collect_json_strings(payload: object, found: set[str]) -> None:
    """只收集 JSON 的值，不收集键名，避免把 access_token 这种字段名也抹掉。"""
    if isinstance(payload, str):
        if len(payload) >= 4:
            found.add(payload)
    elif isinstance(payload, dict):
        for value in payload.values():
            _collect_json_strings(value, found)
    elif isinstance(payload, list):
        for value in payload:
            _collect_json_strings(value, found)


def redact_rclone_text(text: str, sensitive: Sequence[str] = ()) -> str:
    """脱敏 rclone 输出里的 token、cookie 与配置值。"""
    redacted = text or ""
    for value in sorted(sensitive, key=len, reverse=True):
        if value:
            redacted = redacted.replace(value, "[redacted]")
    redacted = _BEARER_RE.sub(r"\1[redacted]", redacted)
    redacted = _SECRET_RE.sub(lambda match: f"{match.group(1)}=[redacted]", redacted)
    return redacted
