from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = next(path for path in Path(__file__).resolve().parents if (path / "main.py").is_file())
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PyQt6.QtCore import QObject, QRect, pyqtSignal
from PyQt6.QtGui import QPixmap
from PyQt6.QtWidgets import QApplication

from core.playback.clip import Clip, Mode
from core.playback.phased_player_general import PhasedSequencePlayer
from core.plugin_host import (
    PRIORITY_BACKGROUND,
    PRIORITY_QUIET_MODE,
    PRIORITY_SESSION,
    PluginHost,
    PluginRuntime,
    setup_plugins,
)


def _phased_mode(frame_path: Path, action_id: str) -> Mode:
    def clip(phase: str) -> Clip:
        return Clip((frame_path,), (10,), action_id=action_id, phase=phase)

    return Mode(start=clip("start"), loop=clip("loop"), end=clip("end"), action_id=action_id)


class _FakeCatalog:
    def __init__(self, modes: dict[tuple[str, str], Mode]) -> None:
        self._modes = modes

    def is_mode_available(self, action_id: str, pet_state: str, *, action_type=None) -> bool:
        return (action_id, pet_state) in self._modes

    def mode_for(self, action_id: str, pet_state: str) -> Mode:
        if (action_id, pet_state) not in self._modes:
            raise KeyError(action_id)
        return self._modes[(action_id, pet_state)]


class _FakeDirector(QObject):
    pet_state_changed = pyqtSignal(str)

    def __init__(self, state: str = "normal") -> None:
        super().__init__()
        self._state = state
        self._current_mode = "default"
        self.visual_override_depth = 0
        self.stopped = 0
        self.resumed_modes: list[str] = []

    def pet_state(self) -> str:
        return self._state

    def current_mode_name(self) -> str:
        return self._current_mode

    def is_mode_available(self, mode_name: str) -> bool:
        return True

    def begin_visual_override(self) -> None:
        self.visual_override_depth += 1

    def end_visual_override(self) -> None:
        self.visual_override_depth = max(0, self.visual_override_depth - 1)

    def stop(self) -> None:
        self.stopped += 1

    def stop_active_interaction(self, *, resume: bool = True) -> bool:
        return True

    def resume_mode(self, mode_name: str | None = None) -> None:
        self.resumed_modes.append(mode_name or self._current_mode)

    def start_default_mode(self) -> None:
        self.resumed_modes.append("default")


class PluginRuntimeTest(unittest.TestCase):
    def test_lower_or_equal_priority_cannot_preempt(self) -> None:
        runtime = PluginRuntime()
        self.assertTrue(runtime.try_begin_action("tomato_clock", PRIORITY_SESSION))
        self.assertFalse(runtime.try_begin_action("music_dance", PRIORITY_BACKGROUND))
        self.assertFalse(runtime.try_begin_action("other_session", PRIORITY_SESSION))
        self.assertEqual(runtime.action_owner(), "tomato_clock")
        self.assertEqual(runtime.priority(), PRIORITY_SESSION)

    def test_higher_priority_preempts_safely_when_old_callback_ends_action(self) -> None:
        runtime = PluginRuntime()
        events: list[str] = []

        def old_preempted() -> None:
            events.append(f"during={runtime.action_owner()}")
            # 旧回调再调 end_action(old_owner) 不能误释放新锁
            runtime.end_action("music_dance")
            events.append(f"after={runtime.action_owner()}")

        self.assertTrue(
            runtime.try_begin_action("music_dance", PRIORITY_BACKGROUND, on_preempted=old_preempted)
        )
        self.assertTrue(runtime.try_begin_action("side_hide", PRIORITY_QUIET_MODE, quiet=True))
        self.assertEqual(events, ["during=side_hide", "after=side_hide"])
        self.assertEqual(runtime.action_owner(), "side_hide")
        self.assertTrue(runtime.quiet_active())

    def test_quiet_listeners_and_same_owner_updates(self) -> None:
        runtime = PluginRuntime()
        transitions: list[bool] = []
        runtime.add_quiet_listener(transitions.append)

        self.assertTrue(runtime.try_begin_action("music_dance", PRIORITY_BACKGROUND))
        self.assertEqual(transitions, [])
        self.assertTrue(runtime.try_begin_action("side_hide", PRIORITY_QUIET_MODE, quiet=True))
        runtime.end_action("music_dance")
        self.assertTrue(runtime.quiet_active())
        runtime.end_action("side_hide")
        self.assertFalse(runtime.quiet_active())
        self.assertEqual(transitions, [True, False])

        transitions.clear()
        self.assertTrue(runtime.try_begin_action("side_hide", PRIORITY_BACKGROUND, quiet=False))
        self.assertTrue(runtime.try_begin_action("side_hide", PRIORITY_QUIET_MODE, quiet=True))
        self.assertEqual(runtime.priority(), PRIORITY_QUIET_MODE)
        self.assertEqual(transitions, [True])


class PluginHostAndLoaderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])
        cls._tmpdir = tempfile.TemporaryDirectory()
        cls._frame_path = Path(cls._tmpdir.name) / "frame_000_10.png"
        pix = QPixmap(8, 8)
        pix.fill()
        assert pix.save(str(cls._frame_path), "PNG")

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmpdir.cleanup()

    def _build_host(self):
        runtime = PluginRuntime()
        director = _FakeDirector("normal")
        state = {"automated": False, "blocking": False, "mas_start": 0, "mas_stop": 0, "am_int": 0, "idle": 0}
        window = SimpleNamespace(
            pixmaps=[],
            rect=QRect(100, 120, 200, 200),
            set_pixmap=lambda p: window.pixmaps.append(p),
            geometry=lambda: QRect(window.rect),
            move=lambda x, y: window.rect.moveTo(x, y),
            screen=lambda: None,
            automated_action_active=lambda: state["automated"],
            on_playback_idle=lambda: state.__setitem__("idle", state["idle"] + 1),
        )
        mode_autoswitch = SimpleNamespace(
            start=lambda: state.__setitem__("mas_start", state["mas_start"] + 1),
            stop=lambda: state.__setitem__("mas_stop", state["mas_stop"] + 1),
        )
        auto_move = SimpleNamespace(interrupt=lambda: state.__setitem__("am_int", state["am_int"] + 1))
        single_player = SimpleNamespace(blocks_interaction=lambda: state["blocking"])
        catalog = _FakeCatalog(
            {
                ("side_hide_left_main", "normal"): _phased_mode(self._frame_path, "side_hide_left_main"),
                ("side_hide_left_knock", "normal"): _phased_mode(self._frame_path, "side_hide_left_knock"),
            }
        )
        host = PluginHost(
            app=self.app,
            window=window,
            director=director,
            animation_catalog=catalog,
            default_mode="default",
            plugin_runtime=runtime,
            mode_autoswitch=mode_autoswitch,
            single_player=single_player,
            auto_move=auto_move,
        )
        return host, runtime, director, state

    def test_can_start_exclusive_and_balanced_lifecycle(self) -> None:
        host, runtime, director, state = self._build_host()
        self.assertTrue(host.can_start_exclusive())
        state["automated"] = True
        self.assertFalse(host.can_start_exclusive())
        state["automated"] = False
        state["blocking"] = True
        self.assertFalse(host.can_start_exclusive())
        state["blocking"] = False

        self.assertFalse(host.play_phased("side_hide", "side_hide_left_main"))
        self.assertTrue(host.try_begin_exclusive("side_hide", PRIORITY_QUIET_MODE, quiet=True))
        self.assertEqual((state["mas_stop"], state["am_int"]), (1, 1))
        self.assertTrue(host.play_phased("side_hide", "side_hide_left_main", loop_forever=True))
        self.assertTrue(host.play_phased("side_hide", "side_hide_left_knock", loop_forever=False))
        self.assertEqual(director.visual_override_depth, 1)

        host.end_exclusive("side_hide", resume_mode=True)
        self.assertEqual(director.visual_override_depth, 0)
        self.assertFalse(runtime.action_active())
        self.assertEqual((state["mas_start"], state["idle"]), (1, 1))
        self.assertEqual(director.resumed_modes, ["default"])

    def test_end_exclusive_without_resume_and_preemption_cleanup(self) -> None:
        host, runtime, director, state = self._build_host()
        host.try_begin_exclusive("side_hide", PRIORITY_SESSION)
        host.set_pointer_override("side_hide", on_click=lambda: None)
        host.play_phased("side_hide", "side_hide_left_main")
        self.assertTrue(host.has_pointer_override())

        preempted: list[bool] = []
        host.try_begin_exclusive("side_hide", PRIORITY_SESSION, on_preempted=lambda: preempted.append(True))
        self.assertTrue(runtime.try_begin_action("higher", PRIORITY_QUIET_MODE))
        self.assertEqual(preempted, [True])
        self.assertEqual(director.visual_override_depth, 0)
        self.assertFalse(host.has_pointer_override())

        runtime.end_action("higher")
        host.try_begin_exclusive("side_hide", PRIORITY_QUIET_MODE, quiet=True)
        host.play_phased("side_hide", "side_hide_left_main")
        host.end_exclusive("side_hide", resume_mode=False)
        self.assertEqual((director.visual_override_depth, state["mas_start"], state["idle"]), (0, 0, 0))

    def test_fallback_mode_and_visual_override_invariants(self) -> None:
        host, runtime, director, _ = self._build_host()
        self.assertTrue(runtime.try_begin_action("tomato_clock", PRIORITY_SESSION))
        director._current_mode = "study"
        self.assertFalse(host.try_begin_exclusive("music_dance", PRIORITY_BACKGROUND))
        self.assertEqual(host._fallback_mode, "default")
        self.assertTrue(host.try_begin_exclusive("side_hide", PRIORITY_QUIET_MODE, quiet=True))
        self.assertEqual(host._fallback_mode, "default")
        host.end_exclusive("side_hide", resume_mode=True)
        self.assertEqual(director.resumed_modes, ["default"])

        self.assertTrue(host.try_begin_exclusive("side_hide", PRIORITY_QUIET_MODE, quiet=True))
        with patch.object(host._phased_player, "play_forever", return_value=False):
            self.assertFalse(host.play_phased("side_hide", "side_hide_left_main", loop_forever=True))
        self.assertEqual(director.visual_override_depth, 0)

        self.assertTrue(host.play_phased("side_hide", "side_hide_left_main", loop_forever=True))
        host.stop_playback("side_hide")
        self.assertEqual(director.visual_override_depth, 0)
        host.end_exclusive("side_hide", resume_mode=False)
        self.assertEqual(director.visual_override_depth, 0)

    def test_setup_plugins_dispatches_v1_context_and_v2_host(self) -> None:
        received: list[tuple[str, object]] = []

        class V1Plugin:
            def __init__(self, context) -> None:
                received.append(("v1", context))

            def start(self) -> None:
                received.append(("v1_start", True))

        class V2Plugin:
            PLUGIN_API_VERSION = 2

            def __init__(self, host) -> None:
                received.append(("v2", host))

            def start(self) -> None:
                received.append(("v2_start", True))

        host, *_ = self._build_host()
        context = {"app": self.app}
        with patch("core.plugin_host.loader._load_plugin_creators", return_value=[V1Plugin, V2Plugin]):
            plugins = setup_plugins(context, host=host)

        self.assertEqual(len(plugins), 2)
        self.assertEqual(received[:2], [("v1", context), ("v2", host)])
        self.assertIn(("v1_start", True), received)
        self.assertIn(("v2_start", True), received)
        with patch("core.plugin_host.loader._load_plugin_creators", return_value=[V2Plugin]):
            with self.assertRaises(ValueError):
                setup_plugins(context)

    def test_phased_loop_entered_signal_and_host_token_invalidation(self) -> None:
        player = PhasedSequencePlayer(self.app)
        entered: list[bool] = []
        player.loop_entered.connect(lambda: entered.append(True))
        mode = _phased_mode(self._frame_path, "climb_left")
        self.assertTrue(player.play_forever(mode))
        player._on_clip_finished()  # start -> loop
        self.assertEqual(entered, [True])
        player._on_clip_finished()  # loop -> loop 不重复触发
        self.assertEqual(entered, [True])
        self.assertTrue(player.switch_to_loop(mode))  # switch_to_loop 不触发
        self.assertEqual(entered, [True])
        player.stop()

        host, *_ = self._build_host()
        self.assertTrue(host.try_begin_exclusive("side_hide", PRIORITY_QUIET_MODE, quiet=True))
        callbacks: list[str] = []
        self.assertTrue(
            host.play_phased(
                "side_hide",
                "side_hide_left_main",
                on_loop_entered=lambda: callbacks.append("first"),
            )
        )
        # 被新播放、finish_phased 或 stop_playback 取代后，旧 token 不得触发
        stale_token = host._playback_token
        self.assertTrue(
            host.play_phased(
                "side_hide",
                "side_hide_left_knock",
                on_loop_entered=lambda: callbacks.append("second"),
            )
        )
        host._playback_on_loop_entered = (stale_token, lambda: callbacks.append("stale"))
        host._on_phased_loop_entered()
        self.assertEqual(callbacks, [])

        self.assertTrue(
            host.play_phased(
                "side_hide",
                "side_hide_left_main",
                on_loop_entered=lambda: callbacks.append("third"),
            )
        )
        host._phased_player._on_clip_finished()
        self.assertEqual(callbacks, ["third"])
        host.finish_phased("side_hide")
        self.assertIsNone(host._playback_on_loop_entered)
        host.stop_playback("side_hide")
        host.end_exclusive("side_hide", resume_mode=False)


if __name__ == "__main__":
    unittest.main()
