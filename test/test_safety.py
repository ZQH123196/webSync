"""路径与名称安全校验单源模块。"""

from __future__ import annotations

import pytest

from websync import safety
from websync.errors import KIND_CONFIG, WebSyncError

pytestmark = [pytest.mark.fast]


@pytest.mark.parametrize("text", ["", "正常名称.txt", "a[1].txt", "x*y?.txt", "普通 文件.txt"])
def test_has_control_chars_allows_normal_names(text: str) -> None:
    assert safety.has_control_chars(text) is False


@pytest.mark.parametrize("text", ["bad\x00", "bad\x01", "bad\x1f", "bad\x7f"])
def test_has_control_chars_detects_all_ascii_controls(text: str) -> None:
    assert safety.has_control_chars(text) is True


@pytest.mark.parametrize("name", ["a[1].txt", "x*y?.txt", "普通 文件.txt"])
def test_validate_entry_name_allows_wildcards(name: str) -> None:
    assert safety.validate_entry_name(name) == name


@pytest.mark.parametrize(
    "name",
    ["", ".", "..", "../evil", "a/b", "a\\b", "bad\x01name", "bad\x7fname"],
)
def test_validate_entry_name_rejects_unsafe(name: str) -> None:
    with pytest.raises(ValueError):
        safety.validate_entry_name(name)


@pytest.mark.parametrize("name", ["a*", "q?", "a[1]", "x*y?.txt"])
def test_validate_delete_name_rejects_wildcards(name: str) -> None:
    with pytest.raises(ValueError):
        safety.validate_delete_name(name)


def test_delete_validation_is_strictly_stricter_than_path_validation() -> None:
    name = "a[1].txt"
    assert safety.validate_entry_name(name) == name
    with pytest.raises(ValueError):
        safety.validate_delete_name(name)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", "远端目录不能为空"),
        ("relative", "远端目录必须以 / 开头：relative"),
        ("no-slash", "远端目录必须以 / 开头：no-slash"),
        (" /ok", "远端目录必须以 / 开头： /ok"),
        (" /a/../b", "远端目录必须以 / 开头： /a/../b"),
        ("\t/ok", "远端目录不能包含控制字符：'\\t/ok'"),
        ("/ok\x1c", "远端目录不能包含控制字符：'/ok\\x1c'"),
        ("/ok\n", "远端目录不能包含控制字符：'/ok\\n'"),
        ("/bad\x01", "远端目录不能包含控制字符：'/bad\\x01'"),
        ("/a\\b", "远端目录不能包含反斜杠：/a\\b"),
        ("/a/..", "远端目录不能包含 ..：/a/.."),
        ("/a/../b", "远端目录不能包含 ..：/a/../b"),
    ],
)
def test_validate_logical_dir_is_strict_and_keeps_cli_error_text_exact(
    raw: str, expected: str
) -> None:
    """CLI 入口按原值严格校验，不 strip，文案沿用原 _check_remote_dir。"""
    with pytest.raises(WebSyncError) as caught:
        safety.validate_logical_dir(raw)

    assert caught.value.kind == KIND_CONFIG
    assert caught.value.message == expected


def test_validate_logical_dir_accepts_wildcard_and_normal_path() -> None:
    assert safety.validate_logical_dir("/备份[1]/x*y?") == "/备份[1]/x*y?"


def test_logical_dir_problems_collects_all_issues() -> None:
    problems = safety.logical_dir_problems("/a/../b\\c\x01", "[remote].dir")

    joined = "\n".join(problems)
    assert "控制字符" in joined
    assert "反斜杠" in joined
    assert "不能包含 .." in joined


def test_logical_dir_problems_stops_after_missing_leading_slash() -> None:
    problems = safety.logical_dir_problems("no-slash/../x", "[remote].dir")

    assert len(problems) == 1
    assert "必须以 / 开头" in problems[0]


def test_path_fragment_problems_collects_control_and_traversal() -> None:
    problems = safety.path_fragment_problems("a/../b\x01", "[providers.gdrive].root")

    joined = "\n".join(problems)
    assert "控制字符" in joined
    assert "不能包含 .." in joined
    assert safety.path_fragment_problems("备份/子目录", "root") == []


def test_has_dotdot_segment_handles_both_separators() -> None:
    assert safety.has_dotdot_segment("a/../b") is True
    assert safety.has_dotdot_segment("a\\..\\b", split_backslash=True) is True
    assert safety.has_dotdot_segment("a\\..\\b") is False
    assert safety.has_dotdot_segment("a/..b/c") is False


def test_validate_logical_dir_returns_original_value_without_stripping() -> None:
    assert safety.validate_logical_dir("/ok") == "/ok"
    assert safety.validate_logical_dir("/ok ") == "/ok "


@pytest.mark.parametrize("raw", [" /ok ", "\t/ok", "/ok"])
def test_logical_dir_problems_keeps_tolerant_strip_semantics(raw: str) -> None:
    """配置加载入口保持先 strip 再校验的宽容语义。"""
    assert safety.logical_dir_problems(raw, "[remote].dir") == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("   ", "[remote].dir 不能为空"),
        ("\t", "[remote].dir 不能为空"),
        (" /a/../b", "[remote].dir 不能包含 ..：/a/../b"),
        ("/ok\x01", "[remote].dir 不能包含控制字符"),
    ],
)
def test_logical_dir_problems_reports_collected_config_text(
    raw: str, expected: str
) -> None:
    assert safety.logical_dir_problems(raw, "[remote].dir") == [expected]
