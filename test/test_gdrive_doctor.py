"""Google Drive Provider 的 doctor 自检与可执行指引。"""

from __future__ import annotations

import time

import pytest

from websync import ops
from websync.tools import Toolset
from websync.errors import KIND_TRANSFER, WebSyncError
from websync.providers import gdrive as gdrive_module
from websync.providers import rclone

from .conftest import Sandbox
from .test_gdrive_ops import write_gdrive_config

pytestmark = [pytest.mark.fast]


def _by_name(checks, name: str):
    return next(check for check in checks if check.name == name)


def test_gdrive_doctor_passes_in_sandbox(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)

    checks = ops.doctor(gconfig, ops.resolve_tools(gconfig))

    failed = [check for check in checks if not check.ok]
    assert failed == []
    assert _by_name(checks, "rclone").ok is True
    assert _by_name(checks, "rclone 版本").ok is True
    assert _by_name(checks, "rclone 配置").ok is True
    assert _by_name(checks, "rclone remote").ok is True
    assert _by_name(checks, "远端目录").ok is True


def test_gdrive_doctor_flags_missing_rclone_with_install_steps(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    gconfig = write_gdrive_config(sandbox)
    empty = sandbox.root / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.setenv("HOME", str(sandbox.home))

    checks = ops.doctor(gconfig)
    rclone_check = _by_name(checks, "rclone")

    assert rclone_check.ok is False
    guidance = rclone_check.detail + "\n" + rclone_check.hint
    assert "rclone.org/install.sh" in guidance
    assert "apt" in guidance
    assert "bin/rclone" in guidance
    assert _by_name(checks, "rclone 版本").ok is False
    assert _by_name(checks, "远端目录").ok is False


def test_gdrive_doctor_flags_missing_remote(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    gconfig = write_gdrive_config(sandbox)
    monkeypatch.setenv("FAKE_RCLONE_REMOTES", "other:")

    checks = ops.doctor(gconfig)
    remote_check = _by_name(checks, "rclone remote")

    assert remote_check.ok is False
    guidance = remote_check.detail + "\n" + remote_check.hint
    assert "gdrive" in guidance
    assert "rclone config --config" in guidance
    assert _by_name(checks, "远端目录").ok is False


def test_gdrive_doctor_reports_oauth_failure_with_headless_steps(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    gconfig = write_gdrive_config(sandbox)
    monkeypatch.setenv("FAKE_RCLONE_FAIL_LSJSON", "1")
    monkeypatch.setenv(
        "FAKE_RCLONE_ERROR", 'oauth2: "invalid_grant" Token has been expired or revoked'
    )

    checks = ops.doctor(gconfig)
    remote_check = _by_name(checks, "远端目录")

    assert remote_check.ok is False
    guidance = remote_check.detail + "\n" + remote_check.hint
    assert "鉴权" in remote_check.detail or "OAuth" in remote_check.detail
    assert 'rclone authorize "drive"' in guidance
    assert "rclone config reconnect" in guidance
    assert "chmod 600" in guidance


def test_gdrive_doctor_flags_missing_config_with_setup_steps(
    config, sandbox: Sandbox
) -> None:
    gconfig = write_gdrive_config(sandbox, create_conf=False)

    checks = ops.doctor(gconfig)
    config_check = _by_name(checks, "rclone 配置")

    assert config_check.ok is False
    guidance = config_check.detail + "\n" + config_check.hint
    assert str(gconfig.gdrive.rclone_config) in guidance
    assert "rclone config --config" in guidance
    assert 'rclone authorize "drive"' in guidance
    assert "chmod 600" in guidance


def test_gdrive_doctor_flags_loose_config_permissions(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox, conf_mode=0o644)

    checks = ops.doctor(gconfig)
    config_check = _by_name(checks, "rclone 配置")

    assert config_check.ok is False
    assert "chmod 600" in config_check.detail

    gconfig.gdrive.rclone_config.chmod(0o600)
    checks = ops.doctor(gconfig)
    assert _by_name(checks, "rclone 配置").ok is True


def test_gdrive_doctor_flags_missing_remote_directory(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox, remote_dir="/不存在")

    checks = ops.doctor(gconfig)
    remote_check = _by_name(checks, "远端目录")

    assert remote_check.ok is False
    guidance = remote_check.detail + "\n" + remote_check.hint
    assert "rclone mkdir" in guidance
    assert "rclone config --config" in guidance


def test_gdrive_list_hanging_rclone_times_out_as_network(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    gconfig = write_gdrive_config(sandbox)
    monkeypatch.setattr(gdrive_module, "LIST_TIMEOUT", 0.2)
    monkeypatch.setenv("FAKE_RCLONE_HANG", "5")
    monkeypatch.setenv("FAKE_RCLONE_HANG_COMMAND", "lsjson")
    started = time.monotonic()

    with pytest.raises(WebSyncError) as caught:
        ops.list_remote(gconfig, ops.resolve_tools(gconfig))

    assert time.monotonic() - started < 2.0
    assert caught.value.kind == KIND_TRANSFER
    assert caught.value.code == rclone.RCLONE_NETWORK
    assert "超时" in caught.value.message


def test_gdrive_doctor_hanging_listremotes_degrades_to_failed_check(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    gconfig = write_gdrive_config(sandbox)
    monkeypatch.setattr(gdrive_module, "META_TIMEOUT", 0.2)
    monkeypatch.setenv("FAKE_RCLONE_HANG", "5")
    monkeypatch.setenv("FAKE_RCLONE_HANG_COMMAND", "listremotes")
    started = time.monotonic()

    checks = ops.doctor(gconfig)

    assert time.monotonic() - started < 2.0
    remote_check = _by_name(checks, "rclone remote")
    assert remote_check.ok is False
    assert "超时" in remote_check.detail or "rclone_network" in remote_check.detail
    guidance = remote_check.detail + "\n" + remote_check.hint
    assert "http_proxy" in guidance or "代理" in guidance
    assert _by_name(checks, "远端目录").ok is False


def test_gdrive_run_raw_uses_explicit_timeout_code_not_message_text(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    gconfig = write_gdrive_config(sandbox)
    provider = ops.resolve_provider(gconfig)

    def fake_run_command(*args, **kwargs):
        raise WebSyncError(KIND_TRANSFER, "命令超时：但这是另一个错误", code="custom_failure")

    monkeypatch.setattr(gdrive_module, "run_command", fake_run_command)

    with pytest.raises(WebSyncError) as caught:
        provider.list_entries("/")

    assert caught.value.code == "custom_failure"
    assert caught.value.message == "命令超时：但这是另一个错误"


def test_gdrive_doctor_check_order_and_names_stable(config, sandbox: Sandbox) -> None:
    gconfig = write_gdrive_config(sandbox)

    checks = ops.doctor(gconfig, ops.resolve_tools(gconfig))
    gdrive_checks = [check for check in checks if check.name.startswith("rclone") or check.name == "远端目录"]

    assert [check.name for check in gdrive_checks] == [
        "rclone",
        "rclone 版本",
        "rclone 配置",
        "rclone remote",
        "远端目录",
    ]
    assert all(check.scope == "all" for check in gdrive_checks)
    assert all(check.ok for check in gdrive_checks)


def test_gdrive_provider_uses_only_given_toolset(
    config, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GdriveProvider 只用传入 toolset；未探测到 rclone 时不再自行 detect 回退。"""
    gconfig = write_gdrive_config(sandbox)
    provider = ops.resolve_provider(gconfig, Toolset(kuake=None, goquark=None, sqlite3=None, rclone=None))

    def forbidden_detect(*_args, **_kwargs):
        raise AssertionError("Provider 不应自行探测工具")

    monkeypatch.setattr("websync.tools.detect", forbidden_detect)

    with pytest.raises(WebSyncError) as caught:
        provider.list_entries("/")
    assert caught.value.kind == "tool"

    checks = provider.doctor()
    assert _by_name(checks, "rclone").ok is False


def test_tools_missing_guidance_points_to_repo_install_script() -> None:
    empty = Toolset(kuake=None, goquark=None, sqlite3=None, rclone=None)

    with pytest.raises(WebSyncError) as caught:
        empty.require("kuake")

    assert caught.value.kind == "tool"
    assert caught.value.message == "找不到 kuake"
    assert any("./install.sh" in item for item in caught.value.problems)
    assert not any("docs/research/quark-relay" in item for item in caught.value.problems)
