from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = next(path for path in Path(__file__).resolve().parents if (path / "main.py").is_file())
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PyQt6.QtCore import QPoint, QRect, Qt
from PyQt6.QtWidgets import QApplication, QMenu, QWidget

from ui.pet_window import PetWindow


class PetPresetPositionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.window = QWidget(flags=Qt.WindowType.FramelessWindowHint)
        self.window.resize(290, 260)
        self.window.move(-5000, -5000)
        self.interrupted = False
        self.window._interrupt_auto_move = self.interrupt_movement
        self.window._reposition_status_panel = lambda: None
        self.window.return_to_preset_position = (
            lambda: PetWindow.return_to_preset_position(self.window)
        )
        self.addCleanup(self.window.close)

    def interrupt_movement(self) -> None:
        self.interrupted = True

    def restore(self, settings: dict, bounds: QRect) -> None:
        with (
            patch("ui.pet_window_parts.display_controller.load_settings", return_value=settings),
            patch("ui.pet_window_parts.display_controller.QApplication.primaryScreen") as screen,
        ):
            screen.return_value.availableGeometry.return_value = bounds
            self.window.return_to_preset_position()

    def test_offscreen_pet_returns_to_bottom_right_with_default_margins(self) -> None:
        bounds = QRect(0, 25, 1440, 800)
        self.restore({}, bounds)
        self.assertEqual(self.window.pos(), QPoint(1126, 541))
        self.assertTrue(bounds.contains(self.window.geometry()))
        self.assertTrue(self.interrupted)
        self.assertTrue(self.window.isVisible())

    def test_custom_margins_use_primary_screen_origin_and_current_pet_size(self) -> None:
        self.window.resize(180, 200)
        bounds = QRect(-1920, -100, 1920, 1000)
        self.restore({"preset_position": {"right_margin": 60, "bottom_margin": 80}}, bounds)
        self.assertEqual(self.window.pos(), QPoint(-240, 620))
        self.assertTrue(bounds.contains(self.window.geometry()))

    def test_excessive_or_negative_margins_keep_pet_inside_screen(self) -> None:
        bounds = QRect(100, 50, 900, 700)
        self.restore({"preset_position": {"right_margin": 5000, "bottom_margin": -100}}, bounds)
        self.assertEqual(self.window.pos(), QPoint(100, 490))
        self.assertTrue(bounds.contains(self.window.geometry()))

    def test_statusbar_action_recovers_pet(self) -> None:
        self.window._populate_legacy_menu = lambda menu, **kwargs: menu.addAction("退出")
        menu = QMenu()
        self.addCleanup(menu.close)
        PetWindow.populate_statusbar_menu(self.window, menu)
        action = next(action for action in menu.actions() if action.text() == "回到预设位置")
        action.trigger()
        bounds = self.app.primaryScreen().availableGeometry()
        self.assertTrue(bounds.contains(self.window.geometry()))
        self.assertTrue(self.interrupted)


if __name__ == "__main__":
    unittest.main()
