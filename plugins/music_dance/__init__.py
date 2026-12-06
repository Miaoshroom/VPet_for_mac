"""随音乐跳舞自包含插件包（PEP 562 延迟重导出，避免导入 build.py 等纯工具时触发 PyQt6 依赖）。"""

from __future__ import annotations

import importlib
from typing import Any

_EXPORTS: dict[str, str] = {
    "AudioSample": "plugins.music_dance.connector",
    "DEFAULT_HELPER": "plugins.music_dance.connector",
    "FailureReason": "plugins.music_dance.connector",
    "SubprocessJsonlConnector": "plugins.music_dance.connector",
    "detect_macho_arches": "plugins.music_dance.connector",
    "parse_audio_sample": "plugins.music_dance.connector",
    "resolve_helper_binary": "plugins.music_dance.connector",
    "MusicDanceDevHud": "plugins.music_dance.dev_hud",
    "DEFAULT_MUSIC_APPS": "plugins.music_dance.plugin",
    "MusicDancePlugin": "plugins.music_dance.plugin",
    "NATIVE_BEAT_MS": "plugins.music_dance.plugin",
    "START_HOLD_MS": "plugins.music_dance.plugin",
    "STOP_HOLD_MS": "plugins.music_dance.plugin",
    "compute_dance_glow": "plugins.music_dance.plugin",
}

__all__ = sorted(_EXPORTS)


def __getattr__(name: str) -> Any:
    mod_name = _EXPORTS.get(name)
    if mod_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(mod_name), name)
    globals()[name] = value
    return value
