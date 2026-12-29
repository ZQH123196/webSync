"""Google Drive Provider：只通过官方 rclone CLI 读写，不依赖 FUSE。"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

from .. import remote, tools
from ..config import Config
from ..errors import KIND_CONFIG, KIND_TOOL, KIND_TRANSFER, Cancelled, WebSyncError
from ..remote import RemoteEntry, join as remote_join
from ..safety import validate_delete_name, validate_entry_name
from ..tools import Tool, Toolset
from ..transfer import TRANSFER_TIMEOUT, CancelToken, CommandResult, run_command
from .base import SCOPE_ALL, Check, ProgressCallback, RemoteProvider
from .rclone import (
    RCLONE_NETWORK,
    RCLONE_NOT_INSTALLED,
    RCLONE_REMOTE_MISSING,
    RcloneFailure,
    build_rclone_argv,
    classify_rclone_failure,
    failure_guidance,
    logical_to_rclone,
    parse_listremotes,
    parse_lsjson,
    redact_rclone_text,
    sensitive_values,
)

LIST_TIMEOUT = 120.0
META_TIMEOUT = 120.0
MISSING_DIR_RE = re.compile(
    r"directory not found|object not found|doesn'?t exist|no such file or directory",
    re.IGNORECASE,
)


class GdriveProvider(RemoteProvider):
    name = "gdrive"
    label = "Google Drive"
    display_label = "Google Drive（rclone）"
    supports_archive = True
    same_name_hint = "远端同名文件不会被覆盖，换一个时间戳前缀重来"

    @property
    def default_archive_dirs(self) -> bool:
        return self.settings.archive_dirs

    def __init__(self, config: Config, toolset: Toolset) -> None:
        self.config = config
        self.toolset = toolset
        self.settings = config.gdrive

    # ---------------- 基础 ----------------

    def _tool(self) -> Tool:
        tool = self.toolset.rclone
        if tool is None:
            failure = RcloneFailure(
                code=RCLONE_NOT_INSTALLED,
                kind=KIND_TOOL,
                summary="未找到 rclone",
            )
            raise WebSyncError(
                KIND_TOOL,
                "找不到 rclone",
                problems=failure_guidance(
                    failure,
                    remote_name=self.settings.remote_name,
                    config_path=self.settings.rclone_config,
                ),
                code=RCLONE_NOT_INSTALLED,
            )
        return tool

    def _environment(self) -> dict[str, str]:
        """原样继承环境变量，包括大小写代理变量；不做任何清理或改写。"""
        return dict(os.environ)

    def _redact(self, text: str) -> str:
        return redact_rclone_text(text, sensitive_values(self.settings.rclone_config))

    def _run_raw(
        self,
        action: str,
        args: list[str],
        *,
        include_transfer_flags: bool = True,
        progress: bool = False,
        timeout: float | None = META_TIMEOUT,
        on_progress: ProgressCallback = None,
        cancel: CancelToken | None = None,
        failure_message: str = "rclone 操作失败",
    ) -> CommandResult:
        tool = self._tool()
        if not self.settings.rclone_config.is_file():
            failure = RcloneFailure(
                code=RCLONE_REMOTE_MISSING,
                kind=KIND_TOOL,
                summary="rclone 配置不存在",
            )
            raise WebSyncError(
                KIND_TOOL,
                f"rclone 配置不存在：{self.settings.rclone_config}",
                problems=failure_guidance(
                    failure,
                    remote_name=self.settings.remote_name,
                    config_path=self.settings.rclone_config,
                ),
                code=RCLONE_REMOTE_MISSING,
            )
        argv = build_rclone_argv(
            tool.path,
            action,
            args,
            self.settings,
            include_transfer_flags=include_transfer_flags,
            progress=progress,
        )
        try:
            return run_command(
                argv,
                env=self._environment(),
                timeout=timeout,
                on_progress=on_progress,
                cancel=cancel,
            )
        except Cancelled:
            raise
        except WebSyncError as exc:
            if exc.code == TRANSFER_TIMEOUT:
                failure = RcloneFailure(
                    code=RCLONE_NETWORK,
                    kind=KIND_TRANSFER,
                    summary="rclone 命令超时",
                    retryable=True,
                )
                guidance = failure_guidance(
                    failure,
                    remote_name=self.settings.remote_name,
                    config_path=self.settings.rclone_config,
                )
                raise WebSyncError(
                    KIND_TRANSFER,
                    f"{failure_message}：超时",
                    problems=[*guidance],
                    code=RCLONE_NETWORK,
                ) from exc
            raise

    def _fail_from_result(self, result: CommandResult, message: str) -> None:
        raw = result.stderr or result.stdout or result.tail
        failure = classify_rclone_failure(raw, result.returncode)
        assert failure is not None
        guidance = failure_guidance(
            failure,
            remote_name=self.settings.remote_name,
            config_path=self.settings.rclone_config,
        )
        tail = self._redact(result.tail)
        raise WebSyncError(
            failure.kind,
            f"{message}：{failure.summary}",
            problems=[tail, *guidance],
            code=failure.code,
        )

    def _checked(self, result: CommandResult, message: str) -> CommandResult:
        if result.returncode != 0:
            self._fail_from_result(result, message)
        return result

    # ---------------- Provider 操作 ----------------

    def list_entries(
        self,
        remote_dir: str,
        *,
        cancel: CancelToken | None = None,
        allow_missing: bool = False,
        include_sidecars: bool = False,
    ) -> list[RemoteEntry]:
        target = logical_to_rclone(self.settings, remote_dir)
        result = self._run_raw(
            "lsjson",
            [target, "--max-depth", "1"],
            include_transfer_flags=False,
            timeout=LIST_TIMEOUT,
            cancel=cancel,
            failure_message=f"读取远端目录失败：{remote_dir}",
        )
        if result.returncode != 0:
            raw = result.stderr or result.stdout
            if allow_missing and MISSING_DIR_RE.search(raw):
                return []
            self._fail_from_result(result, f"读取远端目录失败：{remote_dir}")
        return remote.sorted_entries(
            parse_lsjson(result.stdout), include_sidecars=include_sidecars
        )

    def create_dir(
        self,
        remote_dir: str,
        name: str,
        *,
        cancel: CancelToken | None = None,
    ) -> None:
        try:
            validate_entry_name(name)
        except ValueError as exc:
            raise WebSyncError(KIND_CONFIG, str(exc)) from exc
        logical = remote_join(remote_dir, name)
        target = logical_to_rclone(self.settings, logical)
        result = self._run_raw(
            "mkdir",
            [target],
            include_transfer_flags=False,
            timeout=META_TIMEOUT,
            cancel=cancel,
            failure_message=f"建目录失败：{logical}",
        )
        self._checked(result, f"建目录失败：{logical}")

    def upload_file(
        self,
        local: Path,
        remote_dir: str,
        name: str,
        *,
        on_progress: ProgressCallback = None,
        cancel: CancelToken | None = None,
    ) -> None:
        try:
            validate_entry_name(name)
        except ValueError as exc:
            raise WebSyncError(KIND_CONFIG, str(exc)) from exc
        if not local.is_file():
            raise WebSyncError(KIND_TRANSFER, f"本地文件不存在：{local}")
        logical = remote_join(remote_dir, name)
        target = logical_to_rclone(self.settings, logical)
        result = self._run_raw(
            "copyto",
            [str(local), target],
            include_transfer_flags=True,
            progress=True,
            timeout=None,
            on_progress=on_progress,
            cancel=cancel,
            failure_message=f"上传失败：{name}",
        )
        self._checked(result, f"上传失败：{name}")

    def download_file(
        self,
        remote_dir: str,
        name: str,
        local_part: Path,
        *,
        on_progress: ProgressCallback = None,
        cancel: CancelToken | None = None,
    ) -> None:
        try:
            validate_entry_name(name)
        except ValueError as exc:
            raise WebSyncError(KIND_CONFIG, str(exc)) from exc
        logical = remote_join(remote_dir, name)
        target = logical_to_rclone(self.settings, logical)
        result = self._run_raw(
            "copyto",
            [target, str(local_part)],
            include_transfer_flags=True,
            progress=True,
            timeout=None,
            on_progress=on_progress,
            cancel=cancel,
            failure_message=f"下载失败：{name}",
        )
        self._checked(result, f"下载失败：{name}")
        if not local_part.is_file() or local_part.stat().st_size == 0:
            raise WebSyncError(KIND_TRANSFER, f"下载产物为空：{local_part}")

    def delete(
        self,
        remote_dir: str,
        name: str,
        *,
        is_dir: bool,
        recursive: bool = False,
        cancel: CancelToken | None = None,
    ) -> None:
        try:
            validate_delete_name(name)
        except ValueError as exc:
            raise WebSyncError(KIND_CONFIG, str(exc)) from exc
        action = "purge" if is_dir else "deletefile"
        logical = remote_join(remote_dir, name)
        target = logical_to_rclone(self.settings, logical)
        result = self._run_raw(
            action,
            [target],
            include_transfer_flags=False,
            timeout=META_TIMEOUT,
            cancel=cancel,
            failure_message=f"删除失败：{name}",
        )
        self._checked(result, f"删除失败：{name}")

    # ---------------- 自检 ----------------

    def _doctor_failure(
        self, failure: RcloneFailure, result: CommandResult | None = None
    ) -> tuple[str, str]:
        guidance = failure_guidance(
            failure,
            remote_name=self.settings.remote_name,
            config_path=self.settings.rclone_config,
        )
        detail = failure.summary
        if result is not None:
            tail = self._redact(result.tail)
            if tail:
                detail = f"{detail}：{tail}"
        detail = f"{detail}；指引：{guidance[0]}"
        return detail, "\n".join(guidance)

    def _config_readable(self) -> tuple[bool, str, str]:
        path = self.settings.rclone_config
        if not path.is_file():
            return (
                False,
                f"缺少 {path}。先跑 rclone config --config {path}；"
                '无浏览器 / Colab 先在有浏览器的机器跑 rclone authorize "drive"，'
                f"把返回 token 粘贴到该配置；完成后 chmod 600 {path}",
                f"rclone config --config {path}",
            )
        try:
            with path.open("rb"):
                pass
        except OSError as exc:
            return False, f"{path} 不可读：{exc}；修复权限：chmod 600 {path}", f"chmod 600 {path}"
        if os.name == "posix":
            mode = stat.S_IMODE(path.stat().st_mode)
            if mode & 0o077:
                return (
                    False,
                    f"{path} 权限过宽（{oct(mode)[2:]}），含 token 应只给属主读写："
                    f"chmod 600 {path}",
                    f"chmod 600 {path}",
                )
        return True, str(path), ""

    def _check_from_error(self, name: str, exc: WebSyncError) -> Check:
        """把 Provider 操作异常转成 doctor 检查项，保留可执行指引。"""
        hint = "\n".join(exc.problems)
        detail = f"{exc.message}（{exc.code or exc.kind}）"
        if exc.problems:
            detail = f"{detail}；指引：{exc.problems[0]}"
        return Check(name, False, detail, SCOPE_ALL, hint=hint)

    def _doctor_tool(self) -> tuple[Tool | None, list[Check]]:
        tool = self.toolset.rclone
        if tool is None:
            failure = RcloneFailure(
                code=RCLONE_NOT_INSTALLED,
                kind=KIND_TOOL,
                summary="未找到 rclone",
            )
            detail, hint = self._doctor_failure(failure)
            return None, [
                Check(
                    "rclone",
                    False,
                    f"{detail}。安装：curl https://rclone.org/install.sh | sudo bash；"
                    "或 sudo apt-get install -y rclone；或把官方二进制放到项目 bin/rclone",
                    SCOPE_ALL,
                    hint=hint,
                )
            ]
        return tool, [Check("rclone", True, str(tool.path), SCOPE_ALL)]

    def _doctor_version(self, tool: Tool | None) -> Check:
        if tool is None:
            return Check("rclone 版本", False, "缺 rclone，无法读取版本", SCOPE_ALL)
        version = tools.probe_version(tool)
        return Check(
            "rclone 版本",
            bool(version),
            f"{tool.path}" + (f"（{version}）" if version else "（未取到版本号）"),
            SCOPE_ALL,
        )

    def _doctor_remote(
        self, tool: Tool | None, config_ok: bool
    ) -> tuple[bool, Check]:
        settings = self.settings
        if tool is None or not config_ok:
            return False, Check(
                "rclone remote",
                False,
                "缺 rclone 或 rclone 配置，无法检查 remote；先修上面两项",
                SCOPE_ALL,
            )
        try:
            result = self._run_raw(
                "listremotes",
                [],
                include_transfer_flags=False,
                timeout=META_TIMEOUT,
                failure_message="读取 rclone remote 失败",
            )
        except Cancelled:
            raise
        except WebSyncError as exc:
            return False, self._check_from_error("rclone remote", exc)
        if result.returncode != 0:
            raw = result.stderr or result.stdout
            failure = classify_rclone_failure(raw, result.returncode)
            assert failure is not None
            detail, hint = self._doctor_failure(failure, result)
            return False, Check("rclone remote", False, detail, SCOPE_ALL, hint=hint)
        names = parse_listremotes(result.stdout)
        if settings.remote_name not in names:
            detail = (
                f"remote {settings.remote_name} 不在 {settings.rclone_config} 中。"
                f"先跑：rclone config --config {settings.rclone_config}；"
                f"或 rclone config reconnect {settings.remote_name}: "
                f"--config {settings.rclone_config}"
            )
            return False, Check(
                "rclone remote",
                False,
                detail,
                SCOPE_ALL,
                hint=f"rclone config --config {settings.rclone_config}",
            )
        return True, Check(
            "rclone remote",
            True,
            f"{settings.remote_name}（{settings.rclone_config}）",
            SCOPE_ALL,
        )

    def _doctor_listing(self, remote_ok: bool) -> Check:
        if not remote_ok:
            return Check(
                "远端目录",
                False,
                "rclone、配置或 remote 尚未就绪，无法验证远端目录",
                SCOPE_ALL,
            )
        try:
            entries = self.list_entries(self.config.remote_dir)
        except WebSyncError as exc:
            return self._check_from_error("远端目录", exc)
        target = logical_to_rclone(self.settings, self.config.remote_dir)
        return Check(
            "远端目录",
            True,
            f"{target}，{len(entries)} 条",
            SCOPE_ALL,
        )

    def doctor(self) -> list[Check]:
        checks: list[Check] = []
        tool, tool_checks = self._doctor_tool()
        checks.extend(tool_checks)
        checks.append(self._doctor_version(tool))

        config_ok, config_detail, config_hint = self._config_readable()
        checks.append(
            Check("rclone 配置", config_ok, config_detail, SCOPE_ALL, hint=config_hint)
        )
        remote_ok, remote_check = self._doctor_remote(tool, config_ok)
        checks.append(remote_check)
        checks.append(self._doctor_listing(remote_ok))
        return checks

    def target_label(self, remote_dir: str) -> str:
        target = logical_to_rclone(self.settings, remote_dir)
        return f"Google Drive {target}"
