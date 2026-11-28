"""贴墙藏起 / 安静模式插件（PluginHost v2）。"""

from __future__ import annotations

import json
from typing import Any

from core.app_paths import config_path
from core.plugin_host.runtime import PRIORITY_QUIET_MODE

STATE_IDLE = "idle"
STATE_HIDING_MAIN = "hiding_main"
STATE_HIDING_KNOCK = "hiding_knock"
STATE_EXITING = "exiting"

_CLAMP_EXIT_REASONS = frozenset({"state_unavailable", "disabled", "play_failed"})


class SideHidePlugin:
    PLUGIN_API_VERSION = 2
    PLUGIN_NAME = "side_hide"
    MENU_TITLE = "贴墙藏起"

    def __init__(self, host, *, settings: dict[str, Any] | None = None) -> None:
        self._host = host
        cfg = settings if settings is not None else _load_settings()

        self._enabled = bool(cfg.get("enabled", True))
        self._edge_trigger_px = max(0, int(cfg.get("edge_trigger_px", 24)))
        self._snap_offset_left_ratio = float(cfg.get("snap_offset_left_ratio", -0.438))
        self._snap_offset_right_ratio = float(cfg.get("snap_offset_right_ratio", 0.439))
        self._drag_exit_distance_px = max(1, int(cfg.get("drag_exit_distance_px", 32)))
        self._enable_knock_on_click = bool(cfg.get("enable_knock_on_click", True))

        self._state = STATE_IDLE
        self._side: str | None = None
        self._session_token = 0
        self._drag_out_origin_side: str | None = None
        self._drag_out_cleared_edge = False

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
            self._clear_drag_out_tracking()
            if self._state != STATE_IDLE:
                self._exit_hide(reason="disabled", immediate=True, resume_mode=True)

    def start(self) -> None:
        return

    def shutdown(self) -> None:
        self._enabled = False
        self._clear_drag_out_tracking()
        if self._state != STATE_IDLE:
            self._exit_hide(reason="shutdown", immediate=True, resume_mode=False)

    def state(self) -> str:
        return self._state

    def side(self) -> str | None:
        return self._side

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
        screen_rect, available_rect = self._host.screen_bounds()
        side = self._detect_edge_side(rect, screen_rect)

        if origin_side is not None and not cleared_edge and side == origin_side:
            # 同一拖出手势未离开原侧触发区即松手：不再回吸，若仍在屏外则 clamp 回屏幕内
            self._clamp_window_into_screen_x(rect, screen_rect)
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

        self._host.cancel_active_user_interaction()
        snap_x, snap_y = self._compute_snap_position(side, rect, screen_rect, available_rect)
        self._host.move_window(snap_x, snap_y)

        self._session_token += 1
        self._side = side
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
        if not started:
            self._state = STATE_HIDING_MAIN

    def _on_knock_finished(self, token: int) -> None:
        if token != self._session_token or self._state != STATE_HIDING_KNOCK:
            return
        main_action = self._action_for(self._side, "main")
        if not main_action or not self._host.is_action_available(main_action):
            self._exit_hide(reason="state_unavailable", immediate=True, resume_mode=True)
            return
        self._state = STATE_HIDING_MAIN
        if not self._host.play_phased(self.PLUGIN_NAME, main_action, loop_forever=True):
            self._exit_hide(reason="play_failed", immediate=True, resume_mode=True)

    def _on_hide_drag_start(self) -> None:
        if self._state not in (STATE_HIDING_MAIN, STATE_HIDING_KNOCK, STATE_EXITING):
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
        if self._state not in (STATE_HIDING_MAIN, STATE_HIDING_KNOCK, STATE_EXITING):
            return
        if self._side not in ("left", "right"):
            return
        rect = self._host.window_rect()
        screen_rect, available_rect = self._host.screen_bounds()
        snap_x, snap_y = self._compute_snap_position(self._side, rect, screen_rect, available_rect)
        if (rect.x(), rect.y()) != (snap_x, snap_y):
            self._host.move_window(snap_x, snap_y)

    def _on_pet_state_changed(self, _pet_state: str) -> None:
        if self._state not in (STATE_HIDING_MAIN, STATE_HIDING_KNOCK):
            return
        main_action = self._action_for(self._side, "main")
        if not main_action or not self._host.is_action_available(main_action):
            self._exit_hide(reason="state_unavailable", immediate=False, resume_mode=True)
            return
        if self._state == STATE_HIDING_MAIN:
            self._host.refresh_phased_state(self.PLUGIN_NAME)

    def _on_preempted(self) -> None:
        self._session_token += 1
        self._state = STATE_IDLE
        self._side = None
        self._clear_drag_out_tracking()
        self._clamp_window_into_screen_x()

    def _exit_hide(self, reason: str, *, immediate: bool = False, resume_mode: bool = True) -> None:
        if self._state == STATE_IDLE:
            return
        if not immediate:
            if self._state == STATE_EXITING:
                return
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
        self._state = STATE_IDLE
        self._side = None
        self._host.clear_pointer_override(self.PLUGIN_NAME)
        if stop_playback:
            self._host.stop_playback(self.PLUGIN_NAME)
        if reason in _CLAMP_EXIT_REASONS:
            self._clamp_window_into_screen_x()
        self._host.end_exclusive(self.PLUGIN_NAME, resume_mode=resume_mode)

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

    def _compute_snap_position(self, side: str, rect, screen_rect, available_rect) -> tuple[int, int]:
        if side == "left":
            snap_x = screen_rect.left() + round(rect.width() * self._snap_offset_left_ratio)
        else:
            snap_x = (
                screen_rect.x()
                + screen_rect.width()
                - rect.width()
                + round(rect.width() * self._snap_offset_right_ratio)
            )
        min_y = available_rect.top()
        max_y = max(min_y, available_rect.y() + available_rect.height() - rect.height())
        return snap_x, max(min_y, min(rect.top(), max_y))

    def _clamp_window_into_screen_x(self, rect=None, screen_rect=None) -> None:
        if rect is None:
            rect = self._host.window_rect()
        if screen_rect is None:
            screen_rect, _ = self._host.screen_bounds()
        min_x = screen_rect.left()
        max_x = max(min_x, screen_rect.x() + screen_rect.width() - rect.width())
        clamped_x = max(min_x, min(rect.left(), max_x))
        if clamped_x != rect.left():
            self._host.move_window(clamped_x, rect.top())

    def _action_for(self, side: str | None, kind: str) -> str | None:
        return f"side_hide_{side}_{kind}" if side in ("left", "right") else None


def _load_settings() -> dict[str, Any]:
    return json.loads(config_path("plugin_config/side_hide.json").read_text(encoding="utf-8"))


__all__ = [
    "STATE_EXITING",
    "STATE_HIDING_KNOCK",
    "STATE_HIDING_MAIN",
    "STATE_IDLE",
    "SideHidePlugin",
]
