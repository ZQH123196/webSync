"""Provider 注册表与选择器。"""

from __future__ import annotations

from ..config import PROVIDER_GDRIVE, PROVIDER_QUARK, SUPPORTED_PROVIDERS, Config
from ..errors import KIND_CONFIG, WebSyncError
from ..tools import Toolset
from .base import SCOPE_ALL, SCOPE_PULL, SCOPE_PUSH, Check, RemoteProvider
from .gdrive import GdriveProvider
from .quark import QuarkProvider

# Provider 名称 → 实现类。类引用、label 与 display_label 都在 Provider 类自身，
# 注册表只做名称到类的声明映射，避免展示标签在注册表外再写一套。
PROVIDER_REGISTRY: dict[str, type[RemoteProvider]] = {
    PROVIDER_QUARK: QuarkProvider,
    PROVIDER_GDRIVE: GdriveProvider,
}


def build_provider(config: Config, toolset: Toolset) -> RemoteProvider:
    """按配置里的 Provider 名称实例化统一实现。非法值立即报配置错误。"""
    provider_class = PROVIDER_REGISTRY.get(config.provider)
    if provider_class is None:
        raise WebSyncError(
            KIND_CONFIG,
            f"不支持的 Provider：{config.provider}",
            problems=[f"可选值：{' / '.join(SUPPORTED_PROVIDERS)}"],
        )
    return provider_class(config, toolset)


def provider_label(name: str) -> str:
    """Provider 的展示标签。未知名称原样返回。"""
    provider_class = PROVIDER_REGISTRY.get(name)
    if provider_class is None:
        return name
    return provider_class.display_label or provider_class.label


__all__ = [
    "Check",
    "PROVIDER_REGISTRY",
    "RemoteProvider",
    "SCOPE_ALL",
    "SCOPE_PULL",
    "SCOPE_PUSH",
    "build_provider",
    "provider_label",
]
