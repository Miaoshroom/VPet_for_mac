from __future__ import annotations

import os
import sys
import unittest
from collections.abc import Callable
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = next(path for path in Path(__file__).resolve().parents if (path / "main.py").is_file())
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from unittest.mock import patch

from PyQt6.QtCore import QRect
from PyQt6.QtWidgets import QApplication, QMainWindow

from core.auto_move import AutoMoveController, MoveRule, _load_settings


class FakeScreen:
    def __init__(self, width: int = 1470, height: int = 956) -> None:
        self._rect = QRect(0, 0, width, height)

    def geometry(self) -> QRect:
        return QRect(self._rect)


class FakeClip:
    def __init__(self, duration_ms: int) -> None:
        self.duration_ms = duration_ms


class FakeMode:
    def __init__(self, *, start_ms: int = 100, end_ms: int = 100) -> None:
        self.is_phased = True
        self.start = FakeClip(start_ms)
        self.end = FakeClip(end_ms)


class FakeDirector:
    def __init__(self) -> None:
        self.started: list[str] = []
        self.ended = 0
        self.interaction_active = False
        self.interaction_finishing = False
        self.visual_override_active = False

    def mode_for_action(self, mode_name: str) -> FakeMode:
        del mode_name
        return FakeMode()

    def start_interaction(self, interaction_name: str) -> FakeMode:
        self.started.append(interaction_name)
        return FakeMode()

    def end_interaction(self) -> None:
        self.ended += 1

    def is_interaction_active(self) -> bool:
        return self.interaction_active

    def is_interaction_finishing(self) -> bool:
        return self.interaction_finishing

    def is_visual_override_active(self) -> bool:
        return self.visual_override_active


class FakeSwitch:
    def __init__(self) -> None:
        self.started = 0
        self.stopped = 0

    def start(self) -> None:
        self.started += 1

    def stop(self) -> None:
        self.stopped += 1

    def is_active(self) -> bool:
        return False


class FakeWindow:
    def __init__(
        self,
        rect: QRect | None = None,
        screen: FakeScreen | None = None,
    ) -> None:
        self._rect = QRect(rect) if rect is not None else QRect(100, 100, 100, 100)
        self._screen = screen
        self.moves: list[tuple[int, int]] = []

    def geometry(self) -> QRect:
        return QRect(self._rect)

    def x(self) -> int:
        return self._rect.x()

    def y(self) -> int:
        return self._rect.y()

    def move(self, x: int, y: int) -> None:
        self._rect.moveTo(x, y)
        self.moves.append((x, y))

    def resize(self, width: int, height: int) -> None:
        self._rect.setWidth(width)
        self._rect.setHeight(height)

    def screen(self):
        return self._screen


class AutoMoveControllerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def _make_controller(
        self,
        *,
        rect: QRect | None = None,
        screen: FakeScreen | None = None,
        window=None,
        action_blocked: Callable[[], bool] | None = None,
    ) -> tuple[AutoMoveController, FakeDirector, FakeSwitch, FakeSwitch, FakeWindow, list[tuple[int, object]]]:
        scheduled: list[tuple[int, object]] = []
        director = FakeDirector()
        single_switch = FakeSwitch()
        mode_switch = FakeSwitch()
        window = window if window is not None else FakeWindow(rect=rect, screen=screen)
        controller = AutoMoveController(
            parent=self._app,
            director=director,
            window=window,
            action_blocked=action_blocked or (lambda: False),
            single_autoswitch=single_switch,
            mode_autoswitch=mode_switch,
            single_active=lambda: False,
            schedule_once=lambda delay_ms, callback: scheduled.append((delay_ms, callback)),
        )
        self.addCleanup(controller.shutdown)
        return controller, director, single_switch, mode_switch, window, scheduled

    def _tick_until_done(self, controller: AutoMoveController, max_ticks: int = 500) -> None:
        for _ in range(max_ticks):
            if not controller.is_active():
                return
            controller._move_tick()
        self.fail("move did not finish within tick budget")

    def _start_and_tick(
        self,
        controller: AutoMoveController,
        scheduled: list[tuple[int, object]],
        rule: MoveRule,
        *,
        is_return: bool = False,
    ) -> None:
        self.assertTrue(controller._start_move(rule, is_return=is_return))
        scheduled[-1][1]()  # _start_move_timer
        self._tick_until_done(controller)

    def _finish_active(
        self,
        controller: AutoMoveController,
        scheduled: list[tuple[int, object]],
    ) -> None:
        scheduled[-1][1]()  # _start_move_timer
        self._tick_until_done(controller)
        scheduled[-1][1]()  # _after_move_end

    def test_stale_start_and_end_callbacks_do_not_affect_new_move(self) -> None:
        controller, director, single_switch, mode_switch, window, scheduled = self._make_controller()

        rule_a = MoveRule("walk_right", "horizontal", 130)
        rule_b = MoveRule("walk_left", "horizontal", 130)
        controller._start_move(rule_a)
        a_start_callback = scheduled[-1][1]

        controller.interrupt()
        a_end_callback = scheduled[-1][1]

        controller._start_move(rule_b)
        b_start_callback = scheduled[-1][1]

        self.assertEqual(director.started, ["walk_right", "walk_left"])
        self.assertEqual(director.ended, 1)

        a_end_callback()
        self.assertEqual(single_switch.started, 0)
        self.assertEqual(mode_switch.started, 0)

        a_start_callback()
        self.assertFalse(controller._move_timer.isActive())
        self.assertEqual(window.moves, [])

        b_start_callback()
        self.assertTrue(controller._move_timer.isActive())

    def test_available_rules_no_double_boundary_subtraction_and_allows_fall_at_top(self) -> None:
        screen = FakeScreen(1470, 956)
        # max_y = 956 - 200 - 100 = 656; y = 600 should still allow fall_left / fall_right
        controller, _, _, _, window, _ = self._make_controller(
            rect=QRect(500, 600, 200, 200),
            screen=screen,
        )
        modes = {rule.mode for rule in controller._available_rules()}
        self.assertIn("fall_left", modes)
        self.assertIn("fall_right", modes)

        # At top edge (y = 0), both horizontal_top and fall_* should be available, not floor horizontal
        window.move(500, 0)
        top_modes = {rule.mode for rule in controller._available_rules()}
        self.assertIn("climb_top_left", top_modes)
        self.assertIn("climb_top_right", top_modes)
        self.assertIn("fall_left", top_modes)
        self.assertIn("fall_right", top_modes)
        self.assertNotIn("walk_left", top_modes)

    def test_pick_rule_weights_by_capped_distance(self) -> None:
        screen = FakeScreen(1470, 956)
        controller, _, _, _, window, _ = self._make_controller(
            rect=QRect(-60, 656, 200, 200),
            screen=screen,
        )
        candidates = [
            MoveRule("walk_left", "horizontal", 130),
            MoveRule("walk_right", "horizontal", 130),
        ]
        # min_x = -80, max_x = 1350 -> dist_left = 20, dist_right = 1410, capped at 450
        with patch("core.auto_move.random.choices", return_value=[candidates[1]]) as mock_choices:
            picked = controller._pick_rule(candidates)
        self.assertEqual(picked, candidates[1])
        self.assertEqual(mock_choices.call_args.kwargs["weights"], [20.0, 450.0])

        # In the middle (both sides > 450), both directions have equal weight 450
        window.move(600, 656)
        with patch("core.auto_move.random.choices", return_value=[candidates[0]]) as mock_choices:
            controller._pick_rule(candidates)
        self.assertEqual(mock_choices.call_args.kwargs["weights"], [450.0, 450.0])

    def test_start_move_timer_respects_distance_max_and_edge_snap(self) -> None:
        screen = FakeScreen(1470, 956)
        controller, _, _, _, window, scheduled = self._make_controller(
            rect=QRect(600, 656, 200, 200),
            screen=screen,
        )
        controller._edge_snap_chance = 0.0
        controller._start_move(MoveRule("walk_right", "horizontal", 130))
        scheduled[-1][1]()
        self.assertGreaterEqual(controller._target_x, 600 + 120)
        self.assertLessEqual(controller._target_x, 600 + 450)
        controller.interrupt()

        # Near left edge (max_d = 300 <= 450) with edge_snap_chance = 1.0 snaps to min_x = -80
        window.move(220, 656)
        controller._edge_snap_chance = 1.0
        controller._start_move(MoveRule("walk_left", "horizontal", 130))
        scheduled[-1][1]()
        self.assertEqual(controller._target_x, -80.0)

    def test_horizontal_reaching_wall_chains_climb_and_interrupt_cancels(self) -> None:
        screen = FakeScreen(1470, 956)
        controller, director, single_switch, mode_switch, window, scheduled = self._make_controller(
            rect=QRect(-70, 656, 200, 200),
            screen=screen,
        )
        controller._wall_climb_chance = 1.0
        controller._edge_snap_chance = 1.0
        controller._start_move(MoveRule("walk_left", "horizontal", 500))
        scheduled[-1][1]()  # _start_move_timer -> target_x = -80
        self.assertEqual(controller._target_x, -80.0)

        controller._move_tick()  # reaches -80, schedules _after_move_end with pending climb_left
        self.assertEqual(window.x(), -80)
        self.assertEqual(director.started, ["walk_left"])

        # Simulate director still finishing walk_left's end clip on first callback
        director.interaction_finishing = True
        director.interaction_active = True
        scheduled[-1][1]()
        self.assertEqual(director.started, ["walk_left"])

        # Once end clip finishes, retry callback chains directly into climb_left
        director.interaction_finishing = False
        director.interaction_active = False
        scheduled[-1][1]()
        self.assertEqual(director.started, ["walk_left", "climb_left"])
        self.assertEqual(single_switch.started, 0)

        # Now verify interrupt() during end_delay cancels chained climb but still restores switches
        controller.interrupt()
        window.move(-70, 656)
        controller._start_move(MoveRule("walk_left", "horizontal", 500))
        scheduled[-1][1]()
        controller._move_tick()
        end_cb = scheduled[-1][1]
        controller.interrupt()
        end_cb()
        self.assertEqual(director.started, ["walk_left", "climb_left", "walk_left"])
        self.assertGreaterEqual(single_switch.started, 1)
        self.assertGreaterEqual(mode_switch.started, 1)

    def test_wall_return_settings_defaults_when_keys_missing_and_zero_disables(self) -> None:
        screen = FakeScreen(1470, 956)
        legacy = _load_settings()
        legacy.pop("wall_return_min_px", None)
        legacy.pop("wall_return_max_px", None)
        with patch("core.auto_move._load_settings", return_value=legacy):
            controller, director, _, _, window, scheduled = self._make_controller(
                rect=QRect(-80, 500, 200, 200),
                screen=screen,
            )
        self.assertEqual((controller._wall_return_min_px, controller._wall_return_max_px), (30, 80))

        controller._edge_snap_chance = 0.0
        self._start_and_tick(controller, scheduled, MoveRule("climb_left", "left_up", 110))
        scheduled[-1][1]()  # chains inward return
        self._finish_active(controller, scheduled)
        self.assertEqual(len(director.started), 2)
        self.assertTrue(30 <= window.x() <= 80)

        disabled = _load_settings()
        disabled["wall_return_max_px"] = 0
        with patch("core.auto_move._load_settings", return_value=disabled):
            controller, director, single_switch, mode_switch, window, scheduled = self._make_controller(
                rect=QRect(-80, 500, 200, 200),
                screen=screen,
            )
        self.assertEqual((controller._wall_return_min_px, controller._wall_return_max_px), (0, 0))

        controller._edge_snap_chance = 0.0
        self._start_and_tick(controller, scheduled, MoveRule("climb_left", "left_up", 110))
        scheduled[-1][1]()
        self.assertEqual((director.started, window.x()), (["climb_left"], -80))
        self.assertEqual((single_switch.started, mode_switch.started), (1, 1))

        window.move(-70, 656)
        controller._wall_climb_chance = 0.0
        controller._edge_snap_chance = 1.0
        self._start_and_tick(controller, scheduled, MoveRule("walk_left", "horizontal", 500))
        scheduled[-1][1]()
        self.assertEqual((director.started, window.x()), (["climb_left", "walk_left"], -80))
        self.assertEqual((single_switch.started, mode_switch.started), (2, 2))

    def test_wall_climb_edge_snap_reaches_top_and_without_snap_respects_distance_max(self) -> None:
        screen = FakeScreen(1470, 956)
        for start_x, mode, rule_type in (
            (-80, "climb_left", "left_up"),
            (1350, "climb_right", "right_up"),
        ):
            with self.subTest(mode=mode):
                controller, _, _, _, window, scheduled = self._make_controller(
                    rect=QRect(start_x, 656, 200, 200),
                    screen=screen,
                )
                controller._edge_snap_chance = 1.0
                controller._start_move(MoveRule(mode, rule_type, 110))
                scheduled[-1][1]()
                self.assertEqual(controller._target_y, 0.0)
                controller.interrupt()

                window.move(start_x, 656)
                controller._edge_snap_chance = 0.0
                with patch("core.auto_move.random.uniform", side_effect=lambda lo, hi: hi):
                    controller._start_move(MoveRule(mode, rule_type, 110))
                    scheduled[-1][1]()
                self.assertEqual(controller._target_y, 656 - 450)

    def test_midair_wall_climb_chains_inward_horizontal_return_once(self) -> None:
        screen = FakeScreen(1470, 956)
        cases = (
            (-80, "climb_left", "left_up", 1, 30, 80),
            (1350, "climb_right", "right_up", -1, 1190, 1240),
        )
        for start_x, mode, rule_type, expected_dir, low_x, high_x in cases:
            with self.subTest(mode=mode):
                controller, director, single_switch, mode_switch, window, scheduled = self._make_controller(
                    rect=QRect(start_x, 500, 200, 200),
                    screen=screen,
                )
                controller._edge_snap_chance = 0.0
                controller._wall_climb_chance = 1.0
                self._start_and_tick(controller, scheduled, MoveRule(mode, rule_type, 110))
                climb_end_y = window.y()
                self.assertGreater(climb_end_y, 0)

                scheduled[-1][1]()  # chains horizontal return
                self.assertTrue(controller._current_is_return)
                self.assertEqual(controller._current_rule.type, "horizontal")
                self.assertEqual((single_switch.started, mode_switch.started), (0, 0))

                scheduled[-1][1]()  # start return timer
                self.assertGreater(controller._vx * expected_dir, 0)
                self.assertEqual(controller._vy, 0.0)
                self._tick_until_done(controller)
                scheduled[-1][1]()  # return end: no second chain
                self.assertEqual(len(director.started), 2)
                self.assertTrue(low_x <= window.x() <= high_x)
                self.assertEqual(window.y(), climb_end_y)
                self.assertFalse(controller.is_active())
                self.assertIsNone(controller._pending_rule)
                self.assertIsNone(controller._pending_end_action)
                self.assertEqual((single_switch.started, mode_switch.started), (1, 1))
                self.assertTrue(controller._timer.isActive())

    def test_top_edge_wall_return_entries_chain_horizontal_top(self) -> None:
        screen = FakeScreen(1470, 956)
        cases = (
            ("climb", QRect(-80, 200, 200, 200), MoveRule("climb_left", "left_up", 110), (-80, 0), "climb_top_right", (30, 80)),
            ("climb", QRect(1350, 200, 200, 200), MoveRule("climb_right", "right_up", 110), (1350, 0), "climb_top_left", (1190, 1240)),
            ("top", QRect(40, 0, 200, 200), MoveRule("climb_top_left", "horizontal_top", 100), (-80, 0), "climb_top_right", (30, 80)),
            ("top", QRect(1230, 0, 200, 200), MoveRule("climb_top_right", "horizontal_top", 100), (1350, 0), "climb_top_left", (1190, 1240)),
        )
        for entry, rect, rule, corner, expected_return, (low_x, high_x) in cases:
            with self.subTest(entry=entry, mode=rule.mode):
                controller, director, single_switch, mode_switch, window, scheduled = self._make_controller(
                    rect=rect,
                    screen=screen,
                )
                controller._edge_snap_chance = 1.0
                self._start_and_tick(controller, scheduled, rule)
                self.assertEqual((window.x(), window.y()), corner)

                scheduled[-1][1]()  # chains horizontal_top return
                self.assertEqual(director.started, [rule.mode, expected_return])
                self._finish_active(controller, scheduled)
                self.assertEqual(director.started, [rule.mode, expected_return])
                self.assertTrue(low_x <= window.x() <= high_x)
                self.assertEqual(window.y(), 0)
                self.assertEqual((single_switch.started, mode_switch.started), (1, 1))

    def test_non_climb_offscreen_entries_chain_horizontal_return(self) -> None:
        screen = FakeScreen(1470, 956)
        cases = (
            ("wall_no_climb", QRect(40, 656, 200, 200), MoveRule("walk_left", "horizontal", 130), 1.0, 0.0, None, (-80, 656), 1, (30, 80)),
            ("half_offscreen", QRect(120, 656, 200, 200), MoveRule("walk_left", "horizontal", 130), 0.0, 1.0, lambda lo, hi: 150.0, (-30, 656), 1, (30, 80)),
            ("fall_left", QRect(50, 200, 200, 200), MoveRule("fall_left", "left_down", 180), 0.0, 0.0, lambda lo, hi: hi, (-80, 330), 1, (30, 80)),
            ("fall_right", QRect(1220, 200, 200, 200), MoveRule("fall_right", "right_down", 180), 0.0, 0.0, lambda lo, hi: hi, (1350, 330), -1, (1190, 1240)),
        )
        for name, rect, rule, snap, climb, uniform_fn, end_pos, expected_dir, (low_x, high_x) in cases:
            with self.subTest(case=name):
                controller, director, _, _, window, scheduled = self._make_controller(rect=rect, screen=screen)
                controller._edge_snap_chance = snap
                controller._wall_climb_chance = climb
                if uniform_fn is not None:
                    with patch("core.auto_move.random.uniform", side_effect=uniform_fn):
                        self._start_and_tick(controller, scheduled, rule)
                else:
                    self._start_and_tick(controller, scheduled, rule)
                self.assertEqual((window.x(), window.y()), end_pos)

                scheduled[-1][1]()  # chains inward horizontal return
                self.assertEqual(controller._current_rule.type, "horizontal")
                scheduled[-1][1]()  # start return timer
                self.assertGreater(controller._vx * expected_dir, 0)
                self._tick_until_done(controller)
                scheduled[-1][1]()
                self.assertEqual(len(director.started), 2)
                self.assertTrue(low_x <= window.x() <= high_x)
                self.assertEqual(window.y(), end_pos[1])

    def test_window_resize_during_return_or_end_keeps_landing_inside_screen(self) -> None:
        screen = FakeScreen(1470, 956)

        # 1) Enlarge mid-return (before last tick): clamped at arrival
        controller, director, single_switch, mode_switch, window, scheduled = self._make_controller(
            rect=QRect(1350, 300, 200, 200),
            screen=screen,
        )
        controller._start_move(MoveRule("walk_left", "horizontal", 130), is_return=True)
        with patch("core.auto_move.random.uniform", return_value=30.0):
            scheduled[-1][1]()
        self.assertEqual(controller._target_x, 1240.0)
        controller._move_tick()
        window.resize(260, 260)  # screen_max_x = 1210
        self._tick_until_done(controller)
        scheduled[-1][1]()
        self.assertEqual((window.x(), window.y()), (1210, 300))
        self.assertEqual((director.started, single_switch.started, mode_switch.started), (["walk_left"], 1, 1))

        # 2) Enlarge during normal move's end animation (after last tick): triggers inward return
        controller, director, _, _, window, scheduled = self._make_controller(
            rect=QRect(1100, 656, 200, 200),
            screen=screen,
        )
        controller._edge_snap_chance = 0.0
        controller._wall_climb_chance = 0.0
        with patch("core.auto_move.random.uniform", return_value=160.0):
            self._start_and_tick(controller, scheduled, MoveRule("walk_right", "horizontal", 130))
        self.assertEqual(window.x(), 1260)  # inside screen for width=200 (max=1270)
        window.resize(230, 230)  # now 20px offscreen (max=1240) during end animation
        scheduled[-1][1]()  # _after_move_end detects offscreen and chains leftward return
        self.assertTrue(controller._current_is_return)
        self.assertEqual(controller._current_rule.type, "horizontal")
        self._finish_active(controller, scheduled)
        self.assertEqual(len(director.started), 2)
        self.assertTrue(1160 <= window.x() <= 1210)

        # 3) Enlarge during return move's end animation: clamps x without chaining a second return
        controller, director, single_switch, mode_switch, window, scheduled = self._make_controller(
            rect=QRect(1350, 300, 200, 200),
            screen=screen,
        )
        with patch("core.auto_move.random.uniform", return_value=30.0):
            self._start_and_tick(controller, scheduled, MoveRule("walk_left", "horizontal", 130), is_return=True)
        self.assertEqual(window.x(), 1240)
        window.resize(260, 260)  # now 30px offscreen during return's end animation
        scheduled[-1][1]()
        self.assertEqual((window.x(), window.y()), (1210, 300))
        self.assertEqual((director.started, single_switch.started, mode_switch.started), (["walk_left"], 1, 1))

        # 4) interrupt() during return's end animation cancels post-end clamp
        controller, _, _, _, window, scheduled = self._make_controller(
            rect=QRect(1350, 300, 200, 200),
            screen=screen,
        )
        with patch("core.auto_move.random.uniform", return_value=30.0):
            self._start_and_tick(controller, scheduled, MoveRule("walk_left", "horizontal", 130), is_return=True)
        end_cb = scheduled[-1][1]
        window.resize(260, 260)
        controller.interrupt()
        end_cb()
        self.assertEqual((window.x(), window.y()), (1240, 300))

    def test_bordered_window_uses_frame_geometry_for_top_return_and_clamp(self) -> None:
        screen = FakeScreen(1470, 956)
        win = QMainWindow()
        self.addCleanup(win.close)
        win.resize(200, 200)
        win.move(-80, 0)
        win.show()
        self._app.processEvents()
        win.screen = lambda: screen
        self.assertNotEqual(win.geometry().y(), win.frameGeometry().y())

        controller, director, _, _, _, scheduled = self._make_controller(window=win)
        # Outer frame at y=0 (while geometry().y() > 0) must still choose climb_top_right
        self.assertEqual(controller._wall_return_rule().mode, "climb_top_right")

        # Missing-asset clamp at right edge keeps window.y() intact and places outer frame in screen
        win.move(1350, 300)
        self._app.processEvents()
        controller._edge_snap_chance = 0.0
        controller._wall_climb_chance = 0.0
        self._start_and_tick(controller, scheduled, MoveRule("climb_right", "right_up", 110))
        end_y = win.y()
        with patch.object(director, "mode_for_action", side_effect=KeyError):
            scheduled[-1][1]()
        self.assertEqual(win.y(), end_y)
        self.assertLessEqual(win.frameGeometry().right(), 1469)
        self.assertIsNone(controller._offscreen_side())

    def test_missing_assets_clamp_but_visual_override_or_rejected_start_do_not(self) -> None:
        screen = FakeScreen(1470, 956)

        for start_x, mode, rule_type, clamped_x in (
            (-80, "climb_left", "left_up", 0),
            (1350, "climb_right", "right_up", 1270),
        ):
            with self.subTest(case="climb_to_ill", mode=mode):
                controller, director, single_switch, mode_switch, window, scheduled = self._make_controller(
                    rect=QRect(start_x, 500, 200, 200),
                    screen=screen,
                )
                controller._edge_snap_chance = 0.0
                self._start_and_tick(controller, scheduled, MoveRule(mode, rule_type, 110))
                end_y = window.y()
                with patch.object(director, "mode_for_action", side_effect=KeyError):
                    scheduled[-1][1]()
                self.assertEqual((window.x(), window.y()), (clamped_x, end_y))
                self.assertEqual((director.started, single_switch.started, mode_switch.started), ([mode], 1, 1))

        for start_x, walk_mode, wall_x, clamped_x in (
            (-70, "walk_left", -80, 0),
            (1340, "walk_right", 1350, 1270),
        ):
            with self.subTest(case="walk_pending_climb_to_ill", mode=walk_mode):
                controller, director, single_switch, mode_switch, window, scheduled = self._make_controller(
                    rect=QRect(start_x, 656, 200, 200),
                    screen=screen,
                )
                controller._wall_climb_chance = 1.0
                controller._edge_snap_chance = 1.0
                self._start_and_tick(controller, scheduled, MoveRule(walk_mode, "horizontal", 500))
                self.assertEqual(window.x(), wall_x)
                with patch.object(director, "mode_for_action", side_effect=KeyError):
                    scheduled[-1][1]()
                self.assertEqual((window.x(), window.y()), (clamped_x, 656))
                self.assertEqual((director.started, single_switch.started, mode_switch.started), ([walk_mode], 1, 1))

        # Visual override active -> skips return without clamping
        controller, director, single_switch, mode_switch, window, scheduled = self._make_controller(
            rect=QRect(-80, 500, 200, 200),
            screen=screen,
        )
        controller._edge_snap_chance = 0.0
        self._start_and_tick(controller, scheduled, MoveRule("climb_left", "left_up", 110))
        end_y = window.y()
        director.visual_override_active = True
        self.assertFalse(controller._can_start_move())
        scheduled[-1][1]()
        self.assertEqual((window.x(), window.y(), director.started), (-80, end_y, ["climb_left"]))
        self.assertEqual((single_switch.started, mode_switch.started), (1, 1))

        # Assets exist but start_interaction returns None (return & pending climb) -> no clamp
        for rect, rule, climb_chance, expected_pos, expected_call in (
            (QRect(-80, 500, 200, 200), MoveRule("climb_left", "left_up", 110), 0.0, None, None),
            (QRect(-70, 656, 200, 200), MoveRule("walk_left", "horizontal", 500), 1.0, (-80, 656), "climb_left"),
        ):
            with self.subTest(case="rejected_start", mode=rule.mode):
                controller, director, single_switch, mode_switch, window, scheduled = self._make_controller(
                    rect=rect,
                    screen=screen,
                )
                controller._edge_snap_chance = 1.0 if climb_chance else 0.0
                controller._wall_climb_chance = climb_chance
                self._start_and_tick(controller, scheduled, rule)
                before_pos = (window.x(), window.y())
                with patch.object(director, "start_interaction", return_value=None) as mock_start:
                    scheduled[-1][1]()
                if expected_call is not None:
                    mock_start.assert_called_once_with(expected_call)
                else:
                    mock_start.assert_called_once()
                self.assertEqual((window.x(), window.y()), expected_pos or before_pos)
                self.assertEqual((single_switch.started, mode_switch.started), (1, 1))
                self.assertTrue(controller._timer.isActive())

    def test_interrupt_or_blocked_action_during_end_delay_cancels_return_without_clamp(self) -> None:
        screen = FakeScreen(1470, 956)

        controller, director, single_switch, mode_switch, window, scheduled = self._make_controller(
            rect=QRect(-80, 500, 200, 200),
            screen=screen,
        )
        controller._edge_snap_chance = 0.0
        self._start_and_tick(controller, scheduled, MoveRule("climb_left", "left_up", 110))
        end_y = window.y()
        end_cb = scheduled[-1][1]
        self.assertEqual(controller._pending_end_action, "return")
        controller.interrupt()
        end_cb()
        self.assertEqual((director.started, window.x(), window.y()), (["climb_left"], -80, end_y))
        self.assertIsNone(controller._pending_end_action)
        self.assertEqual((single_switch.started, mode_switch.started), (1, 1))

        blocked = False
        controller, director, single_switch, mode_switch, window, scheduled = self._make_controller(
            rect=QRect(-80, 500, 200, 200),
            screen=screen,
            action_blocked=lambda: blocked,
        )
        controller._edge_snap_chance = 0.0
        self._start_and_tick(controller, scheduled, MoveRule("climb_left", "left_up", 110))
        end_y = window.y()
        blocked = True
        scheduled[-1][1]()
        self.assertEqual((director.started, window.x(), window.y()), (["climb_left"], -80, end_y))
        self.assertIsNone(controller._pending_end_action)
        self.assertEqual((single_switch.started, mode_switch.started), (1, 1))


if __name__ == "__main__":
    unittest.main()
