"""插件注册入口"""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.app_paths import config_path, resource_root

if TYPE_CHECKING:
    from core.plugin_host.host import PluginHost

PLUGINS = resource_root() / "plugins"

Plugin = Any
PluginContext = dict[str, Any]


def setup_plugins(
    context: PluginContext,
    *,
    host: PluginHost | None = None,
) -> list[Plugin]:
    plugins: list[Plugin] = []
    for plugin_cls in _load_plugin_creators():
        api_version = int(getattr(plugin_cls, "PLUGIN_API_VERSION", 1))
        if api_version >= 2:
            if host is None:
                raise ValueError(f"插件 {plugin_cls.__name__} 需要 PluginHost (API v{api_version})")
            plugins.append(plugin_cls(host))
        else:
            plugins.append(plugin_cls(context))

    app = context.get("app")
    for plugin in plugins:
        start = getattr(plugin, "start", None)
        if callable(start):
            start()
        shutdown = getattr(plugin, "shutdown", None)
        if callable(shutdown) and app is not None and hasattr(app, "aboutToQuit"):
            app.aboutToQuit.connect(shutdown)
    return plugins


def _load_plugin_creators() -> list[type]:
    data = json.loads(config_path("plugin_loader.json").read_text(encoding="utf-8"))
    creators = []
    for plugin_name in data.get("plugins", []):
        name = str(plugin_name)
        entry = _plugin_entry_path(name)
        if entry is None:
            continue
        module_name = f"plugins.{name}.plugin" if entry.parent != PLUGINS else f"plugins.{name}"
        module = importlib.import_module(module_name)
        creators.append(getattr(module, _plugin_class_name(name)))
    return creators


def _plugin_entry_path(plugin_name: str) -> Path | None:
    pkg_entry = PLUGINS / plugin_name / "plugin.py"
    if pkg_entry.is_file():
        return pkg_entry
    file_entry = PLUGINS / f"{plugin_name}.py"
    if file_entry.is_file():
        return file_entry
    return None


def _plugin_class_name(plugin_name: str) -> str:
    return "".join(part.capitalize() for part in plugin_name.split("_")) + "Plugin"
