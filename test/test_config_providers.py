"""Provider 选择与 gdrive 配置校验。"""

from __future__ import annotations

from pathlib import Path

import pytest

from websync import config as config_module
from websync import ops
from websync.errors import KIND_CONFIG, WebSyncError

pytestmark = [pytest.mark.fast]

BASE = """
[remote]
dir = "/中转/db"

[local]
db_dir = ""
download_dir = "/tmp/download"
"""


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def test_provider_defaults_to_quark(tmp_path: Path) -> None:
    loaded = config_module.load(_write(tmp_path / "c.toml", BASE))

    assert loaded.provider == "quark"
    assert loaded.quark.archive_dirs is False
    assert loaded.gdrive.remote == "gdrive:"
    assert loaded.gdrive.transfers == 4
    assert loaded.gdrive.multi_thread_streams == 8
    assert loaded.gdrive.drive_chunk_size == "64M"
    assert loaded.gdrive.fast_list is True
    assert loaded.gdrive.archive_dirs is True


def test_explicit_gdrive_provider_and_fields(tmp_path: Path) -> None:
    text = BASE + """
[remote]
provider = "gdrive"
""" if False else """
[remote]
provider = "gdrive"
dir = "/中转/db"

[local]
db_dir = ""
download_dir = "/tmp/download"

[providers.gdrive]
remote = "gdrive:备份"
root = "/WebSync"
rclone_bin = "/opt/bin/rclone"
rclone_config = "config/rclone.conf"
transfers = 2
multi_thread_streams = 4
drive_chunk_size = "128M"
fast_list = false
retries = 5
low_level_retries = 7
archive_dirs = false
"""
    loaded = config_module.load(_write(tmp_path / "c.toml", text))

    assert loaded.provider == "gdrive"
    assert loaded.gdrive.remote == "gdrive:备份"
    assert loaded.gdrive.remote_name == "gdrive"
    assert loaded.gdrive.root == "/WebSync"
    assert loaded.gdrive.rclone_bin == "/opt/bin/rclone"
    assert loaded.gdrive.rclone_config.is_absolute()
    assert loaded.gdrive.transfers == 2
    assert loaded.gdrive.drive_chunk_size == "128M"
    assert loaded.gdrive.fast_list is False
    assert loaded.gdrive.archive_dirs is False


def test_rclone_config_is_resolved_against_project_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "app"
    home.mkdir()
    monkeypatch.setenv("WEBSYNC_HOME", str(home))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    path = _write(home / "c.toml", BASE + '\n[providers.gdrive]\nrclone_config = "secret/rclone.conf"\n')

    loaded = config_module.load(path)

    assert loaded.gdrive.rclone_config == (home / "secret/rclone.conf").resolve()


def test_invalid_provider_is_config_error(tmp_path: Path) -> None:
    text = BASE.replace('dir = "/中转/db"', 'provider = "s3"\ndir = "/中转/db"')

    with pytest.raises(WebSyncError) as caught:
        config_module.load(_write(tmp_path / "c.toml", text))

    assert caught.value.kind == KIND_CONFIG
    assert any("provider" in problem and "s3" in problem for problem in caught.value.problems)


def test_cli_provider_override_is_validated(tmp_path: Path) -> None:
    path = _write(tmp_path / "c.toml", BASE)

    assert config_module.load(path, provider="gdrive").provider == "gdrive"

    with pytest.raises(WebSyncError) as caught:
        config_module.load(path, provider="nope")

    assert caught.value.kind == KIND_CONFIG
    assert any("--provider" in problem for problem in caught.value.problems)


def test_invalid_gdrive_fields_are_reported_together(tmp_path: Path) -> None:
    text = BASE + """
[providers.gdrive]
remote = "没有冒号"
root = "/a/../b"
rclone_config = ""
transfers = 0
multi_thread_streams = "many"
drive_chunk_size = "abc"
fast_list = "yes"
retries = -1
low_level_retries = "x"
archive_dirs = 1
"""
    with pytest.raises(WebSyncError) as caught:
        config_module.load(_write(tmp_path / "c.toml", text))

    joined = "\n".join(caught.value.problems)
    assert "[providers.gdrive].remote" in joined
    assert "root" in joined
    assert "rclone_config" in joined
    assert "transfers" in joined
    assert "multi_thread_streams" in joined
    assert "drive_chunk_size" in joined
    assert "fast_list" in joined
    assert "retries" in joined
    assert "archive_dirs" in joined


def test_providers_table_must_be_table(tmp_path: Path) -> None:
    path = _write(tmp_path / "c.toml", 'providers = "bad"\n' + BASE)

    with pytest.raises(WebSyncError) as caught:
        config_module.load(path)

    assert any("[providers]" in problem for problem in caught.value.problems)


def test_template_contains_provider_and_gdrive_without_secrets() -> None:
    template = config_module.CONFIG_TEMPLATE

    assert 'provider = "quark"' in template
    assert "[providers.gdrive]" in template
    assert "rclone_config" in template
    assert "[providers.quark]" in template
    assert "archive_dirs = false" in template
    assert "archive_dirs" in template
    assert "access_token" not in template
    assert "refresh_token" not in template
    assert "goquark_config" in template


@pytest.mark.parametrize(
    ("field", "value", "fragment"),
    [
        ("remote", "gdrive:../x", "[providers.gdrive].remote"),
        ("remote", r"gdrive:..\x", "[providers.gdrive].remote"),
        ("root", r"..\x", "[providers.gdrive].root"),
        ("root", "/a/../b", "[providers.gdrive].root"),
        ("root", "/WebSync\\..\\x", "[providers.gdrive].root"),
        ("root", "/WebSync\x01bad", "[providers.gdrive].root"),
        ("remote", "gdrive:sub\x01bad", "[providers.gdrive].remote"),
        ("remote", "gdrive\x01bad:", "[providers.gdrive].remote"),
    ],
)
def test_invalid_gdrive_path_fragments_are_config_errors(
    tmp_path: Path, field: str, value: str, fragment: str
) -> None:
    escaped = value.replace("\\", "\\\\").replace("\x01", "\\u0001")
    text = BASE + f'\n[providers.gdrive]\n{field} = "{escaped}"\n'

    with pytest.raises(WebSyncError) as caught:
        config_module.load(_write(tmp_path / "c.toml", text))

    assert caught.value.kind == KIND_CONFIG
    joined = "\n".join(caught.value.problems)
    assert fragment in joined


def test_invalid_gdrive_remote_and_root_are_reported_together(tmp_path: Path) -> None:
    text = BASE + r"""
[providers.gdrive]
remote = "gdrive:../x"
root = "..\\y"
"""
    with pytest.raises(WebSyncError) as caught:
        config_module.load(_write(tmp_path / "c.toml", text))

    joined = "\n".join(caught.value.problems)
    assert "[providers.gdrive].remote 子路径" in joined
    assert "[providers.gdrive].root" in joined
    assert caught.value.kind == KIND_CONFIG


def test_gdrive_root_may_start_with_slash(tmp_path: Path) -> None:
    text = BASE + '\n[providers.gdrive]\nremote = "gdrive:备份"\nroot = "/WebSync"\n'
    loaded = config_module.load(_write(tmp_path / "c.toml", text))

    assert loaded.gdrive.root == "/WebSync"


def test_relative_binary_paths_resolve_against_project_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "app"
    (home / "bin").mkdir(parents=True)
    for name in ("kuake", "goquark", "rclone"):
        tool = home / "bin" / name
        tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        tool.chmod(0o755)
    (home / "tools").mkdir()
    sqlite3 = home / "tools" / "sqlite3"
    sqlite3.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    sqlite3.chmod(0o755)
    text = BASE + """
[tools]
kuake_bin = "bin/kuake"
goquark_bin = "bin/goquark"
sqlite3_bin = "tools/sqlite3"

[providers.gdrive]
rclone_bin = "bin/rclone"
"""
    cfg_file = _write(home / "c.toml", text)
    monkeypatch.setenv("WEBSYNC_HOME", str(home))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    loaded = config_module.load(cfg_file)
    resolved = ops.resolve_tools(loaded)

    assert loaded.kuake_bin == str((home / "bin" / "kuake").resolve())
    assert loaded.goquark_bin == str((home / "bin" / "goquark").resolve())
    assert loaded.sqlite3_bin == str((home / "tools" / "sqlite3").resolve())
    assert loaded.gdrive.rclone_bin == str((home / "bin" / "rclone").resolve())
    assert resolved.kuake is not None and resolved.kuake.path == (home / "bin" / "kuake").resolve()
    assert resolved.rclone is not None and resolved.rclone.path == (home / "bin" / "rclone").resolve()


def test_bare_binary_names_stay_bare(tmp_path: Path) -> None:
    text = BASE + """
[tools]
kuake_bin = "kuake"
goquark_bin = "goquark"
sqlite3_bin = "sqlite3"

[providers.gdrive]
rclone_bin = "rclone"
"""
    loaded = config_module.load(_write(tmp_path / "c.toml", text))

    assert loaded.kuake_bin == "kuake"
    assert loaded.goquark_bin == "goquark"
    assert loaded.sqlite3_bin == "sqlite3"
    assert loaded.gdrive.rclone_bin == "rclone"


def test_committed_config_matches_template() -> None:
    committed = Path(__file__).resolve().parents[1] / "config" / "config.toml"

    assert committed.read_text(encoding="utf-8") == config_module.CONFIG_TEMPLATE


def test_provider_registry_matches_config_and_labels() -> None:
    from websync.providers import PROVIDER_REGISTRY, provider_label

    assert set(PROVIDER_REGISTRY) == set(config_module.SUPPORTED_PROVIDERS)
    for name in config_module.SUPPORTED_PROVIDERS:
        provider_class = PROVIDER_REGISTRY[name]
        assert provider_class.name == name
        assert provider_class.label
        assert provider_label(name) == (provider_class.display_label or provider_class.label)


def test_provider_label_keeps_existing_ui_text() -> None:
    from websync.providers import provider_label

    assert provider_label(config_module.PROVIDER_QUARK) == "夸克网盘"
    assert provider_label(config_module.PROVIDER_GDRIVE) == "Google Drive（rclone）"
    assert provider_label("unknown") == "unknown"


def test_write_template_output_matches_committed_config(tmp_path: Path) -> None:
    """websync init 写出的模板必须与仓库随附 config/config.toml 逐字一致。"""
    committed = Path(__file__).resolve().parents[1] / "config" / "config.toml"
    written = config_module.write_template(tmp_path / "config.toml")

    assert written.read_text(encoding="utf-8") == committed.read_text(encoding="utf-8")
    assert written.read_text(encoding="utf-8") == config_module.CONFIG_TEMPLATE


def test_quark_archive_dirs_can_be_enabled(tmp_path: Path) -> None:
    text = BASE + "\n[providers.quark]\narchive_dirs = true\n"

    loaded = config_module.load(_write(tmp_path / "c.toml", text))

    assert loaded.quark.archive_dirs is True


def test_invalid_quark_archive_dirs_is_config_error(tmp_path: Path) -> None:
    text = BASE + '\n[providers.quark]\narchive_dirs = "yes"\n'

    with pytest.raises(WebSyncError) as caught:
        config_module.load(_write(tmp_path / "c.toml", text))

    assert caught.value.kind == KIND_CONFIG
    joined = "\n".join(caught.value.problems)
    assert "[providers.quark].archive_dirs" in joined


def test_providers_quark_table_must_be_table(tmp_path: Path) -> None:
    text = BASE + '\n[providers]\nquark = "bad"\n'

    with pytest.raises(WebSyncError) as caught:
        config_module.load(_write(tmp_path / "c.toml", text))

    assert any("[providers.quark]" in problem for problem in caught.value.problems)
