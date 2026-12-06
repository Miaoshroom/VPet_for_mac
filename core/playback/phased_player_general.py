"""通用 start-loop-end 播放状态机"""

from __future__ import annotations

from collections.abc import Callable

from PyQt6.QtCore import QObject, pyqtSignal

from core.playback.clip import Mode
from core.playback.flipbook import FlipbookPlayer


class PhasedSequencePlayer(QObject):
    """按 start -> loop -> end 播放分段 Mode"""

    frame_changed = pyqtSignal(object)
    loop_entered = pyqtSignal()
    finished = pyqtSignal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._player = FlipbookPlayer(self)
        self._player.frame_changed.connect(self.frame_changed)
        self._player.finished.connect(self._on_clip_finished)
        self._mode: Mode | None = None
        self._loop_left = 0
        self._loop_forever = False
        self._phase = "idle"
        self._paused = False
        self._external_loop_clock: bool = False
        self._on_finished: Callable[[], None] | None = None
        self._mode_factory: Callable[[], Mode] | None = None

    def is_active(self) -> bool:
        return self._phase != "idle"

    def is_paused(self) -> bool:
        return self._paused

    def loop_progress(self) -> tuple[int, int] | None:
        if self._phase != "loop" or self._mode is None or self._paused:
            return None
        return (self._player.elapsed_ms(), self._mode.loop.duration_ms)

    def sync_loop_elapsed_ms(self, elapsed_ms: float) -> bool:
        if self._phase != "loop" or self._mode is None or self._paused or not self._external_loop_clock:
            return False
        return self._player.sync_elapsed_ms(elapsed_ms)

    def play(
        self,
        mode: Mode,
        loop_count: int = 1,
        on_finished: Callable[[], None] | None = None,
        *,
        mode_factory: Callable[[], Mode] | None = None,
        skip_start: bool = False,
        external_loop_clock: bool = False,
    ) -> bool:
        if not self._start(
            mode,
            on_finished,
            mode_factory,
            skip_start=skip_start,
            external_loop_clock=external_loop_clock,
        ):
            return False
        self._loop_left = max(1, int(loop_count))
        self._loop_forever = False
        self._play_current_phase()
        return True

    def play_forever(
        self,
        mode: Mode,
        on_finished: Callable[[], None] | None = None,
        *,
        mode_factory: Callable[[], Mode] | None = None,
        skip_start: bool = False,
        external_loop_clock: bool = False,
    ) -> bool:
        if not self._start(
            mode,
            on_finished,
            mode_factory,
            skip_start=skip_start,
            external_loop_clock=external_loop_clock,
        ):
            return False
        self._loop_left = 0
        self._loop_forever = True
        self._play_current_phase()
        return True

    def switch_to_loop(
        self,
        mode: Mode,
        *,
        mode_factory: Callable[[], Mode] | None = None,
    ) -> bool:
        if not self.is_active() or not mode.is_phased or mode.start is None or mode.end is None:
            return False
        self._mode = mode
        self._mode_factory = mode_factory
        self._phase = "loop"
        if self._loop_forever or self._loop_left <= 0:
            self._loop_left = 0
            self._loop_forever = True
        if not self._paused:
            self._play_current_phase()
        return True

    def finish(self) -> bool:
        if not self.is_active() or self._mode is None:
            return False
        if self._phase == "end":
            return True
        self._loop_left = 0
        self._loop_forever = False
        self._phase = "end"
        if not self._paused:
            self._play_current_phase()
        return True

    def pause(self) -> bool:
        if not self.is_active() or self._paused:
            return False
        self._paused = True
        self._player.stop()
        return True

    def resume(self) -> bool:
        if not self.is_active() or not self._paused:
            return False
        self._paused = False
        self._play_current_phase()
        return True

    def stop(self) -> None:
        self._external_loop_clock = False
        self._player.set_external_clock(False)
        self._player.stop()
        self._mode = None
        self._loop_left = 0
        self._loop_forever = False
        self._phase = "idle"
        self._paused = False
        self._on_finished = None
        self._mode_factory = None

    def _start(
        self,
        mode: Mode,
        on_finished: Callable[[], None] | None,
        mode_factory: Callable[[], Mode] | None,
        *,
        skip_start: bool = False,
        external_loop_clock: bool = False,
    ) -> bool:
        if self.is_active() or not mode.is_phased or mode.start is None or mode.end is None:
            return False
        self._mode = mode
        self._phase = "loop" if skip_start else "start"
        self._paused = False
        self._external_loop_clock = bool(external_loop_clock)
        self._on_finished = on_finished
        self._mode_factory = mode_factory
        return True

    def _play_current_phase(self) -> None:
        if self._mode is None:
            self.stop()
            return
        clip_map = {
            "start": self._mode.start,
            "loop": self._mode.loop,
            "end": self._mode.end,
        }
        clip = clip_map.get(self._phase)
        if clip is None:
            self.stop()
            return
        is_loop = self._phase == "loop"
        self._player.set_external_clock(is_loop and self._external_loop_clock)
        self._player.play(clip, loop=False)

    def _on_clip_finished(self) -> None:
        if self._paused:
            return
        if self._mode is None:
            self.stop()
            return
        if self._phase == "start":
            self._phase = "loop"
            self._play_current_phase()
            self.loop_entered.emit()
            return
        if self._phase == "loop":
            if self._loop_forever:
                self._play_next_loop()
                return
            self._loop_left -= 1
            if self._loop_left > 0:
                self._play_next_loop()
                return
            self._phase = "end"
            self._play_current_phase()
            return
        if self._phase == "end":
            on_finished = self._on_finished
            self.stop()
            self.finished.emit()
            if on_finished is not None:
                on_finished()

    def _play_next_loop(self) -> None:
        self._refresh_mode_for_next_loop()
        self._play_current_phase()

    def _refresh_mode_for_next_loop(self) -> None:
        if self._mode_factory is None:
            return
        try:
            mode = self._mode_factory()
        except KeyError:
            return
        if not mode.is_phased or mode.start is None or mode.end is None:
            return
        self._mode = mode
