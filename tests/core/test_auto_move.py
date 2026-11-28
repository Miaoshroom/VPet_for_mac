from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = next(path for path in Path(__file__).resolve().parents if (path / "main.py").is_file())
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from unittest.mock import patch

from PyQt6.QtCore import QRect
from PyQt6.QtWidgets import QApplication

from core.auto_move import AutoMoveController, MoveRule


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
    ) -> tuple[AutoMoveController, FakeDirector, FakeSwitch, FakeSwitch, FakeWindow, list[tuple[int, object]]]:
        scheduled: list[tuple[int, object]] = []
        director = FakeDirector()
        single_switch = FakeSwitch()
        mode_switch = FakeSwitch()
        window = FakeWindow(rect=rect, screen=screen)
        controller = AutoMoveController(
            parent=self._app,
            director=director,
            window=window,
            action_blocked=lambda: False,
            single_autoswitch=single_switch,
            mode_autoswitch=mode_switch,
            single_active=lambda: False,
            schedule_once=lambda delay_ms, callback: scheduled.append((delay_ms, callback)),
        )
        self.addCleanup(controller.shutdown)
        return controller, director, single_switch, mode_switch, window, scheduled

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


if __name__ == "__main__":
    unittest.main()
