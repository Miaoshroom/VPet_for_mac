"""项目路径和macOS的路径"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

APP_NAME = "VPet_for_mac"
APP_SETTINGS_CONFIG = "app_settings.json"
SAVE_LOCATION_APP_SUPPORT = "app_support"
SAVE_LOCATION_PROJECT_ROOT = "project_root"


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def resource_root() -> Path:
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass is not None:
            return Path(meipass)
    return Path(__file__).resolve().parent.parent


def assets_dir() -> Path:
    return resource_root() / "assets"


def item_icons_dir() -> Path:
    return assets_dir() / "item_icons"


def bundled_config_dir() -> Path:
    return resource_root() / "config"


def app_support_dir() -> Path:
    return Path.home() / "Library" / "Application Support" / APP_NAME


def project_save_data_dir() -> Path:
    return resource_root() / "saves"


def app_support_save_data_dir() -> Path:
    return app_support_dir() / "saves"


def user_config_dir() -> Path:
    path = app_support_dir() / "config"
    path.mkdir(parents=True, exist_ok=True)
    return path


def save_data_dir() -> Path:
    path = _configured_save_data_dir()
    path.mkdir(parents=True, exist_ok=True)
    return path


def save_game_path(name: str = "savegame.json") -> Path:
    return save_data_dir() / name


def config_path(name: str) -> Path:
    bundled = bundled_config_dir() / name
    if not is_frozen():
        return bundled

    user_path = user_config_dir() / name
    if not user_path.exists():
        if not bundled.exists():
            raise FileNotFoundError(f"缺少默认配置文件: {bundled}")
        user_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(bundled, user_path)
    return user_path


def _configured_save_data_dir() -> Path:
    if _configured_save_location() == SAVE_LOCATION_PROJECT_ROOT and not is_frozen():
        return project_save_data_dir()
    return app_support_save_data_dir()


def _configured_save_location() -> str:
    settings = _load_app_settings()
    location = str(settings.get("save_location", SAVE_LOCATION_APP_SUPPORT)).strip()
    if location == SAVE_LOCATION_PROJECT_ROOT:
        return SAVE_LOCATION_PROJECT_ROOT
    return SAVE_LOCATION_APP_SUPPORT


def _load_app_settings() -> dict[str, object]:
    try:
        payload = json.loads(config_path(APP_SETTINGS_CONFIG).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return payload


def pet_runtime_lock_path() -> Path:
    digest = hashlib.sha1(str(resource_root().resolve()).encode("utf-8")).hexdigest()[:12]
    return Path(tempfile.gettempdir()) / f"vpet-for-mac-{digest}.lock"


def acquire_pet_runtime_lock(lock_path: Path | None = None) -> int | None:
    path = lock_path or pet_runtime_lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # O_CLOEXEC 防止 QProcess.startDetached 拉起的编辑器继承锁 fd
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise


def release_pet_runtime_lock(fd: int | None) -> None:
    if fd is None:
        return
    try:
        os.close(fd)  # 关闭 fd 时内核自动释放 flock
    except OSError:
        pass


def is_pet_running(lock_path: Path | None = None) -> bool:
    path = lock_path or pet_runtime_lock_path()
    try:
        fd = os.open(path, os.O_RDWR | os.O_CLOEXEC)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
