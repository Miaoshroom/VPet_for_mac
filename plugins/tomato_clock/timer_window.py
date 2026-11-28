"""番茄钟悬浮计时窗口。"""

from __future__ import annotations

from PyQt6.QtCore import QEvent, QRect, Qt, QTimer
from PyQt6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget

FOLLOW_INTERVAL_MS = 250
DEFAULT_Y_OFFSET_PX = -28
SCREEN_EDGE_MARGIN_PX = 8


class TomatoClockWindow(QWidget):
    def __init__(self, target_window: QWidget, *, y_offset_px: int = DEFAULT_Y_OFFSET_PX) -> None:
        super().__init__(
            target_window,
            Qt.WindowType.Window
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.NoDropShadowWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.WindowTransparentForInput,
        )
        self._target_window = target_window
        self._y_offset_px = int(y_offset_px)
        self._follow_timer = QTimer(self)
        self._follow_timer.timeout.connect(self.update_position)

        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        self._action_label = QLabel("番茄钟")
        self._time_label = QLabel("00:00")
        self._count_label = QLabel("自律 0 次")
        self._action_label.setObjectName("actionLabel")
        self._time_label.setObjectName("timeLabel")
        self._count_label.setObjectName("countLabel")

        self._action_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._time_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._count_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 9, 14, 9)
        layout.setSpacing(2)
        layout.addWidget(self._action_label)
        layout.addWidget(self._time_label)
        layout.addWidget(self._count_label)

        self.setStyleSheet(
            """
            QWidget {
                background: rgba(34, 43, 52, 205);
                border-radius: 12px;
            }
            QLabel {
                color: #F4FAFF;
                background: transparent;
                font-family: 'PingFang SC';
            }
            QLabel#actionLabel {
                font-size: 12px;
                font-weight: 600;
            }
            QLabel#timeLabel {
                font-size: 24px;
                font-weight: 700;
            }
            QLabel#countLabel {
                font-size: 11px;
                color: #C8D6E5;
            }
            """
        )
        self.setMinimumWidth(136)
        self._target_window.installEventFilter(self)
        target_window.destroyed.connect(self.close)

    def show_timer(
        self,
        *,
        action_title: str,
        phase_title: str,
        remaining_seconds: int,
        count: int,
    ) -> None:
        self.update_timer(
            action_title=action_title,
            phase_title=phase_title,
            remaining_seconds=remaining_seconds,
            count=count,
        )
        self.update_position()
        self.show()
        self.raise_()
        if not self._follow_timer.isActive():
            self._follow_timer.start(FOLLOW_INTERVAL_MS)

    def update_timer(
        self,
        *,
        action_title: str,
        phase_title: str,
        remaining_seconds: int,
        count: int,
    ) -> None:
        self._action_label.setText(f"{phase_title} · {action_title}")
        self._time_label.setText(_format_seconds(remaining_seconds))
        self._count_label.setText(f"自律 {count} 次")
        self.adjustSize()
        if self.isVisible():
            self.update_position()

    def hide_timer(self) -> None:
        self._follow_timer.stop()
        self.hide()

    def set_y_offset_px(self, value: int) -> None:
        self._y_offset_px = int(value)
        if self.isVisible():
            self.update_position()

    def eventFilter(self, obj, event) -> bool:
        if obj is self._target_window:
            event_type = event.type()
            if event_type in (QEvent.Type.Move, QEvent.Type.Resize):
                if self.isVisible():
                    self.update_position()
            elif event_type == QEvent.Type.Close:
                self.hide_timer()
        return super().eventFilter(obj, event)

    def update_position(self) -> None:
        target_rect = self._target_window.geometry()
        desired_x = target_rect.x() + (target_rect.width() - self.width()) // 2
        max_local_y = max(0, target_rect.height() - self.height())
        local_y = min(max(0, max_local_y + self._y_offset_px), max_local_y)
        desired_y = target_rect.y() + local_y

        bounds = self._screen_bounds()
        if bounds is not None:
            min_x = bounds.left() + SCREEN_EDGE_MARGIN_PX
            max_x = max(
                min_x,
                bounds.x() + bounds.width() - self.width() - SCREEN_EDGE_MARGIN_PX,
            )
            min_y = bounds.top() + SCREEN_EDGE_MARGIN_PX
            max_y = max(
                min_y,
                bounds.y() + bounds.height() - self.height() - SCREEN_EDGE_MARGIN_PX,
            )
            x = max(min_x, min(desired_x, max_x))
            y = max(min_y, min(desired_y, max_y))
        else:
            x = desired_x
            y = desired_y

        self.move(x, y)
        self.raise_()

    def _screen_bounds(self) -> QRect | None:
        screen = self._target_window.screen() or QApplication.primaryScreen()
        if screen is None:
            return None
        return QRect(screen.availableGeometry())


def _format_seconds(seconds: int) -> str:
    value = max(0, int(seconds))
    minutes, seconds = divmod(value, 60)
    return f"{minutes:02d}:{seconds:02d}"
