from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

APP_NAME = "VPet_for_mac"
ROOT = Path(__file__).resolve().parent
EXPORT_DIR = ROOT / "export"
BUILD_DIR = EXPORT_DIR / "build"
PYI_DIR = EXPORT_DIR / "pyinstaller"
DIST_DIR = EXPORT_DIR / "dist"
APP_PATH = EXPORT_DIR / f"{APP_NAME}.app"
PYI_WORK_DIR = BUILD_DIR / "pyinstaller-work"
ICON_SOURCE = ROOT / "resources" / "app_icon.png"
ICONSET_DIR = BUILD_DIR / "app_icon.iconset"
ICON_FILE = BUILD_DIR / "app_icon.icns"
_EXCLUDED_PLUGIN_DIRS = frozenset({"vendor", "selftest", "build", "__pycache__"})
_EXCLUDED_PLUGIN_SUFFIXES = frozenset({".c", ".cpp", ".h", ".swift"})


def _clean_dir(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path)


def _prepare_export_dirs() -> None:
    EXPORT_DIR.mkdir(exist_ok=True)
    _clean_dir(BUILD_DIR)
    _clean_dir(PYI_DIR)
    _clean_dir(DIST_DIR)
    if APP_PATH.exists():
        shutil.rmtree(APP_PATH)
    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    PYI_DIR.mkdir(parents=True, exist_ok=True)


def _plugin_pyinstaller_args() -> list[str]:
    plugins_dir = ROOT / "plugins"
    if not plugins_dir.is_dir():
        return []
    args: list[str] = []
    for path in sorted(plugins_dir.iterdir()):
        if path.name.startswith((".", "_")) or path.name in _EXCLUDED_PLUGIN_DIRS:
            continue
        if path.is_file() and path.suffix == ".py":
            args.extend(["--hidden-import", f"plugins.{path.stem}", "--add-data", f"{path}:plugins"])
            continue
        entry = path / "plugin.py"
        if not (path.is_dir() and entry.is_file()):
            continue
        args.extend(["--hidden-import", f"plugins.{path.name}.plugin", "--add-data", f"{entry}:plugins/{path.name}"])
        if (path / "helpers").is_dir():
            helper_bins = [
                bin_file
                for bin_file in sorted(path.glob("helpers/*/bin/*"))
                if (
                    bin_file.is_file()
                    and os.access(bin_file, os.X_OK)
                    and not bin_file.name.startswith(".")
                    and bin_file.suffix.lower() not in _EXCLUDED_PLUGIN_SUFFIXES
                    and not any(
                        part.startswith((".", "_")) or part in _EXCLUDED_PLUGIN_DIRS
                        for part in bin_file.relative_to(path).parts[:-1]
                    )
                )
            ]
            if not helper_bins:
                raise RuntimeError(f"插件 {path.name} 包含 helpers/ 目录但缺少可执行二进制")
            for bin_file in helper_bins:
                args.extend(["--add-binary", f"{bin_file}:{bin_file.parent.relative_to(ROOT)}"])
    return args


def _build_icon() -> None:
    if not ICON_SOURCE.exists():
        raise RuntimeError(f"没有图标: {ICON_SOURCE}")
    ICONSET_DIR.mkdir(parents=True, exist_ok=True)
    sizes = [16, 32, 128, 256, 512]
    for size in sizes:
        out = ICONSET_DIR / f"icon_{size}x{size}.png"
        subprocess.run(["sips", "-z", str(size), str(size), str(ICON_SOURCE), "--out", str(out)], check=True)
        retina = ICONSET_DIR / f"icon_{size}x{size}@2x.png"
        if size < 512:
            subprocess.run(["sips", "-z", str(size * 2), str(size * 2), str(ICON_SOURCE), "--out", str(retina)], check=True)
    subprocess.run(["iconutil", "-c", "icns", str(ICONSET_DIR), "-o", str(ICON_FILE)], check=True)


def _build_app() -> None:
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--windowed",
        "--name",
        APP_NAME,
        "--osx-bundle-identifier",
        "com.vpet.for.mac",
        "--icon",
        str(ICON_FILE),
        "--distpath",
        str(DIST_DIR),
        "--workpath",
        str(PYI_WORK_DIR),
        "--specpath",
        str(PYI_DIR),
        "--add-data",
        f"{ROOT / 'assets'}:assets",
        "--add-data",
        f"{ROOT / 'config'}:config",
        *_plugin_pyinstaller_args(),
        str(ROOT / "main.py"),
    ]
    subprocess.run(cmd, check=True)


def _finalize_app() -> None:
    built_app = DIST_DIR / f"{APP_NAME}.app"
    if not built_app.exists():
        raise RuntimeError(f"没找到导出的 app: {built_app}")
    shutil.move(str(built_app), str(APP_PATH))
    if DIST_DIR.exists():
        shutil.rmtree(DIST_DIR)
    info_plist = APP_PATH / "Contents" / "Info.plist"
    if not info_plist.exists():
        raise RuntimeError(f"没找到 Info.plist: {info_plist}")
    with info_plist.open("rb") as f:
        plist_data = plistlib.load(f)
    plist_data["NSAudioCaptureUsageDescription"] = (
        "用于监听系统播放的音乐音量与节拍，让桌宠随音乐跳舞。"
    )
    with info_plist.open("wb") as f:
        plistlib.dump(plist_data, f)
    subprocess.run(["codesign", "--force", "--deep", "--sign", "-", str(APP_PATH)], check=False)


def main() -> int:
    _prepare_export_dirs()
    _build_icon()
    _build_app()
    _finalize_app()
    print(APP_PATH)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
