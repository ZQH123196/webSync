# WebSync

云端中转：在多台机器之间传文件。SQLite 库会先做一致快照，其他文件原样上传。

支持两种中转仓 Provider：

| Provider | 实现 | 适用环境 |
|---|---|---|
| `quark`（默认） | `kuake` 上传/列目录，`goquark` 下载 | 本机、AutoDL 等可访问夸克网盘的机器 |
| `gdrive` | 官方 `rclone` CLI，不依赖 FUSE | Google Colab（AI Ultra 自带大空间 Google Drive）等 |

## 架构

```mermaid
flowchart TD
    CLI["CLI（websync 子命令）"] --> OPS["ops 业务流程"]
    TUI["TUI（Textual 界面）"] --> OPS
    CFG["config.py 唯一配置入口"] --> OPS
    OPS --> REG["Provider 注册表 / 选择器"]
    REG --> QUARK["QuarkProvider"]
    REG --> GDRIVE["GdriveProvider"]
    QUARK --> KUAKE["kuake：上传 / 列目录 / 建目录 / 删除"]
    QUARK --> GOQUARK["goquark：下载"]
    GDRIVE --> RCLONE["rclone：copyto / lsjson / mkdir / deletefile / purge"]
    OPS --> TRANSFER["transfer.py：子进程、进度、命令日志"]
    OPS --> ARCHIVE["archive.py：确定性 tar 与安全解包"]
    OPS --> EXPORT["export.py：sqlite3 .backup 快照"]
```

分层约束：

1. `providers/base.py` 定义统一 Provider 契约：列出目录、stat/exists、上传文件、下载文件、建目录、删除、doctor 自检。
2. `ops.py` 负责跨 Provider 的统一业务流程：快照、时间戳命名、`.sha256` 旁文件、同名拒绝、字节数核对、重试、归档与校验。
3. TUI 与 CLI 只调用 `ops` 的公开函数，不直接拼某个网盘的子进程命令。
4. 配置只从 `config.py` 读取并在启动期校验；非法 Provider 或非法 gdrive 配置直接报配置错误并一次列全问题。
5. 错误分类用显式字段 `kind`、`code`、`problems` 承载，不靠异常继承层级。

## 为什么是独立工具

本仓库是 trans-app 的配套工具，但它是独立仓库，可以单独 clone 与运行。

trans-app 并不部署在所有机器上。有些机器只跑 sglang-omni，有些只跑 alignServer。
WebSync 因此不挂在 WebUI 里，也不读 trans-app 的配置。

## 夸克网盘（quark Provider）

两个上游工具分工固定，不要互换：

| 工具 | 用途 | 实测速度 |
|---|---|---|
| `kuake` | 上传、列目录、建目录、删除 | 1.6 GB 用 356 s，约 4.80 MB/s，已接近客户端天花板 |
| `goquark` | 下载 | 1.6 GB 用 40–175 s，分块并发，20–45 MB/s |

`kuake` 不能下一个 1.6 GB 的文件：它拒绝大于 144 MiB 的下载。
所以拉库只能走 `goquark`。`kuake` 不只用于上传，列远端目录也靠它。
所以**拉库的机器同样需要 `kuake`**，`goquark` 只负责取文件。

两个工具都是非官方客户端，AGPL-3.0。`kuake` 上游不发布校验文件，
只能确认下载成功；`goquark` 会比对上游的 `SHA256SUMS`，不匹配就拒绝安装。

### 夸克安装

```bash
cd websync           # 本仓库根目录，目录名随 clone 而定
./install.sh         # 默认 provider=quark：装 uv、Python 环境、kuake、goquark
./start_webSync.sh   # 进交互界面
```

`install.sh` 一条龙做完五件事：

1. 没有 `uv` 就装（官方脚本，落 `~/.local/bin`，不需要 sudo）。
2. `uv sync --frozen` 建 `.venv`。启动时因此不用联网装依赖。
3. 把 `kuake` 与 `goquark` 装进 `<项目>/bin/`，随项目复制走，
   不碰 `~/.local/bin`，也不用改 PATH。
4. 把 goquark 登录态收进 `config/goquark.json`。项目里已有就不动。
5. 自检三个版本号。

**已经装好的不会重复下载。** `bin/` 里存在非空的 `kuake` / `goquark`
就直接跳过，连版本号都不查。裸名与带版本号的名字
（`kuake-v1.5.0-linux-amd64` 这种）都认。

可执行位丢了会自动补上。压缩包、网盘、U 盘拷贝经常把它丢掉，
文件本身是好的。只有空文件才当作没装。

**离线也能装。** 把一份带 `bin/` 的目录拷过去，`./install.sh` 会跳过下载，
只剩 uv 装 Python 依赖那一步。GitHub 取不到版本号时会在 20 秒内失败，
给出「拷 bin」与「手工下载」两条路，不会挂住。

要重装夸克外部工具加 `--force`：

```bash
./install.sh --force
INSTALL_DIR=/opt/bin ./install.sh   # 装到别处，此时需要它在 PATH 里
```

注意 `bin/` 在 gitignore 里。用 `cp -r` 复制目录会带走它，
`git clone` 不会，克隆后要跑一次 `./install.sh`。

## Google Drive + rclone（gdrive Provider）

只用官方 `rclone` CLI。不假设 FUSE 挂载，不自己实现 OAuth。
使用 gdrive 的机器不需要安装 `kuake` 与 `goquark`。

### 1. 安装 rclone 与 Python 环境

优先方式：

```bash
cd websync
./install.sh --provider gdrive   # 安装/校验 uv，执行 uv sync，跳过 kuake/goquark 并检查 rclone
```

`install.sh --provider gdrive` 会：

1. 缺 `uv` 时安装 `uv`；随后执行 `uv sync --frozen` 创建或校验 `.venv` 环境。
2. 跳过 `kuake` 与 `goquark` 下载，也跳过 `goquark` 登录态。
3. 检查 `bin/rclone`、PATH、`~/.local/bin/rclone`。
4. 找到就打印 rclone 版本；找不到就打印安装命令并以非零退出。

手工方式（不使用 `install.sh`）：

```bash
cd websync
uv sync --frozen
curl https://rclone.org/install.sh | sudo bash
# 或 sudo apt-get install -y rclone
# 或把官方二进制放到 <项目>/bin/rclone
```

`./start_webSync.sh --provider gdrive doctor` 可检查环境。

### 2. 一次性授权 rclone

`rclone.conf` 独立存放在项目里，默认 `config/rclone.conf`，相对项目根解析。
**这个文件含 OAuth token，等同密码，必须权限 600，不能进 git。**
仓库 `.gitignore` 已忽略 `config/*.conf`、`config/*token*`、`config/*secret*`。
WebSync 只记录配置路径，不打印配置内容与 token。

本机有浏览器：

```bash
chmod 700 config
rclone config --config config/rclone.conf
# 依次选择：n 新建 remote -> 名字填 gdrive -> 类型选 drive ->
# client_id/client_secret 留空 -> scope 选 1 或 3 ->
# 按提示浏览器授权 -> 完成后确认 remote 名为 gdrive
chmod 600 config/rclone.conf
```

无浏览器机器 / Colab：

1. 在**有浏览器**的机器执行 `rclone authorize "drive"`。
2. 复制命令输出的整段 token JSON。
3. 在目标机器执行 `rclone config --config config/rclone.conf`，新建同名 remote `gdrive`，
   类型选 `drive`，在 token 询问处粘贴这段 JSON。
4. 或直接把已授权机器的 `rclone.conf` 复制到目标机器同一位置，并 `chmod 600`。
5. 用 `rclone listremotes --config config/rclone.conf` 确认能看到 `gdrive:`。

Colab 里不要把 token 写进会公开的 notebook 或仓库文件。

### 3. gdrive 配置示例

```toml
[remote]
provider = "gdrive"
dir = "/我的项目/db"

[local]
db_dir = "../../server/db/database"
download_dir = "~/download"

[providers.gdrive]
rclone_bin = ""                         # 留空按项目 bin/ → PATH → ~/.local/bin 探测；含 / 的相对路径按项目根解析
rclone_config = "config/rclone.conf"    # 相对项目根；权限 600；不入 git
remote = "gdrive:"                      # 或 gdrive:子路径；remote 名不能含空格、斜杠或 ..
root = ""                               # 可选逻辑根路径，可 / 开头；不能含 .. 段或控制字符
transfers = 4                           # 并发传输数，启动期校验 > 0
multi_thread_streams = 8                # 大文件下载多线程数，校验 > 0
drive_chunk_size = "64M"                # Drive 分块大小，正整数 + K/M/G/T/P
fast_list = true                        # 是否带 --fast-list
retries = 3                             # rclone 高层重试次数
low_level_retries = 10                  # rclone 低层重试次数
archive_dirs = true                     # 目录上传默认打包为不压缩 .tar
```

逻辑远端路径解析规则：`[remote].dir` 与夸克一样用 `/...` 风格。
gdrive 的目标路径 = `remote` 的 remote 名与子路径 + `root` + `[remote].dir`。
例如 `remote = "gdrive:备份"`、`root = "/WebSync"`、`dir = "/db"` 映射为
`gdrive:备份/WebSync/db`。`dir = "/"` 映射到 remote 根。

启动期会校验路径安全：`remote` 冒号后的子路径与 `root` 会同时按 `/` 与 `\`
拆分，任何 `..` 段、反斜杠路径穿越与控制字符都直接报配置错误（退出码 2）；
`root` 允许前导 `/`。`[remote].dir` 与 CLI `--to` 必须非空、以 `/` 开头，
不能包含 `..` 段、反斜杠或控制字符。

名称校验分成两类：

- **路径安全校验**（列表、上传、下载、递归、建目录、`stat`、`download`）：
  只拒绝空名、`.`、`..`、路径分隔符 `/` 与 `\`、控制字符（C0 + DEL）；
  普通文件名字符 `* ? [ ]` 合法，可正常列目录、上传、下载与归档。
- **删除类 CLI 输入防护**（`rm`、`delete_remote` 与 Provider `delete`）：
  在路径安全基础上额外拒绝通配符 `* ? [ ]`，避免误删多个文件。

远端目录列表遇到路径不安全条目（如 `../evil`、`a/b`、控制字符）时逐条跳过，
保留其余合法条目，不让单个坏条目阻断整个目录；顶层 JSON 整体无法解析时才报错。
`pull`/`pull_tree` 对直接传入的 `RemoteEntry` 仍做路径安全校验并拒绝，
避免在本地拼接路径时越出目标目录。

### 4. 代理与网络

- WebSync 启动 rclone 子进程时**原样继承**环境变量。
- `http_proxy`、`https_proxy`、`no_proxy` 以及大写形式全部透传，不做清理或改写。
- 本机走代理时（示例 `http://127.0.0.1:10808`）：

```bash
export http_proxy=http://127.0.0.1:10808
export https_proxy=http://127.0.0.1:10808
export no_proxy=localhost,127.0.0.1
./start_webSync.sh --provider gdrive doctor
```

- Colab 等海外环境直连时不要设置代理变量；已有代理变量先 `unset`：

```bash
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY all_proxy ALL_PROXY no_proxy NO_PROXY
```

- `install.sh` 下载 GitHub 工具时会清理代理变量；这与运行时 rclone 的代理透传互不影响。

### 5. 传输行为与边界

- SQLite 文件先 `sqlite3 .backup` 导出一致快照并跑 `PRAGMA integrity_check`；非 SQLite 原样上传。
- 远端命名统一为北京时间 14 位前缀 `YYYYMMDDHHMMSS-<原名>`。
- 先查远端同名，存在即拒绝，不覆盖。
- 先传 `.sha256` 旁文件，再传主文件，最后核对远端字节数（退避重试）。
- 上传后核对字节数与旁文件；下载先写 `.part`，校验大小与 `.sha256` 后原子改名。
- 下载失败会清理 `.part`，不把半成品留在目标目录。
- 进度通过 `rclone --progress --stats 1s --stats-one-line` 输出解析到现有进度条。
- 重试与续传边界：
  - 单次 rclone 调用内，rclone 按 `--retries` 与 `--low-level-retries` 自动重试瞬态错误。
  - Drive 上传在单次 rclone 调用内使用 rclone 原生分块/可续传会话；下载使用 `--multi-thread-streams`。
  - WebSync 按 Esc 会杀掉 rclone 进程；失败、中断或退出后清理暂存文件与 `.part`。
  - gdrive 不提供跨 WebSync 运行的断点续传：快照与暂存每次重建，`.part` 会删除，重跑从头开始。
  - 夸克 `kuake` 自身的断点续传状态在 `$TMPDIR/kuake_upload_state/`，保留原有行为。

### 6. 目录归档模式

`gdrive` 默认 `[providers.gdrive].archive_dirs = true`；
`quark` 默认 `[providers.quark].archive_dirs = false`，向后兼容既有逐文件目录习惯。
任一 Provider 开启归档后，目录上传时：

1. 在暂存目录打包成**不压缩** `.tar`。
2. 成员按相对路径排序，只含普通文件与目录，不带绝对路径与 `..`，跳过符号链接与特殊文件。
3. 命名 `<14位北京时间日期>-<目录名>.tar`，14 位前缀必须是 `parse_snapshot`
   认可的合法北京时间日期时间，并生成 `.sha256` 旁文件。
4. 按统一流程先传 `.sha256`，再传 `.tar`，之后核对远端字节数。

下载带归档约定的 `.tar`（名字满足 `<14位北京时间日期>-<名字>.tar` 且日期可被
`parse_snapshot` 解析；非法日期的 `.tar` 只按普通文件下载，不自动解包）时：

1. 先按普通文件流程校验大小与 `.sha256`。
2. 解包到目标同级的临时目录 `.websync-extract-*`。
3. 逐项拒绝绝对路径、`..`、路径逃逸、控制字符、符号链接与硬链接。
4. 全部校验通过后再原子改名为 `<14位>-<目录名>/`。
5. 任一步失败都删除临时目录，不污染目标目录，也不留下 `.tar`。

命令行可用 `--archive` 或 `--no-archive` 临时覆盖配置。
关闭归档后，目录走逐文件上传：建远端目录，再为每个文件导出快照并上传与 `.sha256`。
两种模式的区别：

| 模式 | 适合 | 限制 |
|---|---|---|
| 归档 `.tar`（gdrive 默认；quark 配置开启后） | Colab 大包、大量小文件、减少远端对象数 | 不压缩；需要暂存与本地解包空间；不含符号链接 |
| 逐文件（`archive_dirs = false`；quark 默认） | 可以按文件续传、远端可单看单下 | 远端对象多，列目录与大包耗时更高 |

### 7. 实战命令

本地机器（推库）：

```bash
# 以 gdrive 为例
export http_proxy=http://127.0.0.1:10808
export https_proxy=http://127.0.0.1:10808
./start_webSync.sh --provider gdrive doctor
./start_webSync.sh --provider gdrive upload ../../server/db/database/novel.db
./start_webSync.sh --provider gdrive upload ../../server/db/database/备份目录
# 多路径共享同一批次前缀（适合成对备份 novel.db + system.db）
./start_webSync.sh --provider quark upload ../../server/db/database/novel.db ../../server/db/database/system.db --json
```

AutoDL（拉库）：

```bash
cd websync
./install.sh --provider gdrive
# 放入 config/rclone.conf 并 chmod 600
./start_webSync.sh --provider gdrive ls
./start_webSync.sh --provider gdrive download 20261029100147-novel.db --to ~/download
```

Colab（直接跑非交互命令）：

```bash
!cd websync && uv sync --frozen
# 写入 config/rclone.conf（权限 600）或使用 rclone config 生成
!unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY no_proxy NO_PROXY
!cd websync && ./start_webSync.sh --provider gdrive doctor
!cd websync && ./start_webSync.sh --provider gdrive upload /content/drive/MyDrive/db.tar --to /
!cd websync && ./start_webSync.sh --provider gdrive download 20261029100147-db.tar --to /content/out
```

## 配置

配置在项目里：`config/config.toml`。已经带好一份可用的默认值，
换机器一般不用改。

```bash
./start_webSync.sh doctor
```

要改的话直接编辑 `config/config.toml`。想换一份，用
`WEBSYNC_CONFIG=/别的/路径.toml` 或 `-c` 指定。
删掉 `config/config.toml` 后，`init` 会重新写一份模板。

**相对路径一律相对项目根目录**解析，不随调用时的工作目录变化。
所以 `db_dir = "../../server/db/database"` 在哪个目录启动都指向同一处。
这条规则也适用于配置里的显式二进制路径：`kuake_bin`、`goquark_bin`、`sqlite3_bin`、
`rclone_bin` 只要含路径分隔符就按项目根解析成绝对路径；只写裸名仍按探测目录/PATH 查找。

`init` 会把模板写到 `config/config.toml`，已存在时拒绝覆盖：

```bash
./start_webSync.sh init           # 已存在会失败
./start_webSync.sh init --force   # 覆盖
```

`[remote].provider` 默认 `quark`。旧配置没有这个字段也按夸克兼容运行。
写非法值（例如 `provider = "s3"`）会直接配置报错退出码 2，不静默回退。
`--provider quark|gdrive` 是全局选项，临时覆盖配置默认值。

夸克常用配置：

| 键 | 含义 |
|---|---|
| `[remote].provider` | 默认 `quark`；可为 `gdrive` |
| `[remote].dir` | 逻辑远端中转目录，两种 Provider 都用 `/...` 风格 |
| `[providers.quark].archive_dirs` | 夸克目录上传是否默认打包 `.tar`，默认 `false`（逐文件）；可用 `--archive` 临时开启 |
| `[local].db_dir` | 上传目录，只有推库的机器要填 |
| `[local].download_dir` | 下载目录，默认 `~/download` |
| `[tools].kuake_bin` / `goquark_bin` | 留空自动探测；写绝对路径，或含路径分隔符的相对路径（按项目根解析）；裸名按探测目录/PATH |
| `[tools].sqlite3_bin` | sqlite3 路径，默认裸名 `sqlite3`；含路径分隔符的相对路径按项目根解析 |
| `[providers.gdrive].rclone_bin` | 留空自动探测；含 `/` 的相对路径（如 `bin/rclone`）按项目根解析；裸名按探测目录/PATH |
| `[tools].goquark_config` | goquark 登录态，夸克复用同一对 cookie；不入 git |

**上传不用登记文件。** 本地窗口里看到什么就能传什么。
按 `g` 填路径，可以去任何目录。SQLite 库会先做一致快照，其他文件原样上传。

## 目录布局

```text
webSync/
├── config/config.toml    配置，随项目复制
├── config/goquark.json   夸克登录态，随项目复制，不入 git
├── config/rclone.conf    rclone 与 OAuth token，权限 600，不入 git
├── bin/                  kuake / goquark，或 rclone
└── .venv/                uv 建的解释器环境
```

`bin/`、`config/goquark.json`、`config/*.conf`、`config/*token*` 在 gitignore 里。
含密码或 token 的文件都不进仓库。

缓存与暂存在项目之外：

```text
~/.cache/websync/
├── staging/   导出快照与归档打包的临时落地处，上传完就删
├── logs/      命令日志（只记 argv、cwd、退出码、耗时）
└── goquark/   goquark 的可写配置副本
```

这些都是可丢弃的中间产物。删掉没有副作用，下次运行自动重建。

### 夸克凭证

凭证不写进配置。`kuake` 需要 `__pus` 与 `__puus` 两个 cookie，
WebSync 优先读环境变量 `KUAKE_COOKIE` 或 `KUAKE_PUS`/`KUAKE_PUUS`；
两者都没有时，复用 goquark 登录态里同一对 cookie。

**登录态在项目里：`config/goquark.json`。** 整包复制到别的机器就能用，
不用再登录一次。`install.sh` 发现它不存在时，会从
`~/.config/goquark/config.json` 复制一份进来。

这个文件含会话 cookie，等同密码，已列入 `.gitignore`。缺了它 WebSync 直接报
`kuake 没有凭证` 并列出该路径，不会静默失败。两条路：

1. 在那台机器上跑一次 `goquark login`，再跑 `./install.sh` 收进项目，或
2. 直接把本机的 `config/goquark.json` 拷到目标项目的同一位置，权限 600。

### gdrive 凭证

只放在 `[providers.gdrive].rclone_config` 指向的文件里。
不写进 `config.toml`，不进日志，不进错误信息，不入 git。
`doctor` 检查文件存在、可读与权限；权限过宽会提示 `chmod 600 <路径>`。

## 交互界面

```bash
uv run websync                         # 默认 provider
./start_webSync.sh --provider gdrive   # 临时用 gdrive
```

最上方是本机各磁盘的剩余空间，5 秒刷新一次。同一块盘挂载多处的只显示最短的挂载点，
伪文件系统不显示。剩余低于 30% 变黄，低于 10% 变红。

左边是远端，右边是本地，两边结构一样：名称、时间、大小。
远端标题与底栏会显示当前 Provider 名称。本地窗口一打开落在下载目录。
要传库就走进上传目录：`g` 填路径，或用 `..` 逐级往上走。
目录排在前面，文件按修改时间倒序，最新的在最上面。
当前操作的窗口边框高亮，标题里写着这个窗口的路径。

底部两行：上行写当前选中项按键后会发生什么，下行写 Provider、上传目录与下载目录。
选中 SQLite 文件时，上行会写明要导出快照；选中目录时会按当前 Provider 与归档开关写明归档或逐文件模式。

| 按键 | 动作 |
|---|---|
| `1` | 切到远端窗口 |
| `2` | 切到本地窗口（下载目录） |
| `Enter` | 进入光标下的目录（或 `..` 回上级） |
| `Backspace` | 回上级目录 |
| `g` | 跳到指定路径，两边都能用 |
| `h` | 历史：最近走过的目录与最近传过的东西 |
| `u` | 把本地选中的文件或文件夹传到远端当前目录 |
| `d` | 把远端选中的文件或文件夹下载到本地当前目录 |
| `r` | 重读当前窗口 |
| `?` | 说明：按当前 Provider 动态生成的操作步骤与导出解释 |
| `Esc` | 中断正在跑的传输 |
| `q` | 退出 |

上传永远取本地窗口的选中项，下载永远取远端窗口的选中项。
选中目录就整个传，目录结构照搬；gdrive 默认打包成 `.tar`，quark 默认逐文件上传（可在配置或命令行开启归档）。

### 导出 db 没有单独命令

没有 `export` 子命令，界面上也没有「导出」选项。
导出是上传的一步：选中库文件按 `u`，WebSync 自己跑 `sqlite3 .backup`。

判定看文件头前 16 字节是不是 `SQLite format 3\0`，不看扩展名。
所以 `novel.db` 与 `novel.db.bak-*` 都走快照；`.txt` 这类文件原样上传。

选中 SQLite 文件时，界面做三件事：

1. 底部提示写「按 u 导出快照再上传，trans-app 不用停」。
2. 按 `u` 先弹确认框，列出快照步骤、远端文件名、当前 Provider 通道与暂存余量。
3. 确认后导出、校验、上传，每一步写进传输日志。

按 `?` 可随时打开同一份说明。确认框里按 `y` 继续，按 `n` 或 `Esc` 取消。

`.db-wal` 与 `.db-shm` 不列在界面上，不用传，也不要手工传。

## 历史

按 `h` 打开。两段合成一张表，回车执行：

- **目录**：走过的远端与本地目录，按使用次数排序，回车跳过去。
- **传输**：最近成功传过的东西，回车用同样的源和目的地再做一遍。

记录写在 `~/.cache/websync/history.json`，不属于项目，删掉没有副作用。
文件坏了就当空的，并在传输日志里留一行原因。

## 非交互 CLI

全局选项：

```text
-c / --config PATH       配置文件路径
--provider quark|gdrive  临时覆盖配置里的 Provider
--version                打印版本
```

子命令：

```bash
uv run websync init [--force]              # 写出配置模板
uv run websync steps                       # 当前 Provider 的操作步骤
uv run websync doctor [--for all|push|pull] [--json]
uv run websync ls [--json] [--keep N]
uv run websync upload <local> [<local> ...] [--to /远端目录] [--prefix 14位] [--archive/--no-archive] [--merge] [--json]
uv run websync download <remote-name> [--to 本地目录] [--json]
uv run websync stat <remote-name> [--json]
uv run websync rm <remote-name> [--recursive] [--keep-sidecar] [--json]
```

示例：

```bash
uv run websync --provider gdrive ls --json --keep 5
uv run websync --provider gdrive upload ./novel.db --to /我的项目/db --prefix 20261029100147 --json
uv run websync --provider quark upload ./novel.db ./system.db --to /我的项目/db --json
uv run websync --provider gdrive upload ./备份目录 --no-archive
uv run websync --provider quark upload ./run --to /项目/book/zh-Hans/tts-single/prod_run1 --no-archive --merge --json
uv run websync --provider gdrive stat 20261029100147-novel.db --json
uv run websync --provider gdrive download 20261029100147-novel.db --to ~/download --json
uv run websync --provider gdrive rm 20261029100147-novel.db --json
uv run websync --provider gdrive rm 20261029100147-novel.db --keep-sidecar --json
uv run websync --provider gdrive rm 20261029100147-备份 --recursive --json
```

`rm` 的安全规则：

1. 只接受当前 `[remote].dir` 下的单个条目名。
2. 拒绝空名、`.`、`..`、路径分隔符与控制字符，并额外拒绝通配符 `* ? [ ]`
   （通配符只限制删除类输入；普通列表/上传/下载/`stat` 允许这些文件名字符）。
3. 目标是目录时必须显式加 `--recursive`；缺少时按参数校验错误退出码 2。
4. 只删除目标本身，不跟随路径逃逸。
5. gdrive 目录递归删除使用 `rclone purge`、文件使用 `rclone deletefile`；
   夸克目录递归删除直接执行 `kuake delete <远端路径>`（依赖 `kuake delete`
   的目录语义）。离线测试只用 fake kuake 验证了参数与信封判定，**未在真实夸克
   客户端上实测目录递归删除**；首次使用前先在可丢弃测试目录确认，或保守地逐文件删除。
6. 删除非 `.sha256` 普通文件成功后，若远端存在精确同名的 `<name>.sha256` 旁文件，
   默认一并删除并在 JSON 返回 `sidecar_deleted: bool`；加 `--keep-sidecar` 可保留。
   目录、`.sha256` 自身与其他旧备份不会被自动清理。

`upload` 接受 1 个或多个本地路径。单路径的用法、JSON 结构与退出码与原先完全一致；
多路径未显式传 `--prefix` 时，整批共享同一个 14 位北京时间前缀逐个快照上传，
每个成功项仍按原有字段按行输出 JSON。某一项失败时继续处理其余路径，stderr 报告
失败路径并汇总已成功项，最终返回非零退出码（取首个失败的退出码）。
`--prefix` 必须是 14 位数字且非空：`--prefix ""` 属于参数校验错误，
退出码 2，不会悄悄回退成当前时间。`--to` 规则同 `[remote].dir`：非空、以 `/` 开头，
不含 `..` 段、反斜杠或控制字符。目录归档与否由 `PushOutcome.archived` 标明，
上传 JSON 也包含该字段，界面据此打印「已归档」而不是按文件名后缀猜测。

目录上传加 `--merge` 时，把目录内容直接合并进 `--to` 指定目录：不套时间戳前缀，也不额外
加源目录名一层；缺失的目标目录与子目录逐段创建。同名主文件与 `.sha256` 旁文件先删后传，
目录内其他已有文件保留，因此可重复执行同一批上传而不产生重复条目。`--merge` 只接受目录，
不能与 `--archive` 或 `--prefix` 同用；JSON 输出的 `name` 是相对源目录的路径（如
`01_audio/a.opus`）。

JSON 输出为行 JSON（每行一个对象）：

```json
{"name": "20261029100147-novel.db", "size": 1713913856, "sha256": "...", "archived": false}
{"name": "20261029100147-novel.db", "path": "/home/user/download/20261029100147-novel.db", "size": 1713913856, "sha256_verified": true, "extracted": false}
{"name": "20261029100147-novel.db", "size": 1713913856, "dir": false, "mtime": 1761700000.0}
{"name": "20261029100147-novel.db", "deleted": true, "recursive": false, "sidecar_deleted": true}
```

`doctor --json` 每行输出：

```json
{"name": "rclone", "ok": true, "detail": "/usr/bin/rclone", "scope": "all", "hint": ""}
```

退出码：`0` 成功，`1` 运行失败，`2` 配置、参数或名称校验错误，`130` SIGINT 中断（`128+2`），`143` SIGTERM 终止（`128+15`）。

## 远端文件命名

```text
20261029100147-novel.db
20261029100147-novel.db.sha256
20261029100147-备份.tar
20261029100147-备份.tar.sha256
```

前缀是北京时间，精确到秒。单文件上传时前缀加在原文件名前面。
传文件夹时：

- 归档模式（gdrive 默认）：前缀加在目录名上并加 `.tar`。
- 逐文件模式（quark 与 gdrive 关闭归档）：前缀加在目录名上，内部文件保持原名：

```text
20261029100147-备份/
├── 说明.txt
└── 子目录/数据.txt
```

时间戳前缀是必需项，不是风格偏好：`kuake` 遇到同名文件会静默跳过，
连大小都不比对，还返回成功。唯一的办法是让文件名永不重复。

`.sha256` 是拉库时的内容凭证。没有它就只核对字节数。

显式 `websync rm <name>` 删除普通文件成功后会联动删除精确同名的 `<name>.sha256`
旁文件（`--keep-sidecar` 可保留），避免残留旁文件导致同前缀重传撞 `SKIPPED`；
其他旧备份不会被自动清理。

注意：这个摘要是**快照文件**的，不是源库的。`.backup` 复制的是页，不是字节，
所以快照的 sha256 与 `apps/server/db/database/novel.db` 的 sha256 必然不同。
两者不能互相比对，只能各自比自己的那一份。

## 一次完整流程

先看本机的具体步骤，路径会按配置与 Provider 替换：

```bash
./start_webSync.sh steps
./start_webSync.sh --provider gdrive steps
```

本地机器：

```bash
uv run websync          # 按 2 选本地文件，按 u 导出并上传
```

云端机器：

```bash
uv run websync          # 按 1 选远端文件，按 d 下载
```

落地的是 `20261029100147-novel.db`，不是 `novel.db`：

1. 停掉 trans-app。
2. 把落地文件改名成 `novel.db`，替换 `apps/server/db/database/` 下的同名文件。
3. 启动 trans-app。

WebSync 不会替你改名，也不会去替换运行中的库文件。
运行中的 better-sqlite3 持有文件句柄，就地覆盖会写坏库。
归档下载得到的是目录 `<14位>-<目录名>/`。

## 错误分类与排障

### rclone 错误码

rclone 失败映射为稳定 `code` 字段，可与 `kind` 一起判断：

| `code` | 含义 | 典型指引 |
|---|---|---|
| `rclone_not_installed` | 找不到 rclone 可执行文件 | 官方脚本、apt、或放项目 `bin/rclone` |
| `rclone_remote_missing` | remote 未配置、配置缺失或远端路径不存在 | `rclone config --config <conf>`、`rclone listremotes`、`rclone mkdir` |
| `rclone_auth` | OAuth 失败、token 过期或鉴权失败 | `rclone config reconnect <remote>:`；无浏览器用 `rclone authorize "drive"`；`chmod 600` |
| `rclone_rate_limit` | 429 / 403 rateLimit | 降低 `transfers` 与 `multi_thread_streams`，稍后重试 |
| `rclone_network` | 超时、连接拒绝、DNS、TLS、代理失败 | 检查 `http_proxy`/`https_proxy`/`no_proxy`；Colab 直连清代理；`rclone lsd` |
| `rclone_quota` | 空间不足或配额已满 | `rclone about` 检查空间，清理或换账号 |
| `rclone_integrity` | 校验失败、传输损坏、大小不符 | 删 `.part` 重试，核对远端 `.sha256` |
| `rclone_transfer` | 其他传输失败 | 看 rclone 原始输出与命令日志 |

所有 rclone 报错在写入异常、TUI、日志前会脱敏配置值、Bearer token、`access_token`、cookie 等。

### 排障表

| 现象 | 原因与处理 |
|---|---|
| `找不到 rclone` | rclone 不在 `bin/`、PATH、`~/.local/bin`；安装或配置 `rclone_bin` |
| `rclone 配置不存在` / 权限过宽 | 生成 `config/rclone.conf` 并 `chmod 600` |
| `remote ... 不在 ... 中` | remote 名与 `[providers.gdrive].remote` 不一致；`rclone config --config <conf>` |
| OAuth `invalid_grant` / token expired | `rclone config reconnect gdrive:`；无浏览器用 `rclone authorize "drive"` 粘 token |
| 429 / 403 rateLimit | 降低并发参数，等几分钟再试 |
| `network is unreachable` / timeout | 本机检查代理变量；Colab 清代理；验证 `rclone lsd` |
| `storageQuotaExceeded` | Google Drive 空间不足，清理或换账号 |
| 归档解包被拒绝 | 归档含绝对路径、`..` 或符号链接；或本地已有同名目录 |
| `sha256 不匹配` | 远端文件损坏或旁文件过期；重新上传并核对 |
| `找不到 kuake` | 二进制不在 PATH，也不在 `~/.local/bin`；在 `[tools]` 写绝对路径，或用 `--provider gdrive` |
| `远端目录` 检查失败（夸克） | 凭证过期。`goquark login` 后再跑 `./install.sh`，把新登录态收进 `config/goquark.json` |
| `下载失败` 但没报错（夸克） | 看日志里的原始输出，通常是配额或文件已被删 |
| `install.sh` 卡在 `== kuake` | GitHub 不通。把别处可用的 `bin/` 拷过来，或手工下载 |
| 上传后远端没有 | 极少见；WebSync 会重试多次，仍失败就报出来，不静默放过 |

## 设计约束

调研结论落到了具体代码，改动时不要绕开：

| 约束 | 落点 |
|---|---|
| `kuake` 同名静默跳过 | 上传前先查远端同名，存在即拒绝，gdrive 同样拒绝 |
| 上传成功但立刻 list 看不到 | 核对字节数前退避重试 |
| 进度只在 stderr | 按 `\r` 与 `\n` 双分隔解析；新增 rclone `Transferred:` 行解析 |
| `goquark` 失败仍退出 0 | 判定只认输出里的 `OK path=` |
| `goquark` 配置目录只读就报错 | 复制配置到缓存目录再跑 |
| `goquark ls` 只回 100 条且不报截断 | 列表一律用 `kuake list --stream` |
| `kuake` 不能下大文件 | 拉库固定走 `goquark` |
| 各机时区不一致 | 文件名与展示一律用固定 `+08:00` |
| CJK 表头占两格，按字数对齐会歪 | 磁盘条按显示宽度补齐（`disks._pad`），不按 `len` |
| 复制库文件会拿到撕裂副本 | 用 `sqlite3 .backup` 导出 |
| `kuake` 自动读当前目录的 `.env` | 显式设 `KUAKE_LOAD_DOTENV=0` |
| 上传成功但返回 `SKIPPED` | 解析 stdout 信封，要求 `code == "OK"` 且 `size` 相符 |
| 凭证副本落盘为 0644 | 复制到 0700 目录、文件 0600 |
| 命令无法回溯 | 所有外部命令在 `~/.cache/websync/logs/websync.log` 记一条 argv |
| rclone 子进程代理被清掉 | 运行时原样继承环境变量，大小写代理全透传 |
| 归档解包被路径穿越 | 构建与解包统一拒绝控制字符；逐成员校验相对路径，拒绝绝对路径/`..`/符号链接，临时目录原子改名；异常统一清理 |
| 远端列表带越界名称 | `parse_listing`/`parse_lsjson` 逐条跳过非法名并保留合法条目；`pull`/`pull_tree` 对直接传入条目仍拒绝，非法名归 `KIND_VERIFY` |
| 子进程超时被管道读卡住 | 独立进程组 + stdout/stderr 双线程并发读，超时/取消杀整个进程组并限时收敛 reader，超时带 `transfer_timeout` code |
| rclone 报错泄漏 token | 配置值、Bearer token、cookie 统一脱敏后再进异常与日志 |

## 测试

```bash
uv run pytest
# 或
.venv/bin/pytest -q
```

测试全程离线：

- `kuake`、`goquark`、`rclone` 用 `test/fakes/` 下的替身，只读写临时目录。
- 不依赖真实 rclone 二进制、真实 OAuth、真实网络或真实凭证。
- `sqlite3` 用真实的，但只碰临时文件。
- 覆盖 config 校验、rclone 纯函数（argv/进度/错误分类/脱敏）、上传下载与归档安全、doctor 指引、CLI 退出码与 JSON 形状、TUI 接线。

测试标记（`pyproject.toml` 注册）：

- `fast`：非 UI 快速测试，单条目标上限 3s；所有非 UI 测试模块统一标记。
- `slow`：慢测试；当前只与 `ui` 同时标记 Textual UI 测试（`test_app.py`、`test_gdrive_app.py` 与 `test_tui_signals.py`，共 31 个）。其它 fake 子进程、真实 `sqlite3` 与纯逻辑测试均为 `fast`，可用 `pytest -q -m fast` / `-m slow` 查看。
- `ui`：启动 Textual 界面的 UI 测试（与 `slow` 互不替代，同时标 `ui` + `slow`）。

快速筛选命令：

```bash
.venv/bin/pytest -q -m fast                    # 只跑非 UI 快速测试
.venv/bin/pytest -q -m slow                    # 只跑慢测试（当前为 Textual UI）
.venv/bin/pytest -q -m "not slow"              # 跳过慢测试
.venv/bin/pytest -q -m "not slow and not ui"   # 再跳过所有界面测试
.venv/bin/pytest -q -m ui                      # 只跑界面测试
```

补充检查：

```bash
.venv/bin/python -m compileall -q src test
bash -n install.sh start_webSync.sh
```

### 待补真实云端手测项

本轮自动化测试全程离线（`kuake` / `goquark` / `rclone` 都用替身，只读写临时目录），
不触碰远端线上文件，也不执行 Google Drive OAuth 交互。以下两项必须用真实云端凭据
各补一次手测后再放行生产：

1. **Google Drive 首次真实 OAuth 收发**：用真实 `config/rclone.conf` 完成一次
   `rclone config` / 授权、`doctor`、上传（含目录归档）与下载解包，确认 token、
   权限 600 与真实远端行为符合预期。
2. **夸克真实 `rm --recursive`**：在可丢弃的真实夸克测试目录上执行
   `websync --provider quark rm <目录> --recursive`，确认真实 `kuake delete`
   的目录递归语义与 JSON 信封判定（离线测试仅用 fake kuake 覆盖）。

未完成上述手测前，不要用 WebSync 对真实夸克目录执行递归删除。
