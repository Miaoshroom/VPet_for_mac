"""负责选择移动动作并移动窗口"""

from __future__ import annotations

import json
import math
import random
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from PyQt6.QtCore import QObject, QRect, Qt, QTimer
from PyQt6.QtWidgets import QApplication

from core.animation import Mode, PetAnimationDirector
from core.app_paths import config_path

DEFAULT_WALL_RETURN_MIN_PX = 30
DEFAULT_WALL_RETURN_MAX_PX = 80


@dataclass(frozen=True)
class MoveRule:
    mode: str
    type: str
    speed_px_per_sec: float


@dataclass(frozen=True)
class Boundary:
    left: int
    right: int
    top: int
    bottom: int


class StartStop(Protocol):
    def start(self) -> None: ...
    def stop(self) -> None: ...


class SingleSwitch(Protocol):
    def start(self) -> None: ...
    def stop(self) -> None: ...
    def is_active(self) -> bool: ...


class AutoMoveController(QObject):
    def __init__(
        self,
        parent: QObject,
        director: PetAnimationDirector,
        window,
        action_blocked: Callable[[], bool],
        single_autoswitch: SingleSwitch,
        mode_autoswitch: StartStop | None = None,
        single_active: Callable[[], bool] | None = None,
        schedule_once: Callable[[int, Callable[[], None]], None] | None = None,
    ) -> None:
        super().__init__(parent)
        settings = _load_settings()
        self._director = director
        self._window = window
        self._action_blocked = action_blocked
        self._single_autoswitch = single_autoswitch
        self._mode_autoswitch = mode_autoswitch
        self._single_active = single_active or (lambda: False)
        self._schedule_once = schedule_once or QTimer.singleShot
        self._enabled = bool(settings["enabled_default"])
        self._interval_min_ms = int(settings["interval_min_ms"])
        self._interval_max_ms = int(settings["interval_max_ms"])
        self._distance_min_px = int(settings.get("distance_min_px", 120))
        self._distance_max_px = max(0, int(settings.get("distance_max_px", 0)))
        self._edge_snap_chance = _clamp(float(settings.get("edge_snap_chance", 0.0)), 0.0, 1.0)
        self._wall_climb_chance = _clamp(float(settings.get("wall_climb_chance", 0.0)), 0.0, 1.0)
        # 兼容老版本打包用户缺少新键的 move_settings.json，仅显式设 <=0 时关闭
        self._wall_return_max_px = max(
            0,
            int(settings.get("wall_return_max_px", DEFAULT_WALL_RETURN_MAX_PX)),
        )
        self._wall_return_min_px = min(
            max(0, int(settings.get("wall_return_min_px", DEFAULT_WALL_RETURN_MIN_PX))),
            self._wall_return_max_px,
        )
        boundary = settings["boundary_px"]
        self._boundary = Boundary(
            left=int(boundary["left"]),
            right=int(boundary["right"]),
            top=int(boundary["top"]),
            bottom=int(boundary["bottom"]),
        )
        self._tick_ms = int(settings.get("tick_ms", 33))
        self._rules = tuple(
            MoveRule(str(item["mode"]), str(item["type"]), float(item["speed_px_per_sec"]))
            for item in settings.get("moves", [])
        )
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._maybe_move)
        self._move_timer = QTimer(self)
        self._move_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._move_timer.timeout.connect(self._move_tick)
        self._active = False
        self._current_rule: MoveRule | None = None
        self._current_move_mode: Mode | None = None
        self._current_is_return = False
        self._pending_rule: MoveRule | None = None
        self._pending_end_action: str | None = None
        self._vx = 0.0
        self._vy = 0.0
        self._x = 0.0
        self._y = 0.0
        self._target_x = 0.0
        self._target_y = 0.0
        self._shutting_down = False
        self._generation = 0

        if self._enabled:
            self.start()

    def is_enabled(self) -> bool:
        return self._enabled

    def is_active(self) -> bool:
        return self._active

    def set_enabled(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if self._enabled == enabled:
            return
        self._enabled = enabled
        if enabled:
            self.start()
        else:
            self.stop()

    def start(self) -> None:
        if self._shutting_down or not self._enabled or not self._rules or self._timer.isActive():
            return
        self._reset_interval()
        self._timer.start()

    def stop(self) -> None:
        self._timer.stop()
        self._pending_rule = None
        self._pending_end_action = None
        if self._active:
            self._finish_move(restart_timer=False)

    def interrupt(self) -> None:
        self._pending_rule = None
        self._pending_end_action = None
        if self._active:
            self._finish_move(restart_timer=True)

    def shutdown(self) -> None:
        self._shutting_down = True
        self._enabled = False
        self.stop()

    def _reset_interval(self) -> None:
        self._timer.setInterval(random.randint(self._interval_min_ms, self._interval_max_ms))

    def _can_start_move(self) -> bool:
        return not (
            self._active
            or self._single_autoswitch.is_active()
            or self._single_active()
            or self._action_blocked()
            or self._director.is_interaction_active()
            or getattr(self._director, "is_visual_override_active", lambda: False)()
        )

    def _maybe_move(self) -> None:
        self._reset_interval()
        if not self._can_start_move():
            return

        candidates = self._available_rules()
        if not candidates:
            return
        self._start_move(self._pick_rule(candidates))

    def _available_rules(self) -> list[MoveRule]:
        rect = self._window_rect()
        min_x, min_y, max_x, max_y = _limits(self._screen_bounds(), rect, self._boundary)
        can_move_left = rect.x() > min_x
        can_move_right = rect.x() < max_x
        can_move_up = rect.y() > min_y
        can_move_down = rect.y() < max_y
        near_left = rect.x() <= min_x
        near_right = rect.x() >= max_x
        near_top = rect.y() <= min_y
        top_rules: list[MoveRule] = []
        rules: list[MoveRule] = []
        for rule in self._rules:
            mode = self._mode_for_rule(rule)
            if mode is None or not mode.is_phased:
                continue
            vx, _ = _vector_for(rule)
            if rule.type == "horizontal_top":
                if near_top and ((vx < 0 and can_move_left) or (vx > 0 and can_move_right)):
                    top_rules.append(rule)
            elif rule.type == "horizontal":
                if (vx < 0 and can_move_left) or (vx > 0 and can_move_right):
                    rules.append(rule)
            elif rule.type == "left_up":
                if near_left and can_move_up:
                    rules.append(rule)
            elif rule.type == "right_up":
                if near_right and can_move_up:
                    rules.append(rule)
            elif rule.type == "left_down":
                if can_move_left and can_move_down:
                    (top_rules if near_top else rules).append(rule)
            elif rule.type == "right_down":
                if can_move_right and can_move_down:
                    (top_rules if near_top else rules).append(rule)
        return top_rules or rules

    def _pick_rule(self, candidates: list[MoveRule]) -> MoveRule:
        rect = self._window_rect()
        min_x, min_y, max_x, max_y = _limits(self._screen_bounds(), rect, self._boundary)
        weights = [
            min(d, self._distance_max_px) if self._distance_max_px > 0 else d
            for d in (
                _max_distance_to_boundary(
                    float(rect.x()),
                    float(rect.y()),
                    *_unit_vector_for(rule),
                    min_x,
                    min_y,
                    max_x,
                    max_y,
                )
                for rule in candidates
            )
        ]
        if any(w > 0 for w in weights):
            return random.choices(candidates, weights=weights, k=1)[0]
        return random.choice(candidates)

    def _wall_climb_rule(self) -> MoveRule | None:
        if (
            self._current_rule is None
            or self._current_rule.type != "horizontal"
            or self._wall_climb_chance <= 0
        ):
            return None
        rect = self._window_rect()
        min_x, min_y, max_x, _ = _limits(self._screen_bounds(), rect, self._boundary)
        if rect.y() <= min_y + 1:
            return None
        climb_type = "left_up" if rect.x() <= min_x else ("right_up" if rect.x() >= max_x else None)
        if climb_type is None:
            return None
        climb_rules = [
            rule
            for rule in self._rules
            if rule.type == climb_type
            and (mode := self._mode_for_rule(rule)) is not None
            and mode.is_phased
        ]
        if climb_rules and random.random() < self._wall_climb_chance:
            return random.choice(climb_rules)
        return None

    def _offscreen_side(self) -> str | None:
        rect = self._window_rect()
        screen_min_x, _, screen_max_x, _ = _screen_limits(self._screen_bounds(), rect)
        if rect.x() < screen_min_x:
            return "left"
        if rect.x() > screen_max_x:
            return "right"
        return None

    def _should_wall_return(self) -> bool:
        return self._wall_return_max_px > 0 and self._offscreen_side() is not None

    def _wall_return_rule(self) -> MoveRule | None:
        side = self._offscreen_side()
        if side is None:
            return None
        rect = self._window_rect()
        _, min_y, _, _ = _limits(self._screen_bounds(), rect, self._boundary)
        rule_type = "horizontal_top" if rect.y() <= min_y else "horizontal"
        inward = 1.0 if side == "left" else -1.0
        candidates = [
            rule
            for rule in self._rules
            if rule.type == rule_type
            and _vector_for(rule)[0] * inward > 0
            and (mode := self._mode_for_rule(rule)) is not None
            and mode.is_phased
        ]
        return random.choice(candidates) if candidates else None

    def _clamp_x_into_screen(self) -> None:
        rect = self._window_rect()
        screen_min_x, _, screen_max_x, _ = _screen_limits(self._screen_bounds(), rect)
        clamped_x = round(_clamp(rect.x(), screen_min_x, screen_max_x))
        if clamped_x != rect.x():
            self._window.move(clamped_x, self._window.y())

    def _start_move(self, rule: MoveRule, *, is_return: bool = False) -> bool:
        mode = self._mode_for_rule(rule)
        if mode is None or not mode.is_phased:
            return False
        active_mode = self._director.start_interaction(rule.mode)
        if active_mode is None:
            return False
        self._active = True
        self._current_rule = rule
        self._current_move_mode = active_mode
        self._current_is_return = is_return
        self._pending_rule = None
        self._pending_end_action = None
        self._timer.stop()
        self._single_autoswitch.stop()
        if self._mode_autoswitch is not None:
            self._mode_autoswitch.stop()
        start_delay = active_mode.start.duration_ms if active_mode.start is not None else 0
        self._generation += 1
        generation = self._generation
        self._schedule_once(start_delay, lambda: self._start_move_timer(generation))
        return True

    def _start_move_timer(self, generation: int) -> None:
        if generation != self._generation:
            return
        if not self._active or self._current_rule is None:
            return
        if self._single_active():
            self._finish_move(restart_timer=True)
            return
        nx, ny = _unit_vector_for(self._current_rule)
        if nx == 0.0 and ny == 0.0:
            self._finish_move(restart_timer=True)
            return
        rect = self._window_rect()
        bounds = self._screen_bounds()
        self._x = float(self._window.x())
        self._y = float(self._window.y())
        if self._current_is_return:
            screen_min_x, _, screen_max_x, _ = _screen_limits(bounds, rect)
            margin = random.uniform(self._wall_return_min_px, self._wall_return_max_px)
            target_x = (
                _clamp(screen_min_x + margin, screen_min_x, screen_max_x)
                if nx > 0
                else _clamp(screen_max_x - margin, screen_min_x, screen_max_x)
            )
            if (target_x - self._x) * nx <= 0:
                self._finish_move(restart_timer=True, pending_end_action="clamp")
                return
            self._target_x = float(target_x)
            self._target_y = self._y
        else:
            min_x, min_y, max_x, max_y = _limits(bounds, rect, self._boundary)
            max_distance = _max_distance_to_boundary(self._x, self._y, nx, ny, min_x, min_y, max_x, max_y)
            if max_distance <= 1:
                self._finish_move(
                    restart_timer=True,
                    pending_end_action="return" if self._wall_return_max_px > 0 else None,
                )
                return
            hi = min(self._distance_max_px, max_distance) if self._distance_max_px > 0 else max_distance
            is_wall_climb = self._current_rule.type in ("left_up", "right_up")
            snap_horizontal = (
                self._current_rule.type == "horizontal"
                and self._distance_max_px > 0
                and max_distance <= self._distance_max_px
            )
            if (snap_horizontal or is_wall_climb) and random.random() < self._edge_snap_chance:
                distance = max_distance
            else:
                distance = random.uniform(min(self._distance_min_px, hi), hi)
            self._target_x = _clamp(self._x + nx * distance, min_x, max_x)
            self._target_y = _clamp(self._y + ny * distance, min_y, max_y)
        speed = self._current_rule.speed_px_per_sec
        self._vx = nx * speed
        self._vy = ny * speed
        self._move_timer.start(self._tick_ms)

    def _move_tick(self) -> None:
        step_distance = self._current_speed() * self._tick_ms / 1000.0
        dx = self._target_x - self._x
        dy = self._target_y - self._y
        remaining = math.hypot(dx, dy)
        if remaining <= step_distance:
            self._x = self._target_x
            self._y = self._target_y
            if self._current_is_return:
                screen_min_x, _, screen_max_x, _ = _screen_limits(
                    self._screen_bounds(), self._window_rect()
                )
                self._x = _clamp(self._x, screen_min_x, screen_max_x)
                self._window.move(round(self._x), round(self._y))
                self._finish_move(restart_timer=True, pending_end_action="clamp")
                return
            self._window.move(round(self._x), round(self._y))
            next_rule = self._wall_climb_rule()
            self._finish_move(
                restart_timer=True,
                next_rule=next_rule,
                pending_end_action="return" if (next_rule is None and self._wall_return_max_px > 0) else None,
            )
            return

        ratio = step_distance / remaining
        self._x += dx * ratio
        self._y += dy * ratio
        self._window.move(round(self._x), round(self._y))

    def _current_speed(self) -> float:
        return math.hypot(self._vx, self._vy)

    def _finish_move(
        self,
        restart_timer: bool,
        *,
        next_rule: MoveRule | None = None,
        pending_end_action: str | None = None,
    ) -> None:
        self._generation += 1
        generation = self._generation
        self._move_timer.stop()
        rule = self._current_rule
        mode = self._current_move_mode
        self._active = False
        self._current_rule = None
        self._current_move_mode = None
        self._current_is_return = False
        self._pending_rule = next_rule
        self._pending_end_action = pending_end_action
        self._director.end_interaction()
        end_delay = 0
        if rule is not None and mode is not None:
            end_delay = mode.end.duration_ms if mode.end is not None else 0
        self._schedule_once(end_delay, lambda: self._after_move_end(generation, restart_timer))

    def _mode_for_rule(self, rule: MoveRule) -> Mode | None:
        # 移动动作也要按当前状态查素材
        try:
            return self._director.mode_for_action(rule.mode)
        except KeyError:
            return None

    def _after_move_end(self, generation: int, restart_timer: bool, *, retries: int = 10) -> None:
        if generation != self._generation or self._shutting_down:
            return
        if (self._pending_rule is not None or self._pending_end_action is not None) and restart_timer and self._enabled:
            if retries > 0 and getattr(self._director, "is_interaction_finishing", lambda: False)():
                self._schedule_once(
                    self._tick_ms,
                    lambda: self._after_move_end(generation, restart_timer, retries=retries - 1),
                )
                return
            next_rule = self._pending_rule
            pending_end_action = self._pending_end_action
            self._pending_rule = None
            self._pending_end_action = None
            if self._can_start_move():
                if next_rule is not None:
                    mode = self._mode_for_rule(next_rule)
                    if mode is None or not mode.is_phased:
                        pending_end_action = "return" if self._wall_return_max_px > 0 else None
                    elif self._start_move(next_rule):
                        return
                    else:
                        pending_end_action = None
                if pending_end_action == "clamp":
                    self._clamp_x_into_screen()
                elif pending_end_action == "return" and self._should_wall_return():
                    return_rule = self._wall_return_rule()
                    if return_rule is not None:
                        if self._start_move(return_rule, is_return=True):
                            return
                    else:
                        self._clamp_x_into_screen()
        self._pending_rule = None
        self._pending_end_action = None
        self._single_autoswitch.start()
        if self._mode_autoswitch is not None:
            self._mode_autoswitch.start()
        if restart_timer and self._enabled:
            self._reset_interval()
            self._timer.start()

    def _window_rect(self) -> QRect:
        # 开发模式有标题栏，统一用外框坐标与 move()/x()/y() 对齐
        frame_geometry = getattr(self._window, "frameGeometry", None)
        if callable(frame_geometry):
            return frame_geometry()
        return self._window.geometry()

    def _screen_bounds(self) -> QRect:
        screen = self._window.screen() or QApplication.primaryScreen()
        if screen is None:
            return self._window_rect()
        return screen.geometry()


def _load_settings() -> dict:
    return json.loads(config_path("move_settings.json").read_text(encoding="utf-8"))


def _vector_for(rule: MoveRule) -> tuple[float, float]:
    if rule.type in ("horizontal", "horizontal_top"):
        return (-1.0, 0.0) if "left" in rule.mode else (1.0, 0.0)
    if rule.type in ("left_up", "right_up"):
        return (0.0, -1.0)
    if rule.type == "left_down":
        return (-1.0, 1.0)
    if rule.type == "right_down":
        return (1.0, 1.0)
    return (0.0, 0.0)


def _unit_vector_for(rule: MoveRule) -> tuple[float, float]:
    vx, vy = _vector_for(rule)
    length = math.hypot(vx, vy)
    return (vx / length, vy / length) if length else (0.0, 0.0)


def _screen_limits(bounds: QRect, rect: QRect) -> tuple[int, int, int, int]:
    min_x = bounds.x()
    min_y = bounds.y()
    max_x = bounds.x() + bounds.width() - rect.width()
    max_y = bounds.y() + bounds.height() - rect.height()
    return min_x, min_y, max(min_x, max_x), max(min_y, max_y)


def _limits(bounds: QRect, rect: QRect, boundary: Boundary) -> tuple[int, int, int, int]:
    min_x, min_y, max_x, max_y = _screen_limits(bounds, rect)
    return (
        min_x + boundary.left,
        min_y + boundary.top,
        max_x - boundary.right,
        max_y - boundary.bottom,
    )


def _max_distance_to_boundary(
    x: float,
    y: float,
    nx: float,
    ny: float,
    min_x: float,
    min_y: float,
    max_x: float,
    max_y: float,
) -> float:
    distances: list[float] = []
    if nx > 0:
        distances.append((max_x - x) / nx)
    elif nx < 0:
        distances.append((min_x - x) / nx)
    if ny > 0:
        distances.append((max_y - y) / ny)
    elif ny < 0:
        distances.append((min_y - y) / ny)
    positive = [distance for distance in distances if distance > 0]
    return min(positive) if positive else 0.0


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))
