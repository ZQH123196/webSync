"""Provider 注册表与选择器。"""

from __future__ import annotations

from ..config import PROVIDER_GDRIVE, PROVIDER_QUARK, SUPPORTED_PROVIDERS, Config
from ..errors import KIND_CONFIG, WebSyncError
from ..tools import Toolset
from .base import SCOPE_ALL, SCOPE_PULL, SCOPE_PUSH, Check, RemoteProvider


def build_provider(config: Config, toolset: Toolset) -> RemoteProvider:
    """按配置里的 Provider 名称实例化统一实现。非法值立即报配置错误。"""
    if config.provider == PROVIDER_QUARK:
        from .quark import QuarkProvider

        return QuarkProvider(config, toolset)
    if config.provider == PROVIDER_GDRIVE:
        from .gdrive import GdriveProvider

        return GdriveProvider(config, toolset)
    raise WebSyncError(
        KIND_CONFIG,
        f"不支持的 Provider：{config.provider}",
        problems=[f"可选值：{' / '.join(SUPPORTED_PROVIDERS)}"],
    )


def provider_label(name: str) -> str:
    if name == PROVIDER_QUARK:
        return "夸克网盘"
    if name == PROVIDER_GDRIVE:
        return "Google Drive（rclone）"
    return name


__all__ = [
    "Check",
    "RemoteProvider",
    "SCOPE_ALL",
    "SCOPE_PULL",
    "SCOPE_PUSH",
    "build_provider",
    "provider_label",
]
