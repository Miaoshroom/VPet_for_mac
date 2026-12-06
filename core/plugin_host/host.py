"""插件宿主 v2 门面（PluginHost）"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import math
from typing import TYPE_CHECKING, Any

from PyQt6.QtCore import QObject, QRect, pyqtSignal
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import QApplication

from core.playback.catalog import AnimationCatalog
from core.playback.clip import Mode
from core.playback.phased_player_general import PhasedSequencePlayer
from core.plugin_host.runtime import PluginRuntime

if TYPE_CHECKING:
    from core.animation import PetAnimationDirector


def _call_bool(obj: Any, attr: str) -> bool:
    fn = getattr(obj, attr, None)
    return callable(fn) and bool(fn())


@dataclass(frozen=True)
class PointerOverride:
    owner: str
    on_click: Callable[[], None] | None = None
    on_drag_start: Callable[[], None] | None = None
    drag_threshold_px: int | None = None


class PluginHost(QObject):
    """v2 插件唯一宿主门面：托管独占控制权、分段动画、窗口几何与通用输入钩子。"""

    pet_state_changed = pyqtSignal(str)
    interaction_finished = pyqtSignal()
    return_preset_requested = pyqtSignal()
    window_resized = pyqtSignal()
    drag_moved = pyqtSignal()

    def __init__(
        self,
        *,
        app: QObject | None,
        window: Any,
        director: PetAnimationDirector | Any,
        animation_catalog: AnimationCatalog,
        default_mode: str,
        plugin_runtime: PluginRuntime,
        mode_autoswitch: Any = None,
        single_player: Any = None,
        auto_move: Any = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent or app)
        self._window = window
        self._director = director
        self._animation_catalog = animation_catalog
        self._default_mode = default_mode
        self._plugin_runtime = plugin_runtime
        self._mode_autoswitch = mode_autoswitch
        self._single_player = single_player
        self._auto_move = auto_move

        self._phased_player = PhasedSequencePlayer(self)
        self._phased_player.frame_changed.connect(self._window.set_pixmap)
        self._phased_player.loop_entered.connect(self._on_phased_loop_entered)
        self._visual_override_owner: str | None = None
        self._playback_owner: str | None = None
        self._playback_action_id: str | None = None
        self._playback_on_finished: Callable[[], None] | None = None
        self._playback_on_loop_entered: tuple[int, Callable[[], None]] | None = None
        self._playback_token = 0
        self._single_owner: str | None = None
        self._glow_owner: str | None = None
        self._interaction_paused_owner: str | None = None
        self._fallback_mode: str = default_mode
        self._drag_finished_hooks: list[Callable[[], bool]] = []
        self._pointer_override: PointerOverride | None = None
        self._pending_interaction_owner: str | None = None
        self._pending_interaction_on_finished: Callable[[], None] | None = None

        if hasattr(self._director, "pet_state_changed"):
            self._director.pet_state_changed.connect(self.pet_state_changed.emit)
        if hasattr(self._director, "interaction_finished"):
            self._director.interaction_finished.connect(self._on_director_interaction_finished)

    def can_start_exclusive(self) -> bool:
        if _call_bool(self._window, "automated_action_active"):
            return False
        if self._single_player is not None and self._single_player.blocks_interaction():
            return False
        return True

    def try_begin_exclusive(
        self,
        owner: str,
        priority: int,
        *,
        on_preempted: Callable[[], None] | None = None,
        quiet: bool = False,
    ) -> bool:
        previous_owner = self._plugin_runtime.action_owner()

        def _handle_preempted() -> None:
            self._cleanup_owner_resources(owner)
            if on_preempted is not None:
                on_preempted()

        if not self._plugin_runtime.try_begin_action(
            owner,
            priority,
            on_preempted=_handle_preempted,
            quiet=quiet,
        ):
            return False

        if previous_owner is None:
            self._fallback_mode = self._director.current_mode_name() or self._default_mode

        if self._mode_autoswitch is not None:
            self._mode_autoswitch.stop()
        if self._auto_move is not None:
            self._auto_move.interrupt()
        return True

    def end_exclusive(self, owner: str, *, resume_mode: bool = True) -> None:
        is_owner = self._plugin_runtime.action_owner() == owner
        self._cleanup_owner_resources(owner)
        if not is_owner:
            return
        self._plugin_runtime.end_action(owner)
        if resume_mode:
            self.resume_after_exclusive_release()

    def resume_after_exclusive_release(self) -> None:
        if self._plugin_runtime.action_active():
            return
        self._resume_director_mode()
        self.resume_autoswitch()
        on_idle = getattr(self._window, "on_playback_idle", None)
        if callable(on_idle):
            on_idle()

    def resume_autoswitch(self) -> None:
        if self._plugin_runtime.action_active():
            return
        if self._mode_autoswitch is not None:
            self._mode_autoswitch.start()

    def allows_background_state_sync(self) -> bool:
        return self._plugin_runtime.quiet_active()

    def pet_state(self) -> str:
        return self._director.pet_state()

    def is_interaction_active(self, owner: str | None = None) -> bool:
        if self._interaction_paused_owner is not None:
            return True
        if self._director_interaction_active():
            return True
        return self._single_player_busy(exclude_owner=owner)

    def is_action_available(self, action_id: str) -> bool:
        return self._animation_catalog.is_mode_available(
            action_id,
            self.pet_state(),
            action_type="phased",
        )

    def is_single_available(self, action_id: str) -> bool:
        if self._single_player is None:
            return False
        return self._animation_catalog.is_single_available(action_id, self.pet_state())

    def play_single(
        self,
        owner: str,
        action_id: str,
        *,
        on_finished: Callable[[], None] | None = None,
        external_clock: bool = False,
    ) -> bool:
        if self._plugin_runtime.action_owner() != owner or self._single_player is None:
            return False
        if self._single_owner != owner and self._single_player_busy():
            return False
        try:
            clip = self._animation_catalog.single_for(action_id, self.pet_state())
        except KeyError:
            return False

        self._playback_token += 1
        token = self._playback_token
        self._phased_player.stop()
        self._clear_playback_state()
        if self._single_owner == owner:
            self._single_owner = None
            self._single_player.stop()
        if self._interaction_paused_owner == owner:
            self._interaction_paused_owner = None
        if self._visual_override_owner == owner:
            self._release_visual_override()

        self._single_owner = owner

        def _handle_single_finished() -> None:
            if token != self._playback_token:
                return
            if self._single_owner == owner:
                self._single_owner = None
            if on_finished is not None:
                on_finished()

        started = self._single_player.play(
            clip,
            on_finished=_handle_single_finished,
            resume=False,
            interruptible=True,
            external_clock=external_clock,
        )
        if not started:
            if self._single_owner == owner:
                self._single_owner = None
            return False
        return True

    def play_phased(
        self,
        owner: str,
        action_id: str,
        *,
        loop_forever: bool = True,
        loop_count: int = 1,
        skip_start: bool = False,
        on_finished: Callable[[], None] | None = None,
        on_loop_entered: Callable[[], None] | None = None,
        external_loop_clock: bool = False,
    ) -> bool:
        if self._plugin_runtime.action_owner() != owner:
            return False
        mode = self._resolve_phased_mode(action_id)
        if mode is None:
            return False

        self._phased_player.stop()
        if self._single_owner == owner:
            self._single_owner = None
            if self._single_player is not None:
                self._single_player.stop()
        if self._interaction_paused_owner == owner:
            self._interaction_paused_owner = None
        self._acquire_visual_override(owner)
        self._director.stop()

        self._playback_token += 1
        token = self._playback_token
        self._playback_owner = owner
        self._playback_action_id = action_id
        self._playback_on_finished = on_finished
        self._playback_on_loop_entered = (
            (token, on_loop_entered) if on_loop_entered is not None and not skip_start else None
        )

        def _handle_finished() -> None:
            if token != self._playback_token:
                return
            callback = self._playback_on_finished
            self._clear_playback_state()
            if callback is not None:
                callback()

        factory = self._mode_factory(action_id)
        if loop_forever:
            started = self._phased_player.play_forever(
                mode,
                _handle_finished,
                mode_factory=factory,
                skip_start=skip_start,
                external_loop_clock=external_loop_clock,
            )
        else:
            started = self._phased_player.play(
                mode,
                loop_count=loop_count,
                on_finished=_handle_finished,
                mode_factory=factory,
                skip_start=skip_start,
                external_loop_clock=external_loop_clock,
            )

        if not started:
            self._clear_playback_state()
            if self._visual_override_owner == owner:
                self._release_visual_override()
            return False
        return True

    def finish_phased(self, owner: str, *, on_finished: Callable[[], None] | None = None) -> bool:
        if self._playback_owner != owner or not self._phased_player.is_active():
            return False
        self._playback_on_loop_entered = None
        if on_finished is not None:
            self._playback_on_finished = on_finished
        return self._phased_player.finish()

    def refresh_phased_state(self, owner: str) -> bool:
        if (
            self._playback_owner != owner
            or self._playback_action_id is None
            or not self._phased_player.is_active()
        ):
            return False
        mode = self._resolve_phased_mode(self._playback_action_id)
        if mode is None:
            return False
        self._playback_on_loop_entered = None
        return self._phased_player.switch_to_loop(
            mode,
            mode_factory=self._mode_factory(self._playback_action_id),
        )

    def playback_loop_progress(self, owner: str) -> tuple[int, int] | None:
        if self._playback_owner == owner and self._phased_player.is_active():
            return self._phased_player.loop_progress()
        if self._is_owned_single_active(owner):
            getter = getattr(self._single_player, "progress", None)
            if callable(getter):
                return getter()
        return None

    def sync_playback_elapsed_ms(self, owner: str, elapsed_ms: float) -> bool:
        if self._playback_owner == owner and self._phased_player.is_active():
            return self._phased_player.sync_loop_elapsed_ms(elapsed_ms)
        if self._is_owned_single_active(owner):
            syncer = getattr(self._single_player, "sync_elapsed_ms", None)
            if callable(syncer):
                return bool(syncer(elapsed_ms))
        return False

    def set_pet_glow(
        self,
        owner: str,
        color: QColor | None,
        blur_radius: float = 0.0,
    ) -> bool:
        if isinstance(blur_radius, bool) or not math.isfinite(blur_radius):
            return False
        if color is None or not color.isValid() or color.alpha() <= 0 or blur_radius <= 0.0:
            return self._clear_pet_glow(owner)
        if (
            self._plugin_runtime.action_owner() != owner
            or self._interaction_paused_owner == owner
        ):
            return False
        self._glow_owner = owner
        self._apply_pet_glow(color, float(blur_radius))
        return True

    def pause_for_interaction(self) -> None:
        if self._plugin_runtime.quiet_active() or self._interaction_paused_owner is not None:
            return
        if self._single_owner is not None and _call_bool(self._single_player, "is_active"):
            if self._single_player.pause():
                self._interaction_paused_owner = self._single_owner
        elif self._playback_owner is not None and self._phased_player.is_active():
            if self._phased_player.pause():
                self._interaction_paused_owner = self._playback_owner
                if self._visual_override_owner == self._playback_owner:
                    self._release_visual_override()
        self._clear_pet_glow(self._interaction_paused_owner)

    def resume_after_interaction(self) -> None:
        if self._director_interaction_active():
            return
        if self._single_player_busy(exclude_owner=self._interaction_paused_owner):
            return
        self._resume_paused_owner()
        self.interaction_finished.emit()

    def stop_playback(self, owner: str) -> None:
        if (
            self._playback_owner != owner
            and self._single_owner != owner
            and self._interaction_paused_owner != owner
            and self._plugin_runtime.action_owner() != owner
            and self._visual_override_owner != owner
        ):
            return
        self._playback_token += 1
        if self._playback_owner == owner or self._plugin_runtime.action_owner() == owner:
            self._playback_on_loop_entered = None
            self._phased_player.stop()
        if self._playback_owner == owner:
            self._clear_playback_state()
        if self._single_owner == owner:
            self._single_owner = None
            if self._single_player is not None:
                self._single_player.stop()
        if self._interaction_paused_owner == owner:
            self._interaction_paused_owner = None
        if self._visual_override_owner == owner:
            self._release_visual_override()

    def window_rect(self) -> QRect:
        return QRect(self._window.geometry())

    def screen_bounds(self) -> tuple[QRect, QRect]:
        screen = self._window.screen() or QApplication.primaryScreen()
        if screen is None:
            rect = self.window_rect()
            return (rect, rect)
        return (QRect(screen.geometry()), QRect(screen.availableGeometry()))

    def move_window(self, x: int, y: int) -> None:
        self._window.move(int(x), int(y))
        for attr in ("_reposition_status_panel", "reposition_chat_window"):
            fn = getattr(self._window, attr, None)
            if callable(fn):
                fn()

    def cancel_active_user_interaction(self) -> None:
        self._director.stop_active_interaction(resume=False)

    def finish_active_user_interaction(
        self,
        owner: str,
        on_finished: Callable[[], None],
    ) -> bool:
        if self._plugin_runtime.action_owner() != owner:
            return False
        if (
            not self._director_interaction_active()
            or not hasattr(self._director, "interaction_finished")
        ):
            return False
        self._pending_interaction_owner = owner
        self._pending_interaction_on_finished = on_finished
        self._director.end_interaction()
        return True

    def register_drag_finished_hook(self, callback: Callable[[], bool]) -> None:
        if callback not in self._drag_finished_hooks:
            self._drag_finished_hooks.append(callback)

    def notify_drag_finished(self) -> bool:
        return any(callback() for callback in tuple(self._drag_finished_hooks))

    def notify_plugin_state_changed(self) -> None:
        sync = getattr(self._window, "_sync_custom_panel", None)
        if callable(sync):
            sync()

    def set_pointer_override(
        self,
        owner: str,
        *,
        on_click: Callable[[], None] | None = None,
        on_drag_start: Callable[[], None] | None = None,
        drag_threshold_px: int | None = None,
    ) -> None:
        self._pointer_override = PointerOverride(
            owner=owner,
            on_click=on_click,
            on_drag_start=on_drag_start,
            drag_threshold_px=drag_threshold_px,
        )

    def clear_pointer_override(self, owner: str) -> None:
        if self._pointer_override is not None and self._pointer_override.owner == owner:
            self._pointer_override = None

    def has_pointer_override(self) -> bool:
        return self._pointer_override is not None

    def pointer_override_drag_threshold(self, default_px: int) -> int:
        override = self._pointer_override
        if override is not None and override.drag_threshold_px is not None:
            return max(1, int(override.drag_threshold_px))
        return max(1, int(default_px))

    def handle_pointer_override_click(self) -> bool:
        override = self._pointer_override
        if override is None:
            return False
        if override.on_click is not None:
            override.on_click()
        return True

    def handle_pointer_override_drag_start(self) -> bool:
        override = self._pointer_override
        if override is None:
            return False
        if override.on_drag_start is not None:
            override.on_drag_start()
        return True

    def _clear_playback_state(self) -> None:
        self._playback_owner = None
        self._playback_action_id = None
        self._playback_on_finished = None
        self._playback_on_loop_entered = None

    def _on_phased_loop_entered(self) -> None:
        entry = self._playback_on_loop_entered
        self._playback_on_loop_entered = None
        if entry is not None and entry[0] == self._playback_token:
            entry[1]()

    def _on_director_interaction_finished(self) -> None:
        owner = self._pending_interaction_owner
        callback = self._pending_interaction_on_finished
        self._pending_interaction_owner = None
        self._pending_interaction_on_finished = None
        if owner is not None and self._plugin_runtime.action_owner() == owner and callback is not None:
            callback()
        if self._interaction_paused_owner is not None and not self._single_player_busy(
            exclude_owner=self._interaction_paused_owner
        ):
            self._resume_paused_owner()
        self.interaction_finished.emit()

    def _resume_paused_owner(self) -> None:
        owner = self._interaction_paused_owner
        self._interaction_paused_owner = None
        if owner is None:
            return
        if self._plugin_runtime.action_owner() != owner or self._plugin_runtime.quiet_active():
            return
        if self._single_owner == owner and self._single_player is not None:
            if _call_bool(self._single_player, "is_paused"):
                self._single_player.resume()
            return
        if self._playback_owner == owner and self._phased_player.is_paused():
            self._acquire_visual_override(owner)
            self._director.stop()
            self._phased_player.resume()

    def _director_interaction_active(self) -> bool:
        return _call_bool(self._director, "is_interaction_active")

    def _is_owned_single_active(self, owner: str) -> bool:
        return (
            self._single_owner == owner
            and self._interaction_paused_owner != owner
            and not _call_bool(self._single_player, "is_paused")
            and _call_bool(self._single_player, "is_active")
        )

    def _single_player_busy(self, *, exclude_owner: str | None = None) -> bool:
        if self._single_player is None:
            return False
        if exclude_owner is not None and self._single_owner == exclude_owner:
            return False
        return _call_bool(self._single_player, "is_active") or _call_bool(
            self._single_player, "is_paused"
        )

    def _cleanup_owner_resources(self, owner: str) -> None:
        if self._pending_interaction_owner == owner:
            self._pending_interaction_owner = None
            self._pending_interaction_on_finished = None
            self.cancel_active_user_interaction()
        self.clear_pointer_override(owner)
        self._clear_pet_glow(owner)
        if (
            self._playback_owner == owner
            or self._single_owner == owner
            or self._interaction_paused_owner == owner
        ):
            self.stop_playback(owner)
        if self._visual_override_owner == owner:
            self._release_visual_override()

    def _clear_pet_glow(self, owner: str | None) -> bool:
        if owner is None or self._glow_owner != owner:
            return False
        self._glow_owner = None
        self._apply_pet_glow(None, 0.0)
        return True

    def _apply_pet_glow(self, color: QColor | None, blur_radius: float) -> None:
        setter = getattr(self._window, "set_pet_glow", None)
        if callable(setter):
            setter(color, blur_radius)

    def _acquire_visual_override(self, owner: str) -> None:
        if self._visual_override_owner is not None:
            self._visual_override_owner = owner
            return
        self._director.begin_visual_override()
        self._visual_override_owner = owner

    def _release_visual_override(self) -> None:
        if self._visual_override_owner is None:
            return
        self._visual_override_owner = None
        self._director.end_visual_override()

    def _resume_director_mode(self) -> None:
        if self._director_interaction_active():
            return
        for mode_id in (self._fallback_mode, self._default_mode):
            if mode_id and self._director.is_mode_available(mode_id):
                self._director.resume_mode(mode_id)
                return
        self._director.start_default_mode()

    def _resolve_phased_mode(self, action_id: str) -> Mode | None:
        try:
            mode = self._animation_catalog.mode_for(action_id, self.pet_state())
        except KeyError:
            return None
        if not mode.is_phased or mode.start is None or mode.end is None:
            return None
        return mode

    def _mode_factory(self, action_id: str) -> Callable[[], Mode]:
        def factory() -> Mode:
            mode = self._resolve_phased_mode(action_id)
            if mode is None:
                raise KeyError(action_id)
            return mode

        return factory


__all__ = ["PluginHost", "PointerOverride"]
