"""插件注册入口"""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.app_paths import config_path

if TYPE_CHECKING:
    from core.plugin_host.host import PluginHost

ROOT = Path(__file__).resolve().parents[2]
PLUGINS = ROOT / "plugins"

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
        module = importlib.import_module(_plugin_module_name(name))
        creators.append(getattr(module, _plugin_class_name(name)))
    return creators


def _plugin_module_name(plugin_name: str) -> str:
    if (PLUGINS / plugin_name / "plugin.py").is_file():
        return f"plugins.{plugin_name}.plugin"
    return f"plugins.{plugin_name}"


def _plugin_class_name(plugin_name: str) -> str:
    return "".join(part.capitalize() for part in plugin_name.split("_")) + "Plugin"
