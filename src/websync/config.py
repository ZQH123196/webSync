"""配置加载与校验。

本模块是配置读取的唯一入口：其余模块只接受 :class:`Config`。
配置项不合法时一次性报完所有问题，再抛 :class:`WebSyncError`。
禁止任何模块在旁边自建 ``tomllib`` 读取路径。
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .errors import KIND_CONFIG, WebSyncError
from .paths import default_config_path, project_root
from .safety import (
    has_control_chars,
    logical_dir_problems,
    path_fragment_problems,
)

CONFIG_ENV = "WEBSYNC_CONFIG"

NOISE_SUFFIXES = ("-wal", "-shm", "-journal", ".part", ".sha256")

DEFAULT_SQLITE3 = "sqlite3"
DEFAULT_GOQUARK_CONFIG = "config/goquark.json"

PROVIDER_QUARK = "quark"
PROVIDER_GDRIVE = "gdrive"
SUPPORTED_PROVIDERS = (PROVIDER_QUARK, PROVIDER_GDRIVE)
DEFAULT_PROVIDER = PROVIDER_QUARK

DEFAULT_RCLONE_CONFIG = "config/rclone.conf"
DEFAULT_GDRIVE_REMOTE = "gdrive:"
DEFAULT_GDRIVE_ROOT = ""
DEFAULT_GDRIVE_TRANSFERS = 4
DEFAULT_GDRIVE_MULTI_THREAD_STREAMS = 8
DEFAULT_GDRIVE_CHUNK_SIZE = "64M"
DEFAULT_GDRIVE_FAST_LIST = True
DEFAULT_GDRIVE_RETRIES = 3
DEFAULT_GDRIVE_LOW_LEVEL_RETRIES = 10
DEFAULT_GDRIVE_ARCHIVE_DIRS = True
DEFAULT_QUARK_ARCHIVE_DIRS = False

CONFIG_TEMPLATE = """\
# WebSync 配置。跟着项目走，复制整个目录即可使用。
# 位置：<项目>/config/config.toml（可用环境变量 WEBSYNC_CONFIG 覆盖）
#
# 相对路径一律相对项目根目录解析，不随调用时的工作目录变化。

[remote]
# 默认中转仓 Provider。可选 quark 或 gdrive，缺省按 quark 兼容旧配置。
# 也可用 `websync --provider quark|gdrive ...` 临时覆盖。
provider = "quark"
# 逻辑远端中转目录。两种 Provider 都使用 /... 风格。
# quark 映射到夸克网盘路径；gdrive 映射到 remote + root 之下的子路径。
dir = "/我的项目/db"

[local]
# 上传目录。这里放什么就能传什么，不用登记。只有推库的机子需要。
# 本仓库内用相对路径，换机器不用改。
db_dir = "../../server/db/database"
# 下载目录。下载的文件落在这里，本地窗口一打开也在这里。
download_dir = "~/download"

[tools]
# 夸克工具。留空表示按名字在 PATH 与 ~/.local/bin 里自动探测。
# 显式写含路径分隔符的相对路径时，按项目根解析为绝对路径；裸名仍走探测。
# 使用 gdrive 时不需要安装 kuake 与 goquark，这两项可留空。
kuake_bin = ""
goquark_bin = ""
sqlite3_bin = "sqlite3"
# goquark 的登录态。kuake 缺凭证时复用这里面同一对 cookie。
# 放项目里，整包复制就能用。含会话 cookie，等同密码，不入 git。
goquark_config = "config/goquark.json"

[providers.quark]
# 夸克目录上传默认是否打包为不压缩 .tar。默认 false 兼容既有逐文件目录习惯。
# 可用 `websync upload --archive` 临时开启，`--no-archive` 临时关闭。
archive_dirs = false

[providers.gdrive]
# Google Drive + rclone 配置。使用 quark 时本段也会校验，但不会调用 rclone。
# rclone 可执行文件。留空表示依次在项目 bin/、PATH、~/.local/bin 里探测。
# 显式写含路径分隔符的相对路径（如 bin/rclone）按项目根解析为绝对路径。
rclone_bin = ""
# 独立的 rclone.conf 路径，相对项目根解析。权限建议 600，不入 git。
# 文件里含 OAuth token，等同密码；WebSync 不会打印它的内容。
rclone_config = "config/rclone.conf"
# rclone remote 必须写成 `<remote名>:` 或 `<remote名>:子路径`。
# remote 名不能含空白、斜杠或 ..；子路径与 root 不能含 .. 段或控制字符。
remote = "gdrive:"
# 可选逻辑根路径，拼接在 remote 子路径之后、[remote].dir 之前。
# 可带前导 /；会同时按 / 与反斜杠拆分拒绝 .. 段。
root = ""
# 传输并发与分块参数。均为显式配置，启动期校验。
transfers = 4
multi_thread_streams = 8
drive_chunk_size = "64M"
fast_list = true
retries = 3
low_level_retries = 10
# 目录上传默认打包为不压缩 .tar，并带 .sha256 旁文件。
# 可用 `websync upload --no-archive` 临时关闭，改为逐文件上传。
archive_dirs = true
"""


@dataclass(frozen=True)
class QuarkConfig:
    archive_dirs: bool


@dataclass(frozen=True)
class GdriveConfig:
    remote: str
    root: str
    rclone_bin: str
    rclone_config: Path
    transfers: int
    multi_thread_streams: int
    drive_chunk_size: str
    fast_list: bool
    retries: int
    low_level_retries: int
    archive_dirs: bool

    @property
    def remote_name(self) -> str:
        return self.remote.split(":", 1)[0]


@dataclass(frozen=True)
class Config:
    path: Path
    provider: str
    remote_dir: str
    db_dir: Path | None
    download_dir: Path
    kuake_bin: str
    goquark_bin: str
    sqlite3_bin: str
    goquark_config: Path
    quark: QuarkConfig
    gdrive: GdriveConfig

    def start_dir(self) -> Path:
        """下载目录。本地窗口一打开就落在这里。"""
        return self.download_dir.expanduser()

    def upload_files(self) -> list[Path]:
        """上传目录里能传的文件，按修改时间倒序。"""
        if self.db_dir is None or not self.db_dir.is_dir():
            return []
        picked = [entry for entry in self.db_dir.iterdir() if entry.is_file() and is_visible(entry.name)]
        picked.sort(key=lambda entry: entry.stat().st_mtime, reverse=True)
        return picked


def is_visible(name: str) -> bool:
    """临时文件与下载残留不算用户要看的东西。

    ``-wal`` / ``-shm`` / ``-journal`` 是 SQLite 的运行时文件，
    ``.part`` 是没下完的，``.sha256`` 是本工具自己的校验旁文件。
    """
    return not name.endswith(NOISE_SUFFIXES) and not name.startswith(".")


def config_path() -> Path:
    """配置文件的唯一解析出口。"""
    override = os.environ.get(CONFIG_ENV)
    if override:
        return Path(override).expanduser()
    return default_config_path()


def _absolute(raw: str) -> Path:
    """相对路径按**项目根目录**解析成绝对路径。

    两个理由：导出时子进程的 cwd 会切到暂存目录，不钉死就会
    「存在性检查」与「实际执行」用的不是同一个位置；配置跟着项目走，
    相对项目根才可复制，相对 cwd 则换个目录启动就失效。
    """
    path = Path(raw).expanduser()
    if path.is_absolute():
        return path
    return (project_root() / path).resolve()


def _string(table: dict, key: str, label: str, problems: list[str]) -> str | None:
    value = table.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        problems.append(f"{label} 必须是字符串")
        return None
    return value.strip()


def _integer(
    table: dict,
    key: str,
    default: int,
    label: str,
    problems: list[str],
    *,
    minimum: int,
) -> int:
    value = table.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        problems.append(f"{label} 必须是整数，收到 {value!r}")
        return default
    if value < minimum:
        problems.append(f"{label} 不能小于 {minimum}，收到 {value}")
        return default
    return value


def _boolean(table: dict, key: str, default: bool, label: str, problems: list[str]) -> bool:
    value = table.get(key, default)
    if not isinstance(value, bool):
        problems.append(f"{label} 必须是 true 或 false，收到 {value!r}")
        return default
    return value


def _size_suffix(raw: str) -> bool:
    """rclone 的 SizeSuffix：正数加可选单位，如 64M / 256M / 1G。"""
    if not raw:
        return False
    number = raw[:-1] if raw[-1].isalpha() else raw
    unit = raw[-1].upper() if raw[-1].isalpha() else ""
    if unit and unit not in "KMGTP":
        return False
    if not number.isdigit() or int(number) <= 0:
        return False
    return True


def _binary_setting(raw: str) -> str:
    """显式相对二进制路径按项目根解析；裸名留给 tools 探测 PATH。"""
    value = raw.strip()
    if not value:
        return ""
    if "/" in value or "\\" in value:
        return str(_absolute(value))
    return value


def _parse_quark(raw: dict, problems: list[str]) -> QuarkConfig:
    section = raw.get("providers")
    table: object = None
    if isinstance(section, dict):
        table = section.get("quark")
        if table is not None and not isinstance(table, dict):
            problems.append("[providers.quark] 必须是表")
            table = None
    quark_table: dict = table if isinstance(table, dict) else {}
    archive_dirs = _boolean(
        quark_table,
        "archive_dirs",
        DEFAULT_QUARK_ARCHIVE_DIRS,
        "[providers.quark].archive_dirs",
        problems,
    )
    return QuarkConfig(archive_dirs=archive_dirs)


def _parse_gdrive(raw: dict, problems: list[str]) -> GdriveConfig:
    section = raw.get("providers")
    table: object = None
    if isinstance(section, dict):
        table = section.get("gdrive")
        if table is not None and not isinstance(table, dict):
            problems.append("[providers.gdrive] 必须是表")
            table = None
    gdrive_table: dict = table if isinstance(table, dict) else {}

    remote_raw = _string(gdrive_table, "remote", "[providers.gdrive].remote", problems)
    remote = DEFAULT_GDRIVE_REMOTE if remote_raw is None else remote_raw
    if not remote:
        problems.append("[providers.gdrive].remote 不能为空")
    elif ":" not in remote:
        problems.append(
            f"[providers.gdrive].remote 必须形如 gdrive: 或 gdrive:子路径：{remote}"
        )
    else:
        name, subpath = remote.split(":", 1)
        if (
            not name
            or any(char.isspace() for char in name)
            or has_control_chars(name)
            or name in (".", "..")
            or any(char in name for char in "/\\")
        ):
            problems.append(f"[providers.gdrive].remote 的 remote 名不合法：{remote}")
        problems.extend(
            path_fragment_problems(subpath, "[providers.gdrive].remote 子路径")
        )

    root_raw = _string(gdrive_table, "root", "[providers.gdrive].root", problems)
    root = DEFAULT_GDRIVE_ROOT if root_raw is None else root_raw
    problems.extend(path_fragment_problems(root, "[providers.gdrive].root"))

    rclone_bin_raw = _string(gdrive_table, "rclone_bin", "[providers.gdrive].rclone_bin", problems)
    rclone_bin = _binary_setting("" if rclone_bin_raw is None else rclone_bin_raw)

    rclone_config_raw = _string(
        gdrive_table, "rclone_config", "[providers.gdrive].rclone_config", problems
    )
    if rclone_config_raw is None:
        rclone_config_raw = DEFAULT_RCLONE_CONFIG
    if not rclone_config_raw:
        problems.append("[providers.gdrive].rclone_config 不能为空")
        rclone_config = _absolute(DEFAULT_RCLONE_CONFIG)
    else:
        rclone_config = _absolute(rclone_config_raw)

    transfers = _integer(
        gdrive_table,
        "transfers",
        DEFAULT_GDRIVE_TRANSFERS,
        "[providers.gdrive].transfers",
        problems,
        minimum=1,
    )
    streams = _integer(
        gdrive_table,
        "multi_thread_streams",
        DEFAULT_GDRIVE_MULTI_THREAD_STREAMS,
        "[providers.gdrive].multi_thread_streams",
        problems,
        minimum=1,
    )
    chunk_raw = _string(
        gdrive_table, "drive_chunk_size", "[providers.gdrive].drive_chunk_size", problems
    )
    chunk = DEFAULT_GDRIVE_CHUNK_SIZE if chunk_raw is None else chunk_raw
    if not _size_suffix(chunk):
        problems.append(
            f"[providers.gdrive].drive_chunk_size 必须是正整数加可选单位（K/M/G/T/P）：{chunk}"
        )
    fast_list = _boolean(
        gdrive_table,
        "fast_list",
        DEFAULT_GDRIVE_FAST_LIST,
        "[providers.gdrive].fast_list",
        problems,
    )
    retries = _integer(
        gdrive_table,
        "retries",
        DEFAULT_GDRIVE_RETRIES,
        "[providers.gdrive].retries",
        problems,
        minimum=0,
    )
    low_level_retries = _integer(
        gdrive_table,
        "low_level_retries",
        DEFAULT_GDRIVE_LOW_LEVEL_RETRIES,
        "[providers.gdrive].low_level_retries",
        problems,
        minimum=0,
    )
    archive_dirs = _boolean(
        gdrive_table,
        "archive_dirs",
        DEFAULT_GDRIVE_ARCHIVE_DIRS,
        "[providers.gdrive].archive_dirs",
        problems,
    )

    return GdriveConfig(
        remote=remote,
        root=root,
        rclone_bin=rclone_bin,
        rclone_config=rclone_config,
        transfers=transfers,
        multi_thread_streams=streams,
        drive_chunk_size=chunk,
        fast_list=fast_list,
        retries=retries,
        low_level_retries=low_level_retries,
        archive_dirs=archive_dirs,
    )


def load(path: Path | None = None, *, provider: str | None = None) -> Config:
    """读取并校验配置。缺失或非法一律抛错，不做默认值兜底。

    ``provider`` 是命令行全局覆盖值；传入时先校验，再覆盖配置默认值。
    """
    target = path or config_path()
    if not target.is_file():
        raise WebSyncError(
            KIND_CONFIG,
            f"配置不存在：{target}",
            problems=["先跑 `websync init` 生成模板", f"或手工创建 {target}"],
        )
    try:
        raw = tomllib.loads(target.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise WebSyncError(KIND_CONFIG, f"配置不是合法 TOML：{target}", problems=[str(exc)]) from exc

    problems: list[str] = []
    remote = raw.get("remote", {})
    local = raw.get("local", {})
    tools = raw.get("tools", {})
    providers = raw.get("providers", {})

    if "databases" in raw:
        problems.append("[databases] 已取消：上传目录里的文件都会列出，不用登记")

    if not isinstance(remote, dict):
        problems.append("[remote] 必须是表")
        remote = {}
    if not isinstance(local, dict):
        problems.append("[local] 必须是表")
        local = {}
    if not isinstance(tools, dict):
        problems.append("[tools] 必须是表")
        tools = {}
    if not isinstance(providers, dict):
        problems.append("[providers] 必须是表")

    configured_provider = _string(remote, "provider", "[remote].provider", problems)
    selected_provider = (
        DEFAULT_PROVIDER if configured_provider is None else configured_provider.strip().lower()
    )
    if provider is not None:
        override = provider.strip().lower()
        if override not in SUPPORTED_PROVIDERS:
            problems.append(
                f"--provider 只接受 {' / '.join(SUPPORTED_PROVIDERS)}，收到 {provider}"
            )
        else:
            selected_provider = override
    if selected_provider not in SUPPORTED_PROVIDERS:
        problems.append(
            f"[remote].provider 只接受 {' / '.join(SUPPORTED_PROVIDERS)}，"
            f"收到 {configured_provider!r}"
        )

    remote_dir = str(remote.get("dir", "")).strip()
    problems.extend(logical_dir_problems(remote_dir, "[remote].dir"))

    db_dir_raw = str(local.get("db_dir", "")).strip()
    db_dir = _absolute(db_dir_raw) if db_dir_raw else None

    if "inbox_dir" in local:
        problems.append("[local].inbox_dir 已改名：用 download_dir")
    download_raw = str(local.get("download_dir", "")).strip()
    download_dir = Path(".") if not download_raw else _absolute(download_raw)
    if not download_raw:
        problems.append("[local].download_dir 不能为空")

    sqlite3_bin = _binary_setting(str(tools.get("sqlite3_bin", ""))) or DEFAULT_SQLITE3
    kuake_bin = _binary_setting(str(tools.get("kuake_bin", "")))
    goquark_bin = _binary_setting(str(tools.get("goquark_bin", "")))
    goquark_config = _absolute(
        str(tools.get("goquark_config", "")).strip() or DEFAULT_GOQUARK_CONFIG
    )

    quark = _parse_quark(raw, problems)
    gdrive = _parse_gdrive(raw, problems)

    if problems:
        raise WebSyncError(KIND_CONFIG, f"配置有问题：{target}", problems=problems)

    return Config(
        path=target,
        provider=selected_provider,
        remote_dir=remote_dir,
        db_dir=db_dir,
        download_dir=download_dir,
        kuake_bin=kuake_bin,
        goquark_bin=goquark_bin,
        sqlite3_bin=sqlite3_bin,
        goquark_config=goquark_config,
        quark=quark,
        gdrive=gdrive,
    )


def write_template(path: Path | None = None, *, force: bool = False) -> Path:
    """写出配置模板。目标已存在且未 force 时拒绝覆盖。"""
    target = path or config_path()
    if target.exists() and not force:
        raise WebSyncError(
            KIND_CONFIG,
            f"配置已存在：{target}",
            problems=["需要覆盖时加 --force"],
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(CONFIG_TEMPLATE, encoding="utf-8")
    return target
