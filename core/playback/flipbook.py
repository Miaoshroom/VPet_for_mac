"""逐帧播放单个动画片段"""

from __future__ import annotations

import bisect
from dataclasses import dataclass
import itertools
import math
from pathlib import Path
import time

from PyQt6.QtCore import QObject, Qt, QTimer, pyqtSignal

from core.playback.clip import Clip


@dataclass(frozen=True)
class FlipbookDebugInfo:
    frame_index: int
    frame_count: int
    frame_path: Path
    interval_ms: int
    clip: Clip


class FlipbookPlayer(QObject):
    """单个 Clip 的定时播放器"""

    frame_changed = pyqtSignal(object)
    finished = pyqtSignal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._on_tick)
        self._clip: Clip | None = None
        self._index = 0
        self._loop = False
        self._frame_started_at: float = 0.0
        self._external_clock: bool = False
        self._external_elapsed_ms: float = 0.0
        self._frame_ends_ms: tuple[int, ...] = ()

    def is_playing(self) -> bool:
        return self._clip is not None and (self._external_clock or self._timer.isActive())

    def is_external_clock(self) -> bool:
        return self._external_clock

    def set_external_clock(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if self._external_clock == enabled:
            return
        self._external_clock = enabled
        if enabled:
            self._timer.stop()
        elif self._clip is not None and not self._timer.isActive():
            self._frame_started_at = time.monotonic()
            self._timer.start(max(1, self._clip.interval_for(self._index)))

    def clip_duration_ms(self) -> int:
        return 0 if self._clip is None else self._clip.duration_ms

    def elapsed_ms(self) -> int:
        if not self.is_playing() or self._clip is None:
            return 0
        if self._external_clock:
            return round(self._external_elapsed_ms)
        base_ms = sum(self._clip.frame_intervals_ms[: self._index])
        frame_ms = self._clip.interval_for(self._index)
        if self._frame_started_at <= 0.0:
            in_frame_ms = 0
        else:
            in_frame_ms = min(
                frame_ms,
                max(0, round((time.monotonic() - self._frame_started_at) * 1000.0)),
            )
        return base_ms + in_frame_ms

    def debug_info(self) -> FlipbookDebugInfo | None:
        if self._clip is None:
            return None
        return FlipbookDebugInfo(
            frame_index=self._index,
            frame_count=len(self._clip),
            frame_path=self._clip.frame_paths[self._index],
            interval_ms=self._clip.interval_for(self._index),
            clip=self._clip,
        )

    def disconnect_finished(self) -> None:
        try:
            self.finished.disconnect()
        except TypeError:
            pass

    def stop(self) -> None:
        self._timer.stop()
        self._clip = None
        self._index = 0
        self._frame_started_at = 0.0
        self._external_elapsed_ms = 0.0
        self._frame_ends_ms = ()

    def play(self, clip: Clip, *, loop: bool) -> None:
        self.stop()
        self._clip = clip
        self._loop = loop
        self._index = 0
        self._frame_ends_ms = tuple(itertools.accumulate(clip.frame_intervals_ms))
        self._emit_current_frame()

    def sync_elapsed_ms(self, elapsed_ms: float) -> bool:
        if not self._external_clock or self._clip is None or isinstance(elapsed_ms, bool):
            return False
        try:
            value = float(elapsed_ms)
        except (TypeError, ValueError):
            return False
        duration = self._frame_ends_ms[-1] if self._frame_ends_ms else 0
        if not math.isfinite(value) or duration <= 0:
            return False
        if value >= duration and not self._loop:
            self.stop()
            self.finished.emit()
            return True
        clamped = max(0.0, max(0.0, value) % duration if self._loop else value)
        self._external_elapsed_ms = clamped
        target_idx = min(len(self._clip) - 1, bisect.bisect_right(self._frame_ends_ms, clamped))
        if target_idx != self._index:
            self._index = target_idx
            self.frame_changed.emit(self._clip.frame(self._index))
        return True

    def _emit_current_frame(self) -> None:
        if self._clip is None:
            return
        self._frame_started_at = time.monotonic()
        self.frame_changed.emit(self._clip.frame(self._index))
        if not self._external_clock:
            self._timer.start(max(1, self._clip.interval_for(self._index)))

    def _on_tick(self) -> None:
        if self._clip is None:
            return
        self._index += 1
        if self._index >= len(self._clip):
            if not self._loop:
                self.stop()
                self.finished.emit()
                return
            self._index = 0
        self._emit_current_frame()
