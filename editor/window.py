"""编辑器壳：QTabWidget 容器 + 保存，不管各 tab 内部逻辑"""
from __future__ import annotations

from pathlib import Path

from PyQt6.QtGui import QAction, QIcon
from PyQt6.QtWidgets import QMainWindow, QTabWidget, QMessageBox

from core.playback.clip import clear_frame_cache
from editor.tabs.actions import ActionsTab
from editor.tabs.asset_prep import AssetPrepTab
from editor.tabs.assets import AssetsTab
from editor.tabs.beat_sync import BeatSyncTab
from editor.tabs.behavior import BehaviorTab
from editor.tabs.care_overlay import CareOverlayTab
from editor.tabs.interactions import InteractionsTab
from editor.tabs.plugins import PluginsTab


class EditorWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("桌宠编辑器")
        self.setWindowIcon(QIcon(str(_app_icon_path())))
        self.resize(960, 680)

        self._tabs = QTabWidget(self)
        self.setCentralWidget(self._tabs)

        self._asset_prep_tab = AssetPrepTab(self)
        self._assets_tab = AssetsTab(self)
        self._care_overlay_tab = CareOverlayTab(self)
        self._beat_sync_tab = BeatSyncTab(self)
        self._beat_sync_tab.assets_will_change.connect(self._on_assets_will_change)
        self._beat_sync_tab.assets_changed.connect(self._on_assets_changed)

        self._tabs.addTab(self._asset_prep_tab, "素材配制")
        self._tabs.addTab(self._assets_tab, "动作素材")
        self._tabs.addTab(self._beat_sync_tab, "卡点编辑")
        self._tabs.addTab(ActionsTab(self), "动作注册")
        self._tabs.addTab(InteractionsTab(self), "互动区域")
        self._tabs.addTab(self._care_overlay_tab, "叠层位置")
        self._tabs.addTab(BehaviorTab(self), "自动行为")
        self._tabs.addTab(PluginsTab(self), "插件开关")

        save_action = QAction("保存", self)
        save_action.setShortcut("Ctrl+S")
        save_action.triggered.connect(self._save_current)
        self.menuBar().addAction(save_action)

    def _on_assets_will_change(self) -> None:
        self._assets_tab._player.stop()
        self._care_overlay_tab._player.stop()

    def _on_assets_changed(self) -> None:
        clear_frame_cache()
        self._assets_tab._reload()
        self._care_overlay_tab._load_catalog()
        self._care_overlay_tab._refresh_preview(play=False)
        self._asset_prep_tab._refresh_tree()

    def _save_current(self) -> None:
        tab = self._tabs.currentWidget()
        if not hasattr(tab, "save"):
            return
        try:
            if tab.save() is False:
                return
            if isinstance(tab, BeatSyncTab):
                return
            QMessageBox.information(self, "保存", "保存成功。请重启桌宠以生效。")
        except Exception as exc:
            QMessageBox.critical(self, "保存失败", str(exc))

    def closeEvent(self, event) -> None:  # type: ignore[override]
        self._beat_sync_tab._stop_playback()
        self._assets_tab._player.stop()
        self._care_overlay_tab._player.stop()
        super().closeEvent(event)


def _app_icon_path() -> Path:
    return Path(__file__).resolve().parent.parent / "resources" / "app_icon.png"
