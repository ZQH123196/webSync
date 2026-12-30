"""推库与拉库的操作说明。

单独成模块的理由：TUI 的 ``?`` 与 ``websync steps`` 讲同一份话，
而且路径与命令要取当前配置、按 Provider 动态生成。
渲染层只负责摆位置，不改文案。
"""

from __future__ import annotations

from .config import PROVIDER_GDRIVE, Config

STEPS_TEMPLATE = """\
这台机器的操作步骤

上传目录（[local].db_dir）
{upload_dir}
远端目录（[remote].dir）
{remote_dir}
目录归档开关（[providers.quark].archive_dirs）
{archive_mode}

推库（本机 → 网盘）
1. ./start_webSync.sh
2. 按 2 切到本地窗口。
3. 按 g，填上面的上传目录。
4. 光标移到 novel.db，按 u。
5. 按 y 或回车，确认导出并上传。
6. 看到「快照通过完整性检查」与「完成」，这一份就传完了。
7. 要传 system.db 时，重复第 4 步。

拉库（网盘 → 本机）
1. ./start_webSync.sh
2. 按 1 切到远端窗口。
3. 光标移到 20261031112851-novel.db，按 d。
4. 落到本地当前目录。按 h 可以重做上一次传输。

落地到 trans-app
1. 停掉 trans-app。
2. 把 20261031112851-novel.db 改名为 novel.db，替换
   apps/server/db/database/ 下的同名文件。
3. 启动 trans-app。
"""

HELP_TEXT = """\
WebSync 说明

导出 db 没有单独命令。选中 SQLite 文件按 u，上传流程自动导出快照。
WebSync 替你执行 sqlite3 .backup，不用另跑命令，也不用停 trans-app。

SQLite 文件的上传流程
1. sqlite3 .backup 导出一致快照。直接复制会拿到撕裂副本，所以不复制。
2. 快照跑 PRAGMA integrity_check。不通过就中止，不传坏库。
3. 远端名 = 北京时间前缀 + 原文件名，例如 20261031112851-novel.db。
4. 主文件旁附 .sha256，供拉库的机器校验内容。
5. 上传后核对远端字节数。远端已有同名文件直接拒绝，不覆盖。

哪些文件走快照
文件头前 16 字节是 SQLite format 3 的文件才做快照，不看扩展名。
所以 novel.db 与 novel.db.bak-* 都走快照，.txt 这类文件原样上传。

按键
1 远端  2 本地  u 上传  d 下载  Enter 进入  Backspace 上级
g 跳转  h 历史  r 刷新  ? 说明  Esc 中断  q 退出

下载
1. 按 1 切到远端窗口，选中文件按 d。
2. 有 .sha256 就校验内容，没有只核对字节数。

目录与归档
- [providers.quark].archive_dirs = false 时逐文件上传，保持目录结构（默认）。
- 开启后目录打包为不压缩 20261031112851-目录名.tar，并带 .sha256 旁文件。
- 命令行可用 --archive / --no-archive 临时覆盖配置。
- 下载归档约定的 .tar 会自动校验并安全解包到本地目录。

注意
- 别传 novel.db.bak-* 这类旧备份，会白占一次快照与上传。
- .db-wal 与 .db-shm 不显示在列表里，不要手工传。
- 上传中按 Esc 中断。按 q 退出会先杀掉上传进程。
"""

GDRIVE_STEPS_TEMPLATE = """\
这台机器的操作步骤（Google Drive + rclone）

上传目录（[local].db_dir）
{upload_dir}
下载目录（[local].download_dir）
{download_dir}
逻辑远端目录（[remote].dir → rclone 目标）
{remote_dir}  →  {rclone_target}
rclone 配置（权限 600，不入 git）
{rclone_config}
目录归档开关（[providers.gdrive].archive_dirs）
{archive_mode}

推库（本机 → Google Drive）
方式一：交互界面
1. ./start_webSync.sh --provider gdrive
2. 按 2 切到本地窗口。
3. 按 g，填上面的上传目录。
4. 光标移到 novel.db，按 u；SQLite 会先导出快照并校验完整性。
5. 按 y 或回车，确认导出并上传；看到「完成」即结束。

方式二：非交互命令
1. ./start_webSync.sh --provider gdrive upload {upload_example}
2. 需要指定远端目录时加 --to /子目录；需要固定前缀时加 --prefix 20261031112851。
3. 传整个目录时按上面的归档开关打包 .tar，或加 --no-archive 逐文件上传。

拉库（Google Drive → 本机）
方式一：交互界面
1. ./start_webSync.sh --provider gdrive
2. 按 1 切到远端窗口，选中条目按 d。
3. 下载完成落到本地当前目录。

方式二：非交互命令
1. ./start_webSync.sh --provider gdrive ls
2. ./start_webSync.sh --provider gdrive download 20261031112851-novel.db --to {download_dir}
3. 归档约定的 .tar 会自动校验并安全解包到目标目录。

落地到 trans-app
1. 停掉 trans-app。
2. 把 20261031112851-novel.db 改名为 novel.db，替换
   apps/server/db/database/ 下的同名文件。
3. 启动 trans-app。
"""

GDRIVE_HELP_TEXT = """\
WebSync 说明（Google Drive + rclone）

导出 db 没有单独命令。选中 SQLite 文件按 u，上传流程自动导出快照。
WebSync 调用官方 rclone CLI，不依赖 FUSE 挂载，也不自己实现 OAuth。

SQLite 文件的上传流程
1. sqlite3 .backup 导出一致快照。直接复制会拿到撕裂副本，所以不复制。
2. 快照跑 PRAGMA integrity_check。不通过就中止，不传坏库。
3. 远端名 = 北京时间前缀 + 原文件名，例如 20261031112851-novel.db。
4. 先传 .sha256 旁文件，再传主文件；上传后核对远端字节数。
5. 远端已有同名文件直接拒绝，不覆盖。

目录与归档
- [providers.gdrive].archive_dirs = true 时，目录打包为不压缩
  20261031112851-目录名.tar，并带 .sha256 旁文件。
- 下载这种归档约定的 .tar 会自动校验并安全解包到本地目录。
- 关闭归档后按原有逐文件流程上传，保留目录结构。
- 归档不含符号链接与特殊文件，只含普通文件与目录。

按键
1 远端  2 本地  u 上传  d 下载  Enter 进入  Backspace 上级
g 跳转  h 历史  r 刷新  ? 说明  Esc 中断  q 退出

下载
1. 按 1 切到远端窗口，选中文件按 d。
2. 有 .sha256 就校验内容，没有只核对字节数。
3. 先写 .part 再原子改名；失败清理 .part，不留下半成品。

代理与网络
- 子进程原样继承 http_proxy / https_proxy / no_proxy（大小写都透传）。
- 本机代理机器把代理变量导出后再启动 WebSync。
- Colab 等海外环境直连时不要设置代理变量。

注意
- 别传 novel.db.bak-* 这类旧备份，会白占一次快照与上传。
- .db-wal 与 .db-shm 不显示在列表里，不要手工传。
- 上传中按 Esc 中断。按 q 退出会先杀掉上传进程。
- rclone 的 token 只放在 rclone_config 指向的文件里，权限设为 600。
"""


def _gdrive_target(config: Config) -> str:
    from .providers.rclone import logical_to_rclone

    return logical_to_rclone(config.gdrive, config.remote_dir)


def build_help_text(config: Config) -> str:
    """拼出这台机器的说明。路径与命令取当前配置与 Provider。"""
    upload = str(config.db_dir) if config.db_dir else "未配置（只拉库的机器不需要）"
    if config.provider == PROVIDER_GDRIVE:
        archive_mode = "开启：目录打包为不压缩 .tar" if config.gdrive.archive_dirs else "关闭：逐文件上传"
        upload_example = (
            f"{config.db_dir / 'novel.db'}" if config.db_dir else "/path/to/novel.db"
        )
        steps = GDRIVE_STEPS_TEMPLATE.format(
            upload_dir=upload,
            download_dir=config.start_dir(),
            upload_example=upload_example,
            remote_dir=config.remote_dir,
            rclone_target=_gdrive_target(config),
            rclone_config=config.gdrive.rclone_config,
            archive_mode=archive_mode,
        )
        return f"{steps}\n{GDRIVE_HELP_TEXT}"
    archive_mode = (
        "开启：目录打包为不压缩 .tar" if config.quark.archive_dirs else "关闭：逐文件上传"
    )
    steps = STEPS_TEMPLATE.format(
        upload_dir=upload,
        remote_dir=config.remote_dir,
        archive_mode=archive_mode,
    )
    return f"{steps}\n{HELP_TEXT}"
