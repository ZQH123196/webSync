"""夸克网盘 Provider：kuake 上传/列目录/建目录/删除，goquark 下载。"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from .. import remote, tools
from ..config import Config
from ..errors import KIND_CONFIG, KIND_TOOL, KIND_TRANSFER, KIND_VERIFY, WebSyncError
from ..paths import goquark_run_dir
from ..remote import RemoteEntry, join as remote_join
from ..safety import validate_delete_name, validate_entry_name
from ..tools import GOQUARK, KUAKE, Tool, Toolset
from ..transfer import CancelToken, run_command
from .base import SCOPE_ALL, SCOPE_PULL, Check, ProgressCallback, RemoteProvider

REMOTE_TIMEOUT = 120.0
LIST_TIMEOUT = 120.0


# ---------------------------------------------------------------- 凭证


def goquark_cookies(config: Config) -> dict[str, str]:
    """从 goquark 的登录态里取同一对 cookie。形状不对就当没有。"""
    path = config.goquark_config
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    session = payload.get("session")
    if not isinstance(session, dict):
        return {}
    cookies = session.get("cookies")
    if not isinstance(cookies, dict):
        return {}
    picked = {
        key: cookies[key]
        for key in ("__pus", "__puus")
        if isinstance(cookies.get(key), str) and cookies[key]
    }
    return picked if len(picked) == 2 else {}


def kuake_credential_source(config: Config) -> str:
    """凭证从哪来。doctor 显示用，也用于判断够不够。"""
    if os.environ.get("KUAKE_COOKIE"):
        return "环境变量 KUAKE_COOKIE"
    if os.environ.get("KUAKE_PUS") and os.environ.get("KUAKE_PUUS"):
        return "环境变量 KUAKE_PUS/KUAKE_PUUS"
    if goquark_cookies(config):
        return f"复用 {config.goquark_config}"
    return ""


def kuake_env(config: Config) -> dict[str, str]:
    """kuake 的凭证。

    已有环境变量优先，否则复用 goquark 的同一对 cookie。
    ``KUAKE_LOAD_DOTENV=0`` 关掉 kuake 自动加载当前目录 ``.env``：
    否则同一条命令在不同目录会用不同凭证。

    一份凭证都没有时直接报错。kuake 自己只回 ``INIT_ERROR``，
    那句话让人以为是环境变量没导出，实际是登录态没跟着项目走。
    """
    env = dict(os.environ)
    env["KUAKE_LOAD_DOTENV"] = "0"
    if env.get("KUAKE_COOKIE") or (env.get("KUAKE_PUS") and env.get("KUAKE_PUUS")):
        return env
    cookies = goquark_cookies(config)
    if not cookies:
        raise WebSyncError(
            KIND_CONFIG,
            "kuake 没有凭证",
            problems=[
                f"WebSync 复用 goquark 的登录态，缺 {config.goquark_config}",
                "登录态在用户主目录，不在项目里，换机器要单独拷这个文件",
                "或者设环境变量 KUAKE_PUS 与 KUAKE_PUUS",
            ],
        )
    env["KUAKE_PUS"] = cookies["__pus"]
    env["KUAKE_PUUS"] = cookies["__puus"]
    return env


def goquark_env(config: Config) -> dict[str, str]:
    """goquark 要可写配置目录，否则写日志失败且退出码仍是 0。

    复制出来的文件含 ``__pus``/``__puus``，等同密码，因此收紧到 0600，
    目录 0700。
    """
    source = config.goquark_config
    if not source.is_file():
        raise WebSyncError(
            KIND_TOOL,
            "goquark 未登录",
            problems=[f"缺少 {source}，先跑一次 goquark 登录"],
        )
    run_dir = goquark_run_dir()
    try:
        run_dir.mkdir(parents=True, exist_ok=True)
        run_dir.chmod(0o700)
        target = run_dir / "config.json"
        shutil.copyfile(source, target)
        target.chmod(0o600)
    except OSError as exc:
        raise WebSyncError(
            KIND_TOOL,
            f"goquark 运行目录不可用：{run_dir}",
            problems=[str(exc), "可用 XDG_CACHE_HOME 指到可写位置"],
        ) from exc
    return {
        **os.environ,
        "GOQUARK_CONFIG": str(target),
        "GOQUARK_DOWNLOAD_SERVICE": "off",
    }


# ---------------------------------------------------------------- 目录列表


def _entries_from_payload(payload: object) -> list[RemoteEntry]:
    if isinstance(payload, list):
        entries: list[RemoteEntry] = []
        for item in payload:
            entries.extend(_entries_from_payload(item))
        return entries
    if not isinstance(payload, dict):
        return []
    if isinstance(payload.get("list"), list):
        return _entries_from_payload(payload["list"])
    if "data" in payload:
        return _entries_from_payload(payload["data"])
    if "file_name" in payload or "name" in payload:
        raw_name = payload.get("file_name") if "file_name" in payload else payload.get("name")
        if not isinstance(raw_name, str):
            return []
        try:
            name = validate_entry_name(raw_name)
        except ValueError:
            return []
    else:
        return []
    size = payload.get("size")
    mtime = payload.get("mtime")
    return [
        RemoteEntry(
            name=name,
            size=size if isinstance(size, int) else 0,
            is_dir=bool(payload.get("dir")),
            mtime=float(mtime) if isinstance(mtime, (int, float)) else 0.0,
        )
    ]


def parse_listing(stdout: str) -> list[RemoteEntry]:
    """解析 ``kuake list`` 的输出。``--stream`` 是行 JSON，兼容整体信封。

    列表一律走 ``kuake list --stream``。不用 ``goquark ls``：它只回 100 条，
    且不报截断，静默丢数据。
    """
    text = stdout.strip()
    if not text:
        return []

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) == 1:
        try:
            payload = json.loads(lines[0])
        except json.JSONDecodeError as exc:
            raise WebSyncError(
                KIND_VERIFY,
                "无法解析远端目录列表",
                problems=[str(exc), text[:200]],
            ) from exc
        return _entries_from_payload(payload)

    entries: list[RemoteEntry] = []
    parsed_all = True
    for line in lines:
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            parsed_all = False
            break
        entries.extend(_entries_from_payload(payload))
    if parsed_all:
        return entries

    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise WebSyncError(
            KIND_VERIFY,
            "无法解析远端目录列表",
            problems=[str(exc), text[:200]],
        ) from exc
    return _entries_from_payload(payload)


def list_dir(
    tool: Tool,
    remote_dir: str,
    env: dict[str, str] | None = None,
    cancel: CancelToken | None = None,
) -> list[RemoteEntry]:
    """读远端目录。

    退出码非零一律报错。部分列表比没有列表更危险：预检、字节数核对、
    校验文件存在性都建在它上面，少一条就会被当成「远端没有」。
    """
    result = run_command(
        [str(tool.path), "list", remote_dir, "--stream"],
        env=env,
        timeout=LIST_TIMEOUT,
        cancel=cancel,
    )
    if result.returncode != 0:
        raise WebSyncError(
            KIND_TRANSFER,
            f"读取远端目录失败：{remote_dir}",
            problems=[result.tail],
        )
    return parse_listing(result.stdout)


# ---------------------------------------------------------------- 信封解析


def parse_kuake_envelope(stdout: str, action: str) -> dict:
    """kuake 的 stdout 是 JSON 信封。解析不了说明这条命令没走到正常路径。"""
    text = stdout.strip()
    if not text:
        raise WebSyncError(KIND_TRANSFER, f"{action}没有返回任何内容", problems=["看命令日志"])
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise WebSyncError(
            KIND_TRANSFER,
            f"{action}的输出不是 JSON",
            problems=[str(exc), text[-400:]],
        ) from exc
    if not isinstance(payload, dict):
        raise WebSyncError(KIND_TRANSFER, f"{action}的返回不是对象", problems=[text[-400:]])
    return payload


def require_upload_ok(result_stdout: str, expected: int, name: str) -> None:
    """判定一次上传真的落地了。

    kuake 遇同名会返回 ``success: true`` 与 ``SKIPPED``，退出码也是 0。
    只认退出码会把「静默跳过」当成成功，这里必须解析信封。
    """
    payload = parse_kuake_envelope(result_stdout, f"上传 {name}")
    code = str(payload.get("code", ""))
    if payload.get("success") is not True:
        raise WebSyncError(
            KIND_TRANSFER,
            f"上传失败：{name}",
            problems=[str(payload.get("message") or code or "未知原因")],
        )
    if code != "OK":
        hint = "kuake 遇同名默认跳过，且不比对大小" if code == "SKIPPED" else "换一个时间戳前缀重来"
        raise WebSyncError(
            KIND_VERIFY,
            f"上传未真正写入：{name}（{code}）",
            problems=[str(payload.get("message") or ""), hint],
        )
    data = payload.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("size"), int):
        raise WebSyncError(
            KIND_TRANSFER,
            f"上传返回缺 size：{name}",
            problems=[str(payload)[:400]],
        )
    if data["size"] != expected:
        raise WebSyncError(
            KIND_VERIFY,
            f"上传字节数不一致：{name}",
            problems=[f"本地 {expected} B，服务端报告 {data['size']} B"],
        )


class QuarkProvider(RemoteProvider):
    name = "quark"
    label = "夸克网盘"
    supports_archive = True
    same_name_hint = "kuake 遇同名会静默跳过且不比对大小，换一个时间戳前缀重来"

    @property
    def default_archive_dirs(self) -> bool:
        return self.settings.archive_dirs

    def __init__(self, config: Config, toolset: Toolset) -> None:
        self.config = config
        self.toolset = toolset
        self.settings = config.quark

    # ---------------- 基础操作 ----------------

    def list_entries(
        self,
        remote_dir: str,
        *,
        cancel: CancelToken | None = None,
        allow_missing: bool = False,
        include_sidecars: bool = False,
    ) -> list[RemoteEntry]:
        kuake = self.toolset.require(KUAKE)
        entries = list_dir(
            kuake, remote_dir, env=kuake_env(self.config), cancel=cancel
        )
        return remote.sorted_entries(entries, include_sidecars=include_sidecars)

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
        kuake = self.toolset.require(KUAKE)
        result = run_command(
            [str(kuake.path), "create", name, remote_dir],
            env=kuake_env(self.config),
            timeout=REMOTE_TIMEOUT,
            cancel=cancel,
        )
        if result.returncode != 0:
            raise WebSyncError(
                KIND_TRANSFER,
                f"建目录失败：{remote_join(remote_dir, name)}",
                problems=[result.tail],
            )
        payload = parse_kuake_envelope(result.stdout, f"建目录 {name}")
        if payload.get("success") is not True:
            raise WebSyncError(
                KIND_TRANSFER,
                f"建目录被拒绝：{remote_join(remote_dir, name)}",
                problems=[str(payload.get("message", ""))],
            )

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
        kuake = self.toolset.require(KUAKE)
        result = run_command(
            [str(kuake.path), "upload", str(local), remote_join(remote_dir, name)],
            env=kuake_env(self.config),
            timeout=None,
            on_progress=on_progress,
            cancel=cancel,
        )
        if result.returncode != 0:
            raise WebSyncError(KIND_TRANSFER, f"上传失败：{name}", problems=[result.tail])
        require_upload_ok(result.stdout, local.stat().st_size, name)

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
        goquark = self.toolset.require(GOQUARK)
        result = run_command(
            [str(goquark.path), "download", remote_join(remote_dir, name), str(local_part)],
            env=goquark_env(self.config),
            timeout=None,
            on_progress=on_progress,
            cancel=cancel,
        )
        # goquark 失败时退出码仍是 0，只能认 stdout 里的 OK 行。
        if "OK path=" not in result.stdout:
            raise WebSyncError(KIND_TRANSFER, f"下载失败：{name}", problems=[result.tail])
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
        kuake = self.toolset.require(KUAKE)
        result = run_command(
            [str(kuake.path), "delete", remote_join(remote_dir, name)],
            env=kuake_env(self.config),
            timeout=REMOTE_TIMEOUT,
            cancel=cancel,
        )
        if result.returncode != 0:
            raise WebSyncError(
                KIND_TRANSFER,
                f"删除失败：{name}",
                problems=[result.tail],
            )
        payload = parse_kuake_envelope(result.stdout, f"删除 {name}")
        if payload.get("success") is not True:
            raise WebSyncError(
                KIND_TRANSFER,
                f"删除被拒绝：{name}",
                problems=[str(payload.get("message", ""))],
            )

    # ---------------- 自检 ----------------

    def doctor(self) -> list[Check]:
        config = self.config
        checks: list[Check] = []
        for name, tool in ((KUAKE, self.toolset.kuake), (GOQUARK, self.toolset.goquark)):
            if tool is None:
                checks.append(Check(name, False, "未找到可执行文件"))
            else:
                version = tools.probe_version(tool)
                checks.append(
                    Check(
                        name,
                        True,
                        f"{tool.path}" + (f"（{version}）" if version else ""),
                    )
                )

        source = kuake_credential_source(config)
        checks.append(
            Check(
                "kuake 凭证",
                bool(source),
                source or f"{config.goquark_config} 里缺 __pus/__puus",
                SCOPE_ALL,
            )
        )

        if self.toolset.kuake is None:
            checks.append(Check("远端目录", False, "缺 kuake，无法列远端", SCOPE_ALL))
        else:
            try:
                files = list_dir(
                    self.toolset.kuake, config.remote_dir, env=kuake_env(config)
                )
            except WebSyncError as exc:
                checks.append(
                    Check("远端目录", False, exc.message, SCOPE_ALL, hint="\n".join(exc.problems))
                )
            else:
                entries = remote.sorted_entries(files)
                checks.append(
                    Check(
                        "远端目录",
                        True,
                        f"{config.remote_dir}，{len(entries)} 条",
                        SCOPE_ALL,
                    )
                )

        if self.toolset.goquark is not None:
            ok = bool(goquark_cookies(config))
            checks.append(
                Check(
                    "goquark 登录",
                    ok,
                    "会话 cookie 齐全" if ok else f"{config.goquark_config} 缺 __pus/__puus",
                    SCOPE_PULL,
                )
            )
        return checks

    def target_label(self, remote_dir: str) -> str:
        return f"夸克 {remote_dir}"
