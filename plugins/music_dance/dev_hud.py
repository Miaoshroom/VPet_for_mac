"""随音乐跳舞调试悬浮窗。"""

from __future__ import annotations

from collections.abc import Callable

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget


class MusicDanceDevHud(QWidget):
    """20Hz 轻量可点击 Dev HUD（仅 dev_mode=true 启用）。"""

    def __init__(
        self,
        *,
        on_early: Callable[[], None],
        on_late: Callable[[], None],
        on_reset: Callable[[], None],
    ) -> None:
        super().__init__(
            None,
            Qt.WindowType.Window
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.NoDropShadowWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowDoesNotAcceptFocus,
        )
        self.setObjectName("musicDanceDevHud")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self._status_label = QLabel("BPM -- · 待命 · err +0ms")
        self._route_label = QLabel("[内置] 延迟 -20ms")
        self._early_btn = QPushButton("早10")
        self._late_btn = QPushButton("晚10")
        self._reset_btn = QPushButton("重置")

        for btn in (self._early_btn, self._late_btn, self._reset_btn):
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)

        self._early_btn.clicked.connect(on_early)
        self._late_btn.clicked.connect(on_late)
        self._reset_btn.clicked.connect(on_reset)

        controls = QHBoxLayout()
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(4)
        controls.addWidget(self._route_label)
        controls.addWidget(self._early_btn)
        controls.addWidget(self._late_btn)
        controls.addWidget(self._reset_btn)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(4)
        layout.addWidget(self._status_label)
        layout.addLayout(controls)

        self.setStyleSheet(
            "QWidget#musicDanceDevHud { background: rgba(20, 24, 30, 210); border-radius: 8px; }"
            "QLabel { color: #F4FAFF; background: transparent;"
            " font-family: Menlo, 'PingFang SC', monospace; font-size: 11px; }"
            "QPushButton { color: #F4FAFF; background: rgba(255, 255, 255, 36); border: none;"
            " border-radius: 4px; padding: 2px 6px;"
            " font-family: Menlo, 'PingFang SC', monospace; font-size: 11px; }"
            "QPushButton:hover { background: rgba(255, 255, 255, 68); }"
        )

    def update_status(self, status_text: str, route_text: str) -> bool:
        changed = False
        if self._status_label.text() != status_text:
            self._status_label.setText(status_text)
            changed = True
        if self._route_label.text() != route_text:
            self._route_label.setText(route_text)
            changed = True
        if changed:
            self.adjustSize()
        return changed
