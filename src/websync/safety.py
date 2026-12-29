"""路径与名称安全校验的唯一来源。

配置加载、CLI 参数、rclone 路径拼装、目录列表解析与归档打包/解包
都从这里取规则，避免多处手写后出现拒绝集合漂移。

两级名称规则保持原样：
- 路径安全校验只拒绝空名、``.``、``..``、路径分隔符与控制字符，
  允许 ``* ? [ ]`` 等普通文件名字符；
- 删除校验在路径安全基础上额外拒绝通配符。
"""

from __future__ import annotations

from dataclasses import dataclass

from .errors import KIND_CONFIG, WebSyncError

PATH_SEPARATOR_CHARS = frozenset("/\\")
DELETE_WILDCARD_CHARS = frozenset("*?[]")

ISSUE_EMPTY = "empty"
ISSUE_CONTROL = "control"
ISSUE_BACKSLASH = "backslash"
ISSUE_MISSING_ROOT = "missing_root"
ISSUE_TRAVERSAL = "traversal"

# 同一份问题码对应两套既有文案：配置加载用带空格的收集文案，
# CLI 参数用紧凑文案（空名不带空格、控制字符带 repr）。两套入口的
# 判定顺序与输出逐字保持原有语义，只共享判定与映射表。
_LOGICAL_DIR_TEMPLATES: dict[str, tuple[str, str]] = {
    ISSUE_EMPTY: ("{label} 不能为空", "{label}不能为空"),
    ISSUE_CONTROL: (
        "{label} 不能包含控制字符",
        "{label}不能包含控制字符：{value!r}",
    ),
    ISSUE_BACKSLASH: (
        "{label} 不能包含反斜杠：{value}",
        "{label}不能包含反斜杠：{value}",
    ),
    ISSUE_MISSING_ROOT: (
        "{label} 必须以 / 开头：{value}",
        "{label}必须以 / 开头：{value}",
    ),
    ISSUE_TRAVERSAL: (
        "{label} 不能包含 ..：{value}",
        "{label}不能包含 ..：{value}",
    ),
}


@dataclass(frozen=True)
class PathIssue:
    """一条逻辑远端目录校验问题。"""

    code: str
    value: str


def has_control_chars(text: str) -> bool:
    """是否包含 ASCII 控制字符（含 DEL）。"""
    return any(ord(char) < 32 or ord(char) == 127 for char in text)


def has_dotdot_segment(raw: str, *, split_backslash: bool = False) -> bool:
    """是否包含 ``..`` 路径段。"""
    text = raw.replace("\\", "/") if split_backslash else raw
    return any(part == ".." for part in text.split("/"))


def path_fragment_problems(raw: str, label: str) -> list[str]:
    """按 / 与反斜杠同时拆分，拒绝 .. 段与控制字符。"""
    problems: list[str] = []
    if has_control_chars(raw):
        problems.append(f"{label} 不能包含控制字符")
    if has_dotdot_segment(raw, split_backslash=True):
        problems.append(f"{label} 不能包含 ..：{raw}")
    return problems


def _logical_dir_issues(raw: str, *, strip: bool) -> list[PathIssue]:
    """按原有判定顺序收集问题。``strip`` 只由配置加载入口开启。"""
    value = raw.strip() if strip else raw
    if not value:
        return [PathIssue(ISSUE_EMPTY, value)]
    issues: list[PathIssue] = []
    if has_control_chars(value):
        issues.append(PathIssue(ISSUE_CONTROL, value))
    if "\\" in value:
        issues.append(PathIssue(ISSUE_BACKSLASH, value))
    if not value.startswith("/"):
        issues.append(PathIssue(ISSUE_MISSING_ROOT, value))
        return issues
    if has_dotdot_segment(value):
        issues.append(PathIssue(ISSUE_TRAVERSAL, value))
    return issues


def _format_logical_dir_issue(issue: PathIssue, label: str, *, cli: bool) -> str:
    template = _LOGICAL_DIR_TEMPLATES[issue.code][1 if cli else 0]
    return template.format(label=label, value=issue.value)


def logical_dir_problems(raw: str, label: str) -> list[str]:
    """逻辑远端目录（``/...``）的问题，配置加载用（先 strip 再收集全部问题）。"""
    return [
        _format_logical_dir_issue(issue, label, cli=False)
        for issue in _logical_dir_issues(raw, strip=True)
    ]


def validate_logical_dir(raw: str, label: str = "远端目录") -> str:
    """校验 CLI 传入的逻辑远端目录；按原值严格校验，非法时抛配置错误。"""
    issues = _logical_dir_issues(raw, strip=False)
    if issues:
        raise WebSyncError(
            KIND_CONFIG,
            _format_logical_dir_issue(issues[0], label, cli=True),
        )
    return raw


def validate_entry_name(name: str) -> str:
    """路径安全校验：条目名只代表当前目录下的一个直接子项。

    只拒绝空名、``.``、``..``、路径分隔符与控制字符；
    ``* ? [ ]`` 等普通文件名字符允许通过。用于列表、上传、下载、
    递归与建目录，以及 ``stat``/``download`` 等查询类 CLI 参数。
    """
    if not isinstance(name, str) or not name or name in (".", ".."):
        raise ValueError(f"远端名称不合法：{name!r}")
    if any(char in PATH_SEPARATOR_CHARS for char in name):
        raise ValueError(f"远端名称不能包含路径分隔符：{name!r}")
    if has_control_chars(name):
        raise ValueError(f"远端名称包含控制字符：{name!r}")
    return name


def validate_delete_name(name: str) -> str:
    """删除类 CLI 输入防护：在路径安全基础上额外拒绝通配符。"""
    validate_entry_name(name)
    if any(char in DELETE_WILDCARD_CHARS for char in name):
        raise ValueError(f"远端删除目标不能包含通配符：{name!r}")
    return name
