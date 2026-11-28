"""贴墙藏起 / 安静模式插件（PluginHost v2）。"""

from __future__ import annotations

import json
import random
from collections.abc import Callable
from typing import Any

from PyQt6.QtCore import Qt, QTimer

from core.app_paths import config_path
from core.plugin_host.runtime import PRIORITY_QUIET_MODE

STATE_IDLE = "idle"
STATE_ENTERING = "entering"
STATE_HIDING_MAIN = "hiding_main"
STATE_HIDING_KNOCK = "hiding_knock"
STATE_DESCENDING = "descending"
STATE_EXITING = "exiting"

_CLAMP_EXIT_REASONS = frozenset({"state_unavailable", "disabled", "play_failed", "descend_to_bottom"})
_DESCEND_TICK_MS = 33
_DESCEND_MIN_DISTANCE_PX = 36


class SideHidePlugin:
    PLUGIN_API_VERSION = 2
    PLUGIN_NAME = "side_hide"
    MENU_TITLE = "贴墙藏起"

    def __init__(
        self,
        host,
        *,
        settings: dict[str, Any] | None = None,
        random_int: Callable[[int, int], int] = random.randint,
    ) -> None:
        self._host = host
        self._random_int = random_int
        cfg = settings if settings is not None else _load_settings()

        self._enabled = bool(cfg.get("enabled", True))
        self._edge_trigger_px = max(0, int(cfg.get("edge_trigger_px", 24)))
        self._snap_offset_left_ratio = float(cfg.get("snap_offset_left_ratio", -0.438))
        self._snap_offset_right_ratio = float(cfg.get("snap_offset_right_ratio", 0.439))
        self._climb_offset_left_ratio = float(cfg.get("climb_offset_left_ratio", -0.28))
        self._climb_offset_right_ratio = float(cfg.get("climb_offset_right_ratio", 0.28))
        self._drag_exit_distance_px = max(1, int(cfg.get("drag_exit_distance_px", 32)))
        self._enable_knock_on_click = bool(cfg.get("enable_knock_on_click", True))
        self._auto_descend_enabled = bool(cfg.get("auto_descend_enabled", True))
        max_ms = max(0, int(cfg.get("auto_descend_max_ms", 3600000)))
        self._auto_descend_max_ms = max_ms
        self._auto_descend_min_ms = min(max(0, int(cfg.get("auto_descend_min_ms", 1800000))), max_ms)
        self._descend_speed_px_per_sec = max(1.0, float(cfg.get("descend_speed_px_per_sec", 110)))

        self._state = STATE_IDLE
        self._side: str | None = None
        self._session_token = 0
        self._drag_out_origin_side: str | None = None
        self._drag_out_cleared_edge = False
        self._pending_descend = False
        self._descend_y: float | None = None

        self._auto_descend_timer = QTimer(host)
        self._auto_descend_timer.setSingleShot(True)
        self._auto_descend_timer.timeout.connect(self.descend_to_bottom)
        self._descend_move_timer = QTimer(host)
        self._descend_move_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._descend_move_timer.setInterval(_DESCEND_TICK_MS)
        self._descend_move_timer.timeout.connect(self._on_descend_tick)

        host.register_drag_finished_hook(self._on_drag_finished)
        host.drag_moved.connect(self._on_drag_moved)
        host.pet_state_changed.connect(self._on_pet_state_changed)
        host.return_preset_requested.connect(self._on_return_preset_position)
        host.window_resized.connect(self._on_window_resized)

    def menu_title(self) -> str:
        return self.MENU_TITLE

    def is_enabled(self) -> bool:
        return self._enabled

    def set_enabled(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if self._enabled == enabled:
            return
        self._enabled = enabled
        if not enabled:
            self._clear_descend()
            self._clear_drag_out_tracking()
            if self._state != STATE_IDLE:
                self._exit_hide(reason="disabled", immediate=True, resume_mode=True)

    def start(self) -> None:
        return

    def shutdown(self) -> None:
        self._enabled = False
        self._clear_descend()
        self._clear_drag_out_tracking()
        if self._state != STATE_IDLE:
            self._exit_hide(reason="shutdown", immediate=True, resume_mode=False)

    def state(self) -> str:
        return self._state

    def side(self) -> str | None:
        return self._side

    def descend_to_bottom(self) -> bool:
        if self._state == STATE_HIDING_MAIN:
            self._auto_descend_timer.stop()
            self._pending_descend = False
            self._exit_hide(reason="descend_to_bottom", immediate=False, resume_mode=True)
            return True
        if self._state == STATE_HIDING_KNOCK:
            self._auto_descend_timer.stop()
            self._pending_descend = True
            return True
        return False

    def _on_drag_moved(self) -> None:
        if self._drag_out_origin_side is None or self._drag_out_cleared_edge:
            return
        rect = self._host.window_rect()
        screen_rect, _ = self._host.screen_bounds()
        if self._distance_to_side(rect, screen_rect, self._drag_out_origin_side) > self._edge_trigger_px:
            self._drag_out_cleared_edge = True

    def _on_drag_finished(self) -> bool:
        origin_side = self._drag_out_origin_side
        cleared_edge = self._drag_out_cleared_edge
        self._clear_drag_out_tracking()

        if not self._enabled or self._state != STATE_IDLE:
            return False

        rect = self._host.window_rect()
        screen_rect, _ = self._host.screen_bounds()
        side = self._detect_edge_side(rect, screen_rect)

        if origin_side is not None and not cleared_edge and side == origin_side:
            # 同一拖出手势未离开原侧触发区即松手：不再回吸，若仍在屏外则 clamp 回屏幕内
            self._clamp_window_into_screen(rect, screen_rect)
            return False

        if side is None or not self._host.can_start_exclusive():
            return False

        main_action = self._action_for(side, "main")
        if not main_action or not self._host.is_action_available(main_action):
            return False

        if not self._host.try_begin_exclusive(
            self.PLUGIN_NAME,
            PRIORITY_QUIET_MODE,
            on_preempted=self._on_preempted,
            quiet=True,
        ):
            return False

        self._session_token += 1
        token = self._session_token
        self._side = side
        self._state = STATE_ENTERING
        self._clear_descend()
        # 摔落动画期间先接管指针屏蔽额外点击/拖入，等播完再吸附进贴墙
        self._host.set_pointer_override(
            self.PLUGIN_NAME,
            on_click=None,
            on_drag_start=None,
        )
        if not self._host.finish_active_user_interaction(
            self.PLUGIN_NAME,
            lambda: self._enter_hide_main(token),
        ):
            return self._enter_hide_main(token)
        return True

    def _enter_hide_main(self, token: int) -> bool:
        if token != self._session_token or self._state != STATE_ENTERING:
            return False
        if self._side not in ("left", "right"):
            self._exit_hide(reason="state_unavailable", immediate=True, resume_mode=True)
            return False
        main_action = self._action_for(self._side, "main")
        if not main_action or not self._host.is_action_available(main_action):
            self._exit_hide(reason="state_unavailable", immediate=True, resume_mode=True)
            return False

        rect = self._host.window_rect()
        screen_rect, available_rect = self._host.screen_bounds()
        snap_x, snap_y = self._compute_snap_position(self._side, rect, screen_rect, available_rect)
        self._host.move_window(snap_x, snap_y)

        self._state = STATE_HIDING_MAIN
        self._host.set_pointer_override(
            self.PLUGIN_NAME,
            on_click=self._on_hide_click,
            on_drag_start=self._on_hide_drag_start,
            drag_threshold_px=self._drag_exit_distance_px,
        )
        if not self._host.play_phased(self.PLUGIN_NAME, main_action, loop_forever=True):
            self._exit_hide(reason="play_failed", immediate=True, resume_mode=True)
            return False
        self._schedule_auto_descend()
        return True

    def _on_hide_click(self) -> None:
        if self._state != STATE_HIDING_MAIN or not self._enable_knock_on_click:
            return
        knock_action = self._action_for(self._side, "knock")
        if not knock_action or not self._host.is_action_available(knock_action):
            return

        token = self._session_token
        self._state = STATE_HIDING_KNOCK
        started = self._host.play_phased(
            self.PLUGIN_NAME,
            knock_action,
            loop_forever=False,
            loop_count=1,
            on_finished=lambda: self._on_knock_finished(token),
        )
        if started:
            self._schedule_auto_descend()
        else:
            self._state = STATE_HIDING_MAIN

    def _on_knock_finished(self, token: int) -> None:
        if token != self._session_token or self._state != STATE_HIDING_KNOCK:
            return
        if self._pending_descend:
            self._pending_descend = False
            if self._begin_descend(token):
                return
            self._complete_exit("descend_to_bottom", resume_mode=True, stop_playback=False)
            return

        main_action = self._action_for(self._side, "main")
        if not main_action or not self._host.is_action_available(main_action):
            self._exit_hide(reason="state_unavailable", immediate=True, resume_mode=True)
            return
        self._state = STATE_HIDING_MAIN
        if not self._host.play_phased(self.PLUGIN_NAME, main_action, loop_forever=True, skip_start=True):
            self._exit_hide(reason="play_failed", immediate=True, resume_mode=True)

    def _on_hide_drag_start(self) -> None:
        if self._state not in (STATE_HIDING_MAIN, STATE_HIDING_KNOCK, STATE_DESCENDING, STATE_EXITING):
            return
        self._drag_out_origin_side = self._side
        self._drag_out_cleared_edge = False
        # 拖出时交给窗口输入流无缝衔接 press_mode，避免先白播一帧 default 再切 raise
        self._exit_hide(reason="drag_out", immediate=True, resume_mode=False)

    def _on_return_preset_position(self) -> None:
        self._clear_drag_out_tracking()
        if self._state != STATE_IDLE:
            self._exit_hide(reason="return_preset", immediate=True, resume_mode=True)

    def _on_window_resized(self) -> None:
        if self._side not in ("left", "right"):
            return
        if self._state in (STATE_HIDING_MAIN, STATE_HIDING_KNOCK, STATE_EXITING):
            rect = self._host.window_rect()
            screen_rect, available_rect = self._host.screen_bounds()
            snap_x, snap_y = self._compute_snap_position(self._side, rect, screen_rect, available_rect)
            if (rect.x(), rect.y()) != (snap_x, snap_y):
                self._host.move_window(snap_x, snap_y)
            return
        if self._state == STATE_DESCENDING:
            rect = self._host.window_rect()
            screen_rect, available_rect = self._host.screen_bounds()
            climb_x = self._edge_x(self._side, rect, screen_rect, self._climb_ratio_for(self._side))
            bottom_y = self._bottom_y(rect, available_rect)
            current_y = self._descend_y if self._descend_y is not None else float(rect.top())
            if current_y >= bottom_y:
                self._descend_move_timer.stop()
                self._descend_y = float(bottom_y)
                self._host.move_window(climb_x, bottom_y)
                self._exit_hide(reason="descend_to_bottom", immediate=False, resume_mode=True)
                return
            target_y = max(available_rect.top(), min(round(current_y), bottom_y))
            self._descend_y = float(target_y)
            if (rect.x(), rect.y()) != (climb_x, target_y):
                self._host.move_window(climb_x, target_y)

    def _on_pet_state_changed(self, _pet_state: str) -> None:
        if self._state in (STATE_HIDING_MAIN, STATE_HIDING_KNOCK):
            main_action = self._action_for(self._side, "main")
            if not main_action or not self._host.is_action_available(main_action):
                self._exit_hide(reason="state_unavailable", immediate=False, resume_mode=True)
                return
            if self._state == STATE_HIDING_MAIN:
                self._host.refresh_phased_state(self.PLUGIN_NAME)
            return
        if self._state == STATE_DESCENDING:
            climb_action = self._climb_action_for(self._side)
            if not climb_action or not self._host.is_action_available(climb_action):
                self._exit_hide(reason="state_unavailable", immediate=True, resume_mode=True)
                return
            if (
                self._host.refresh_phased_state(self.PLUGIN_NAME)
                and not self._descend_move_timer.isActive()
            ):
                self._start_descend_motion(self._session_token)

    def _on_preempted(self) -> None:
        self._session_token += 1
        self._state = STATE_IDLE
        self._side = None
        self._clear_drag_out_tracking()
        self._clear_descend()
        self._clamp_window_into_screen()

    def _schedule_auto_descend(self) -> None:
        self._auto_descend_timer.stop()
        if not self._auto_descend_enabled or self._auto_descend_max_ms <= 0:
            return
        if self._state not in (STATE_HIDING_MAIN, STATE_HIDING_KNOCK):
            return
        delay = self._random_int(self._auto_descend_min_ms, self._auto_descend_max_ms)
        self._auto_descend_timer.start(max(0, int(delay)))

    def _begin_descend(self, token: int) -> bool:
        if token != self._session_token or self._side not in ("left", "right"):
            return False
        climb_action = self._climb_action_for(self._side)
        if not climb_action or not self._host.is_action_available(climb_action):
            return False
        rect = self._host.window_rect()
        screen_rect, available_rect = self._host.screen_bounds()
        bottom_y = self._bottom_y(rect, available_rect)
        if bottom_y - rect.top() < _DESCEND_MIN_DISTANCE_PX:
            return False

        self._clear_descend()
        self._state = STATE_DESCENDING
        self._descend_y = float(rect.top())
        self._host.set_pointer_override(
            self.PLUGIN_NAME,
            on_click=None,
            on_drag_start=self._on_hide_drag_start,
            drag_threshold_px=self._drag_exit_distance_px,
        )
        climb_x = self._edge_x(self._side, rect, screen_rect, self._climb_ratio_for(self._side))
        if climb_x != rect.left():
            self._host.move_window(climb_x, rect.top())

        if not self._host.play_phased(
            self.PLUGIN_NAME,
            climb_action,
            loop_forever=True,
            on_loop_entered=lambda: self._start_descend_motion(token),
        ):
            self._clear_descend()
            self._state = STATE_HIDING_MAIN
            self._host.set_pointer_override(
                self.PLUGIN_NAME,
                on_click=self._on_hide_click,
                on_drag_start=self._on_hide_drag_start,
                drag_threshold_px=self._drag_exit_distance_px,
            )
            return False
        return True

    def _start_descend_motion(self, token: int) -> None:
        if token != self._session_token or self._state != STATE_DESCENDING:
            return
        if self._descend_y is None:
            self._descend_y = float(self._host.window_rect().top())
        if not self._descend_move_timer.isActive():
            self._descend_move_timer.start()

    def _on_descend_tick(self) -> None:
        if self._state != STATE_DESCENDING or self._side not in ("left", "right"):
            self._descend_move_timer.stop()
            return
        rect = self._host.window_rect()
        screen_rect, available_rect = self._host.screen_bounds()
        climb_x = self._edge_x(self._side, rect, screen_rect, self._climb_ratio_for(self._side))
        bottom_y = self._bottom_y(rect, available_rect)
        current_y = self._descend_y if self._descend_y is not None else float(rect.top())
        next_y = current_y + self._descend_speed_px_per_sec * (_DESCEND_TICK_MS / 1000.0)
        if next_y >= bottom_y:
            self._descend_move_timer.stop()
            self._descend_y = float(bottom_y)
            self._host.move_window(climb_x, bottom_y)
            self._exit_hide(reason="descend_to_bottom", immediate=False, resume_mode=True)
            return
        self._descend_y = next_y
        target_y = round(next_y)
        if (rect.x(), rect.y()) != (climb_x, target_y):
            self._host.move_window(climb_x, target_y)

    def _exit_hide(self, reason: str, *, immediate: bool = False, resume_mode: bool = True) -> None:
        if self._state == STATE_IDLE:
            return
        if not immediate:
            if reason == "descend_to_bottom" and self._state == STATE_HIDING_MAIN:
                if self._begin_descend(self._session_token):
                    return
            if self._state == STATE_EXITING:
                return
            self._clear_descend()
            self._state = STATE_EXITING
            # 收尾播 end 期间保留拖出即刻退出的接管能力，仅屏蔽轻点 knock
            self._host.set_pointer_override(
                self.PLUGIN_NAME,
                on_click=None,
                on_drag_start=self._on_hide_drag_start,
                drag_threshold_px=self._drag_exit_distance_px,
            )
            token = self._session_token
            if self._host.finish_phased(
                self.PLUGIN_NAME,
                on_finished=lambda: self._on_exit_finished(token, reason=reason, resume_mode=resume_mode),
            ):
                return

        self._session_token += 1
        self._complete_exit(reason, resume_mode=resume_mode, stop_playback=True)

    def _on_exit_finished(self, token: int, *, reason: str, resume_mode: bool) -> None:
        if token != self._session_token or self._state != STATE_EXITING:
            return
        self._complete_exit(reason, resume_mode=resume_mode, stop_playback=False)

    def _complete_exit(self, reason: str, *, resume_mode: bool, stop_playback: bool) -> None:
        self._clear_descend()
        self._state = STATE_IDLE
        self._side = None
        self._host.clear_pointer_override(self.PLUGIN_NAME)
        if stop_playback:
            self._host.stop_playback(self.PLUGIN_NAME)
        if reason in _CLAMP_EXIT_REASONS:
            self._clamp_window_into_screen(clamp_y=True)
        self._host.end_exclusive(self.PLUGIN_NAME, resume_mode=resume_mode)

    def _clear_descend(self) -> None:
        self._auto_descend_timer.stop()
        self._descend_move_timer.stop()
        self._pending_descend = False
        self._descend_y = None

    def _clear_drag_out_tracking(self) -> None:
        self._drag_out_origin_side = None
        self._drag_out_cleared_edge = False

    def _distance_to_side(self, rect, screen_rect, side: str) -> int:
        if side == "left":
            return rect.left() - screen_rect.left()
        return (screen_rect.x() + screen_rect.width()) - (rect.x() + rect.width())

    def _detect_edge_side(self, rect, screen_rect) -> str | None:
        left_dist = self._distance_to_side(rect, screen_rect, "left")
        right_dist = self._distance_to_side(rect, screen_rect, "right")
        near_left = left_dist <= self._edge_trigger_px
        near_right = right_dist <= self._edge_trigger_px
        if near_left and near_right:
            return "left" if left_dist <= right_dist else "right"
        return "left" if near_left else ("right" if near_right else None)

    def _edge_x(self, side: str, rect, screen_rect, ratio: float) -> int:
        offset_px = round(rect.width() * ratio)
        if side == "left":
            return screen_rect.left() + offset_px
        return screen_rect.x() + screen_rect.width() - rect.width() + offset_px

    def _bottom_y(self, rect, available_rect) -> int:
        return max(available_rect.top(), available_rect.y() + available_rect.height() - rect.height())

    def _compute_snap_position(self, side: str, rect, screen_rect, available_rect) -> tuple[int, int]:
        ratio = self._snap_offset_left_ratio if side == "left" else self._snap_offset_right_ratio
        snap_x = self._edge_x(side, rect, screen_rect, ratio)
        min_y = available_rect.top()
        max_y = self._bottom_y(rect, available_rect)
        return snap_x, max(min_y, min(rect.top(), max_y))

    def _clamp_window_into_screen(
        self,
        rect=None,
        screen_rect=None,
        available_rect=None,
        *,
        clamp_y: bool = False,
    ) -> None:
        if rect is None:
            rect = self._host.window_rect()
        if screen_rect is None or (clamp_y and available_rect is None):
            s_rect, a_rect = self._host.screen_bounds()
            screen_rect = screen_rect or s_rect
            available_rect = available_rect or a_rect
        min_x = screen_rect.left()
        max_x = max(min_x, screen_rect.x() + screen_rect.width() - rect.width())
        clamped_x = max(min_x, min(rect.left(), max_x))
        clamped_y = rect.top()
        if clamp_y:
            min_y = available_rect.top()
            max_y = self._bottom_y(rect, available_rect)
            clamped_y = max(min_y, min(rect.top(), max_y))
        if (clamped_x, clamped_y) != (rect.left(), rect.top()):
            self._host.move_window(clamped_x, clamped_y)

    def _climb_ratio_for(self, side: str) -> float:
        return self._climb_offset_left_ratio if side == "left" else self._climb_offset_right_ratio

    def _action_for(self, side: str | None, kind: str) -> str | None:
        return f"side_hide_{side}_{kind}" if side in ("left", "right") else None

    def _climb_action_for(self, side: str | None) -> str | None:
        return f"climb_{side}" if side in ("left", "right") else None


def _load_settings() -> dict[str, Any]:
    return json.loads(config_path("plugin_config/side_hide.json").read_text(encoding="utf-8"))


__all__ = [
    "STATE_DESCENDING",
    "STATE_ENTERING",
    "STATE_EXITING",
    "STATE_HIDING_KNOCK",
    "STATE_HIDING_MAIN",
    "STATE_IDLE",
    "SideHidePlugin",
]
