"""命令行入口。

不带子命令时进入交互界面；带子命令时只做非交互动作，便于远程排障与脚本调用。
"""

from __future__ import annotations

import json
import signal
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from . import config as config_module
from . import ops, remote
from .errors import EXIT_OK, KIND_CONFIG, KIND_TRANSFER, WebSyncError
from .guide import build_help_text
from .naming import BEIJING, human_size, make_prefix, snapshot_name
from .safety import validate_logical_dir
from .transfer import terminate_active_commands

console = Console()
err_console = Console(stderr=True)

app = typer.Typer(
    add_completion=False,
    invoke_without_command=True,
    no_args_is_help=False,
    help="云端中转：在多台机器之间传文件，SQLite 库会先做一致快照。界面里按 ? 看说明。",
)


def _print_error(exc: WebSyncError) -> None:
    err_console.print(f"[red]{exc.message}", soft_wrap=True)
    for problem in exc.problems:
        err_console.print(f"  - {problem}", soft_wrap=True)


def _fail(exc: WebSyncError) -> None:
    _print_error(exc)
    raise typer.Exit(exc.exit_code) from exc


def _load_or_die(path: Optional[Path], provider: Optional[str] = None) -> config_module.Config:
    try:
        return config_module.load(path, provider=provider)
    except WebSyncError as exc:
        _fail(exc)


def _load_ctx(ctx: typer.Context) -> config_module.Config:
    payload = ctx.obj or {}
    return _load_or_die(payload.get("config"), payload.get("provider"))


def _print_json(payload: dict) -> None:
    console.print(
        json.dumps(payload, ensure_ascii=False),
        soft_wrap=True,
        markup=False,
        highlight=False,
    )


@app.callback()
def root(
    ctx: typer.Context,
    config: Optional[Path] = typer.Option(
        None, "--config", "-c", help="配置文件路径，默认 <项目>/config/config.toml"
    ),
    provider: Optional[str] = typer.Option(
        None, "--provider", help="临时覆盖配置里的 Provider：quark 或 gdrive"
    ),
    version: bool = typer.Option(False, "--version", help="打印版本后退出"),
) -> None:
    if version:
        from . import __version__

        console.print(f"websync {__version__}")
        raise typer.Exit(EXIT_OK)
    ctx.obj = {"config": config, "provider": provider}
    if ctx.invoked_subcommand is not None:
        return
    loaded = _load_or_die(config, provider)
    from .app import run

    run(loaded)
    raise typer.Exit(EXIT_OK)


@app.command()
def init(
    ctx: typer.Context,
    force: bool = typer.Option(False, "--force", help="覆盖已存在的配置"),
) -> None:
    """写出配置模板。"""
    target = ctx.obj["config"] if ctx.obj else None
    try:
        written = config_module.write_template(target, force=force)
    except WebSyncError as exc:
        _fail(exc)
    console.print(f"已写入 {written}")
    console.print(escape("改好 [remote] 与 [local] 两段后再跑 websync doctor。"))


@app.command()
def doctor(
    ctx: typer.Context,
    as_json: bool = typer.Option(False, "--json", help="按行输出 JSON"),
    for_scope: str = typer.Option(
        "all", "--for", help="按用途判定成败：all 全部 / push 只推库 / pull 只拉库"
    ),
) -> None:
    """检查本机环境。一次报完所有问题。"""
    if for_scope not in ("all", "push", "pull"):
        err_console.print(f"[red]--for 只接受 all / push / pull，收到 {for_scope}")
        raise typer.Exit(2)
    loaded = _load_ctx(ctx)
    checks = ops.doctor(loaded)
    if as_json:
        for check in checks:
            _print_json(
                {
                    "name": check.name,
                    "ok": check.ok,
                    "detail": check.detail,
                    "scope": check.scope,
                    "hint": check.hint,
                }
            )
    else:
        table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
        table.add_column("", width=4)
        table.add_column("检查项", width=14)
        # 路径很长，必须折行而不是省略号，否则诊断信息读不全
        table.add_column("详情", overflow="fold")
        for check in checks:
            mark = "[green]OK[/]" if check.ok else "[red]FAIL[/]"
            detail = check.detail
            if not check.ok and check.hint:
                detail = f"{detail}\n可执行指引：\n{check.hint}"
            table.add_row(mark, escape(check.name), escape(detail))
        console.print(table)

    def relevant(check: ops.Check) -> bool:
        return for_scope == "all" or check.scope in ("all", for_scope)

    failed = [check for check in checks if not check.ok and relevant(check)]
    if failed:
        err_console.print(f"\n[red]{len(failed)} 项不通过（判定范围 {for_scope}）")
        raise typer.Exit(1)
    if not as_json:
        console.print(f"\n[green]全部通过（判定范围 {for_scope}）")


@app.command()
def steps(ctx: typer.Context) -> None:
    """打印推库与拉库的操作步骤。路径取当前配置。"""
    loaded = _load_ctx(ctx)
    console.print(
        build_help_text(loaded),
        markup=False,
        highlight=False,
        soft_wrap=True,
    )


@app.command()
def ls(
    ctx: typer.Context,
    as_json: bool = typer.Option(False, "--json", help="按行输出 JSON"),
    keep: int = typer.Option(0, "--keep", help="只显示最近 N 条，0 表示全部"),
) -> None:
    """列出远端目录。目录在前，文件按时间倒序。"""
    loaded = _load_ctx(ctx)
    toolset = ops.resolve_tools(loaded)
    try:
        found = ops.list_remote(loaded, toolset)
    except WebSyncError as exc:
        _fail(exc)

    shown = found[:keep] if keep > 0 else found
    if as_json:
        for item in shown:
            _print_json(
                {
                    "name": item.name,
                    "size": item.size,
                    "dir": item.is_dir,
                    "mtime": item.mtime,
                }
            )
        return
    if not shown:
        console.print("远端目录是空的")
        return
    for item in shown:
        size = "-" if item.is_dir else human_size(item.size)
        console.print(f"{item.name}  {size:>10}")


@app.command()
def upload(
    ctx: typer.Context,
    local: list[Path] = typer.Argument(..., help="本地文件或目录，可传多个共享同一批次前缀"),
    to: Optional[str] = typer.Option(None, "--to", help="远端目标目录，默认配置的 remote.dir"),
    prefix: Optional[str] = typer.Option(None, "--prefix", help="14 位北京时间戳前缀"),
    archive: Optional[bool] = typer.Option(
        None, "--archive/--no-archive", help="目录是否打包成 .tar；默认取配置"
    ),
    merge: bool = typer.Option(
        False,
        "--merge",
        help="目录内容直接合并到 --to 指定目录（不加时间戳前缀与源目录层；同名文件替换）",
    ),
    as_json: bool = typer.Option(False, "--json", help="按行输出 JSON"),
) -> None:
    """上传本地文件或目录。SQLite 库自动导出快照；多路径共享同一批次前缀。"""
    loaded = _load_ctx(ctx)
    toolset = ops.resolve_tools(loaded)
    sources = [item.expanduser() for item in local]
    batch = len(sources) > 1
    try:
        target_dir = validate_logical_dir(loaded.remote_dir if to is None else to)
        if batch and prefix is not None:
            try:
                snapshot_name(prefix, "probe")
            except ValueError as exc:
                raise WebSyncError(KIND_CONFIG, str(exc)) from exc
    except WebSyncError as exc:
        _fail(exc)
    batch_prefix = prefix
    if batch and batch_prefix is None:
        batch_prefix = make_prefix()

    failures: list[tuple[Path, WebSyncError]] = []
    succeeded: list[str] = []
    for source in sources:
        try:
            if not source.exists():
                raise WebSyncError(KIND_TRANSFER, f"本地路径不存在：{source}")
            if source.is_dir():
                outcomes = ops.push_tree(
                    loaded,
                    toolset,
                    source,
                    target_dir,
                    prefix=batch_prefix,
                    archive=archive,
                    merge=merge,
                )
            else:
                if merge:
                    raise WebSyncError(KIND_CONFIG, "--merge 只能用于目录上传")
                outcomes = [
                    ops.push(
                        loaded,
                        toolset,
                        source,
                        target_dir,
                        prefix=batch_prefix,
                    )
                ]
        except WebSyncError as exc:
            if not batch:
                _fail(exc)
            _print_error(exc)
            err_console.print(f"[red]失败路径：{source}", soft_wrap=True)
            failures.append((source, exc))
            continue
        for outcome in outcomes:
            succeeded.append(outcome.name)
            if as_json:
                _print_json(
                    {
                        "name": outcome.name,
                        "size": outcome.size,
                        "sha256": outcome.sha256,
                        "archived": outcome.archived,
                    }
                )
            else:
                console.print(
                    f"已上传 {outcome.name}  {human_size(outcome.size)}  "
                    f"sha256 {outcome.sha256[:12]}…"
                )

    if failures:
        names = "、".join(succeeded) if succeeded else "无"
        err_console.print(
            f"[red]{len(failures)} 个路径上传失败；已成功 {len(succeeded)} 项：{names}",
            soft_wrap=True,
        )
        raise typer.Exit(failures[0][1].exit_code)


@app.command()
def download(
    ctx: typer.Context,
    remote_name: str = typer.Argument(..., help="远端条目名（当前远端目录下的文件或目录）"),
    to: Optional[Path] = typer.Option(None, "--to", help="本地目标目录，默认下载目录"),
    as_json: bool = typer.Option(False, "--json", help="按行输出 JSON"),
) -> None:
    """下载远端文件或目录。归档约定的 .tar 自动校验并安全解包。"""
    loaded = _load_ctx(ctx)
    toolset = ops.resolve_tools(loaded)
    local_dir = (to or loaded.start_dir()).expanduser()
    try:
        outcomes = ops.pull_named(loaded, toolset, remote_name, local_dir)
    except WebSyncError as exc:
        _fail(exc)
    for outcome in outcomes:
        if as_json:
            _print_json(
                {
                    "name": outcome.name,
                    "path": str(outcome.path),
                    "size": outcome.size,
                    "sha256_verified": outcome.sha256_verified,
                    "extracted": outcome.extracted,
                }
            )
        else:
            check = "sha256 已校验" if outcome.sha256_verified else "只核对了字节数"
            if outcome.extracted:
                console.print(
                    f"已解包 {outcome.name} → {outcome.path}  "
                    f"{human_size(outcome.size)}  {check}"
                )
            else:
                console.print(
                    f"已下载 {outcome.path}  {human_size(outcome.size)}  {check}"
                )


@app.command()
def stat(
    ctx: typer.Context,
    remote_name: str = typer.Argument(..., help="远端条目名"),
    as_json: bool = typer.Option(False, "--json", help="输出 JSON 对象"),
) -> None:
    """查看远端单个条目。"""
    loaded = _load_ctx(ctx)
    toolset = ops.resolve_tools(loaded)
    try:
        entry = ops.stat_remote(loaded, toolset, remote_name)
    except WebSyncError as exc:
        _fail(exc)
    if entry is None:
        _fail(WebSyncError(KIND_TRANSFER, f"远端不存在：{remote_name}"))
    if as_json:
        _print_json(
            {
                "name": entry.name,
                "size": entry.size,
                "dir": entry.is_dir,
                "mtime": entry.mtime,
            }
        )
        return
    kind = "目录" if entry.is_dir else "文件"
    size = "-" if entry.is_dir else human_size(entry.size)
    when = (
        datetime.fromtimestamp(entry.mtime, tz=BEIJING).strftime("%Y-%m-%d %H:%M:%S")
        if entry.mtime
        else "-"
    )
    console.print(f"{entry.name}  {kind}  {size}  {when}")


@app.command()
def rm(
    ctx: typer.Context,
    remote_name: str = typer.Argument(..., help="远端条目名"),
    recursive: bool = typer.Option(False, "--recursive", help="删除目录时必须显式指定"),
    keep_sidecar: bool = typer.Option(
        False, "--keep-sidecar", help="只删主文件，保留同名 .sha256 校验旁文件"
    ),
    as_json: bool = typer.Option(False, "--json", help="输出 JSON 对象"),
) -> None:
    """删除当前远端目录下的单个目标，拒绝路径逃逸与通配符。"""
    loaded = _load_ctx(ctx)
    toolset = ops.resolve_tools(loaded)
    try:
        remote.validate_delete_name(remote_name)
        sidecar_deleted = ops.delete_remote(
            loaded,
            toolset,
            remote_name,
            recursive=recursive,
            keep_sidecar=keep_sidecar,
        )
    except ValueError as exc:
        _fail(WebSyncError(KIND_CONFIG, str(exc)))
    except WebSyncError as exc:
        _fail(exc)
    if as_json:
        _print_json(
            {
                "name": remote_name,
                "deleted": True,
                "recursive": recursive,
                "sidecar_deleted": sidecar_deleted,
            }
        )
    else:
        suffix = f"（连同校验旁文件 {remote_name}.sha256）" if sidecar_deleted else ""
        console.print(f"已删除 {remote_name}{suffix}")


class _CliSignal(BaseException):
    """CLI 收到终止信号时使用的内部异常，清理后由 main 统一退出。"""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


_pending_signal: int | None = None


def _signal_label(signum: int) -> str:
    return "已中断" if signum == signal.SIGINT else "已终止"


def _on_cli_signal(signum: int, _frame: Any) -> None:
    global _pending_signal
    _pending_signal = signum
    if terminate_active_commands():
        # TUI 已接管：监听器会置关闭标记并调用 app.exit()。
        # 不往 asyncio 任务里抛异常，避免被 Task/Handle 吞掉或打印 traceback。
        return
    raise _CliSignal(signum)


def _install_signal_handlers() -> list[tuple[int, Any]]:
    if threading.current_thread() is not threading.main_thread():
        return []
    previous: list[tuple[int, Any]] = []
    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            old = signal.getsignal(signum)
            signal.signal(signum, _on_cli_signal)
        except (OSError, ValueError):
            continue
        previous.append((signum, old))
    return previous


def _restore_signal_handlers(previous: list[tuple[int, Any]]) -> None:
    for signum, old in previous:
        try:
            signal.signal(signum, old)
        except (OSError, ValueError):
            pass


def main() -> None:
    global _pending_signal
    _pending_signal = None
    previous = _install_signal_handlers()
    try:
        app()
    except _CliSignal as exc:
        err_console.print(f"[yellow]{_signal_label(exc.signum)}[/]")
        raise SystemExit(128 + exc.signum) from None
    except KeyboardInterrupt:
        err_console.print("[yellow]已中断[/]")
        raise SystemExit(130) from None
    except WebSyncError as exc:
        _fail(exc)
    except SystemExit as exc:
        if _pending_signal is not None:
            signum = _pending_signal
            err_console.print(f"[yellow]{_signal_label(signum)}[/]")
            raise SystemExit(128 + signum) from None
        # Typer 会把命令里的 KeyboardInterrupt 转成 130 退出码，这里补一条明确提示。
        if exc.code == 130:
            err_console.print("[yellow]已中断[/]")
        raise
    finally:
        _restore_signal_handlers(previous)
        _pending_signal = None


if __name__ == "__main__":
    main()
