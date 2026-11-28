"""插件宿主层"""

from core.plugin_host.host import PluginHost, PointerOverride
from core.plugin_host.loader import Plugin, PluginContext, setup_plugins
from core.plugin_host.runtime import (
    PRIORITY_BACKGROUND,
    PRIORITY_DEFAULT,
    PRIORITY_QUIET_MODE,
    PRIORITY_SESSION,
    PluginRuntime,
)

__all__ = [
    "PRIORITY_BACKGROUND",
    "PRIORITY_DEFAULT",
    "PRIORITY_QUIET_MODE",
    "PRIORITY_SESSION",
    "Plugin",
    "PluginContext",
    "PluginHost",
    "PluginRuntime",
    "PointerOverride",
    "setup_plugins",
]
