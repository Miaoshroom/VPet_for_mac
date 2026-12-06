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
from PyQt6.QtGui import QColor, QPixmap
from PyQt6.QtWidgets import QApplication, QGraphicsDropShadowEffect

from core.app_paths import (
    acquire_pet_runtime_lock,
    is_pet_running,
    release_pet_runtime_lock,
)
from core.playback.clip import _FRAME_CACHE, Clip, Mode, clear_frame_cache
from core.playback.flipbook import FlipbookPlayer
from core.playback.phased_player_general import PhasedSequencePlayer
from core.plugin_host import (
    PRIORITY_BACKGROUND,
    PRIORITY_QUIET_MODE,
    PRIORITY_SESSION,
    PluginHost,
    PluginRuntime,
    setup_plugins,
)
from core.single_player import SinglePlayer


def _phased_mode(
    frame_path: Path,
    action_id: str,
    loop_intervals: tuple[int, ...] = (10,),
) -> Mode:
    def clip(phase: str, intervals: tuple[int, ...] = (10,)) -> Clip:
        return Clip((frame_path,) * len(intervals), intervals, action_id=action_id, phase=phase)

    return Mode(
        start=clip("start"),
        loop=clip("loop", loop_intervals),
        end=clip("end"),
        action_id=action_id,
    )


class _FakeCatalog:
    def __init__(
        self,
        modes: dict[tuple[str, str], Mode],
        singles: dict[tuple[str, str], Clip] | None = None,
    ) -> None:
        self._modes = modes
        self._singles = singles or {}

    def is_mode_available(self, action_id: str, pet_state: str, *, action_type=None) -> bool:
        return (action_id, pet_state) in self._modes

    def mode_for(self, action_id: str, pet_state: str) -> Mode:
        if (action_id, pet_state) not in self._modes:
            raise KeyError(action_id)
        return self._modes[(action_id, pet_state)]

    def is_single_available(self, action_id: str, pet_state: str) -> bool:
        return (action_id, pet_state) in self._singles

    def single_for(self, action_id: str, pet_state: str) -> Clip:
        if (action_id, pet_state) not in self._singles:
            raise KeyError(action_id)
        return self._singles[(action_id, pet_state)]


class _FakeDirector(QObject):
    pet_state_changed = pyqtSignal(str)
    interaction_finished = pyqtSignal()

    def __init__(self, state: str = "normal") -> None:
        super().__init__()
        self._state = state
        self._current_mode = "default"
        self.visual_override_depth = 0
        self.depth_history: list[int] = []
        self.stopped = 0
        self.resumed_modes: list[str] = []
        self.interaction_active = False

    def pet_state(self) -> str:
        return self._state

    def current_mode_name(self) -> str:
        return self._current_mode

    def is_mode_available(self, mode_name: str) -> bool:
        return True

    def is_interaction_active(self) -> bool:
        return self.interaction_active

    def begin_visual_override(self) -> None:
        self.visual_override_depth += 1
        self.depth_history.append(self.visual_override_depth)

    def end_visual_override(self) -> None:
        self.visual_override_depth = max(0, self.visual_override_depth - 1)
        self.depth_history.append(self.visual_override_depth)

    def stop(self) -> None:
        self.stopped += 1

    def stop_active_interaction(self, *, resume: bool = True) -> bool:
        self.interaction_active = False
        return True

    def end_interaction(self) -> None:
        self.interaction_active = False
        self.interaction_finished.emit()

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

    def _build_host(
        self,
        *,
        use_real_single_player: bool = False,
        extra_modes: dict[tuple[str, str], Mode] | None = None,
        singles: dict[tuple[str, str], Clip] | None = None,
    ):
        runtime = PluginRuntime()
        director = _FakeDirector("normal")
        state = {"automated": False, "blocking": False, "mas_start": 0, "mas_stop": 0, "am_int": 0, "idle": 0}
        window = SimpleNamespace(
            pixmaps=[],
            glows=[],
            rect=QRect(100, 120, 200, 200),
            set_pixmap=lambda p: window.pixmaps.append(p),
            set_pet_glow=lambda c, r: window.glows.append((c, r)),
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
        modes = {
            ("side_hide_left_main", "normal"): _phased_mode(self._frame_path, "side_hide_left_main"),
            ("side_hide_left_knock", "normal"): _phased_mode(self._frame_path, "side_hide_left_knock"),
        }
        if extra_modes:
            modes.update(extra_modes)
        catalog = _FakeCatalog(modes, singles=singles)
        if use_real_single_player:
            single_player = SinglePlayer(
                parent=self.app,
                director=director,
                window=window,
                animation_catalog=catalog,
            )
            self.addCleanup(single_player.stop)
        else:
            single_player = SimpleNamespace(blocks_interaction=lambda: state["blocking"])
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
        self.addCleanup(host._phased_player.stop)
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

    def test_play_single_owner_isolation_and_visual_override_depth(self) -> None:
        host_no_single, *_ = self._build_host(use_real_single_player=False)
        self.assertFalse(host_no_single.is_single_available("dance_single"))

        single_clip = Clip((self._frame_path,), (20,), action_id="dance_single", phase="single")
        eat_clip = Clip((self._frame_path,), (20,), action_id="eat", phase="single")
        host, runtime, director, _ = self._build_host(
            use_real_single_player=True,
            extra_modes={
                ("dance_music_1", "normal"): _phased_mode(self._frame_path, "dance_music_1", (125, 250, 125))
            },
            singles={("dance_single", "normal"): single_clip},
        )
        self.assertTrue(host.is_single_available("dance_single"))
        self.assertFalse(host.is_single_available("missing_single"))
        self.assertFalse(host.play_single("music_dance", "dance_single"))

        self.assertTrue(host.try_begin_exclusive("music_dance", PRIORITY_BACKGROUND))
        self.assertTrue(host.play_phased("music_dance", "dance_music_1"))
        self.assertEqual(director.visual_override_depth, 1)

        restarted: list[bool] = []
        self.assertTrue(
            host.play_single(
                "music_dance",
                "dance_single",
                on_finished=lambda: restarted.append(host.play_phased("music_dance", "dance_music_1")),
            )
        )
        self.assertEqual(host._single_owner, "music_dance")
        self.assertEqual(director.visual_override_depth, 1)

        host._single_player._player._on_tick()
        self.assertEqual(restarted, [True])
        self.assertIsNone(host._single_owner)
        self.assertEqual(director.visual_override_depth, 1)
        self.assertTrue(set(director.depth_history).issubset({0, 1}))

        # stop_playback 和抢占清理本插件自己的 single，但不误杀外部 single（如 eat_files）
        self.assertTrue(host.play_single("music_dance", "dance_single"))
        host.stop_playback("music_dance")
        self.assertFalse(host._single_player.is_active())
        self.assertIsNone(host._single_owner)
        self.assertEqual(director.visual_override_depth, 0)

        self.assertTrue(host._single_player.play(eat_clip, resume=False, interruptible=True))
        self.assertIsNone(host._single_owner)
        self.assertFalse(host.play_single("music_dance", "dance_single"))
        host.stop_playback("music_dance")
        self.assertTrue(host._single_player.is_active())

        self.assertTrue(host.try_begin_exclusive("side_hide", PRIORITY_QUIET_MODE, quiet=True))
        self.assertTrue(host._single_player.is_active())
        host._single_player.stop()
        host.end_exclusive("side_hide", resume_mode=False)

    def test_is_interaction_active_owner_and_sources(self) -> None:
        single_clip = Clip((self._frame_path,), (20,), action_id="dance_single", phase="single")
        eat_clip = Clip((self._frame_path,), (20,), action_id="eat", phase="single")
        host, _, director, _ = self._build_host(
            use_real_single_player=True,
            extra_modes={
                ("dance_music_1", "normal"): _phased_mode(self._frame_path, "dance_music_1")
            },
            singles={("dance_single", "normal"): single_clip},
        )
        self.assertFalse(host.is_interaction_active("music_dance"))

        self.assertTrue(host.try_begin_exclusive("music_dance", PRIORITY_BACKGROUND))
        self.assertTrue(host.play_single("music_dance", "dance_single"))
        self.assertFalse(host.is_interaction_active("music_dance"))
        self.assertTrue(host.is_interaction_active("other_plugin"))
        self.assertTrue(host.is_interaction_active())

        host.stop_playback("music_dance")
        self.assertFalse(host.is_interaction_active("music_dance"))

        director.interaction_active = True
        self.assertTrue(host.is_interaction_active("music_dance"))
        director.interaction_active = False

        self.assertTrue(host.play_phased("music_dance", "dance_music_1"))
        host.pause_for_interaction()
        self.assertEqual(host._interaction_paused_owner, "music_dance")
        self.assertTrue(host.is_interaction_active("music_dance"))
        host.resume_after_interaction()
        self.assertFalse(host.is_interaction_active("music_dance"))
        host.end_exclusive("music_dance", resume_mode=False)

        self.assertTrue(host._single_player.play(eat_clip, resume=False, interruptible=True))
        self.assertTrue(host.is_interaction_active("music_dance"))

    def test_pause_resume_for_interaction_and_director_deferral(self) -> None:
        single_clip = Clip((self._frame_path,), (20,), action_id="dance_single", phase="single")
        eat_clip = Clip((self._frame_path,), (20,), action_id="eat", phase="single")
        host, _, director, _ = self._build_host(
            use_real_single_player=True,
            extra_modes={
                ("dance_music_1", "normal"): _phased_mode(self._frame_path, "dance_music_1")
            },
            singles={("dance_single", "normal"): single_clip},
        )
        finished_events: list[bool] = []
        host.interaction_finished.connect(lambda: finished_events.append(True))

        # quiet 模式不受 pause_for_interaction 影响
        self.assertTrue(host.try_begin_exclusive("side_hide", PRIORITY_QUIET_MODE, quiet=True))
        self.assertTrue(host.play_phased("side_hide", "side_hide_left_main"))
        host.pause_for_interaction()
        self.assertFalse(host._phased_player.is_paused())
        self.assertIsNone(host._interaction_paused_owner)
        self.assertEqual(director.visual_override_depth, 1)
        host.end_exclusive("side_hide", resume_mode=False)

        # phased 暂停释放 visual_override，等 director.interaction_finished 后同步恢复
        self.assertTrue(host.try_begin_exclusive("music_dance", PRIORITY_BACKGROUND))
        self.assertTrue(host.play_phased("music_dance", "dance_music_1"))
        self.assertEqual(director.visual_override_depth, 1)
        stopped_before = director.stopped

        director.interaction_active = True
        host.pause_for_interaction()
        self.assertTrue(host._phased_player.is_paused())
        self.assertEqual(director.visual_override_depth, 0)
        self.assertEqual(host._interaction_paused_owner, "music_dance")

        host.resume_after_interaction()
        self.assertTrue(host._phased_player.is_paused())
        self.assertEqual(director.visual_override_depth, 0)
        self.assertEqual(finished_events, [])

        director.end_interaction()
        self.assertFalse(host._phased_player.is_paused())
        self.assertEqual(director.visual_override_depth, 1)
        self.assertEqual(director.stopped, stopped_before + 1)
        self.assertIsNone(host._interaction_paused_owner)
        self.assertEqual(finished_events, [True])

        # director 非互动时（如外部 single 结束后）立即恢复
        finished_events.clear()
        host.pause_for_interaction()
        self.assertTrue(host._single_player.play(eat_clip, resume=False, interruptible=True))
        host.resume_after_interaction()
        self.assertTrue(host._phased_player.is_paused())
        self.assertEqual(finished_events, [])
        host._single_player.stop()
        host.resume_after_interaction()
        self.assertFalse(host._phased_player.is_paused())
        self.assertEqual(director.visual_override_depth, 1)
        self.assertEqual(finished_events, [True])

        # play_single 暂停/恢复保持 visual_override_depth 平衡（1 -> 0 -> 1）
        director.depth_history.clear()
        self.assertTrue(host.play_single("music_dance", "dance_single"))
        self.assertEqual(director.visual_override_depth, 1)
        host.pause_for_interaction()
        self.assertTrue(host._single_player.is_paused())
        self.assertEqual(director.visual_override_depth, 0)
        host.resume_after_interaction()
        self.assertTrue(host._single_player.is_active())
        self.assertFalse(host._single_player.is_paused())
        self.assertEqual(director.visual_override_depth, 1)
        self.assertTrue(set(director.depth_history).issubset({0, 1}))

        # 互动进行中释放独占权，_resume_director_mode 不得覆盖当前互动
        director.resumed_modes.clear()
        director.interaction_active = True
        host.end_exclusive("music_dance", resume_mode=True)
        self.assertEqual(director.resumed_modes, [])

    def test_playback_loop_progress_across_phases_and_stop(self) -> None:
        host, *_ = self._build_host(
            extra_modes={
                ("dance_music_1", "normal"): _phased_mode(
                    self._frame_path, "dance_music_1", (125, 250, 125)
                )
            }
        )
        self.assertIsNone(host.playback_loop_progress("music_dance"))

        self.assertTrue(host.try_begin_exclusive("music_dance", PRIORITY_BACKGROUND))
        self.assertTrue(host.play_phased("music_dance", "dance_music_1"))

        self.assertIsNone(host.playback_loop_progress("other_owner"))
        self.assertIsNone(host.playback_loop_progress("music_dance"))  # start 阶段

        host._phased_player._on_clip_finished()  # -> loop
        progress = host.playback_loop_progress("music_dance")
        self.assertIsNotNone(progress)
        assert progress is not None
        self.assertEqual(progress[1], 500)
        self.assertGreaterEqual(progress[0], 0)

        host.stop_playback("music_dance")
        self.assertIsNone(host.playback_loop_progress("music_dance"))
        host.end_exclusive("music_dance", resume_mode=False)

    def test_host_single_progress_and_pause_isolation(self) -> None:
        single_clip = Clip((self._frame_path,) * 2, (200, 200), action_id="dance_single", phase="single")
        eat_clip = Clip((self._frame_path,), (100,), action_id="eat", phase="single")
        host, *_ = self._build_host(use_real_single_player=True, singles={("dance_single", "normal"): single_clip})
        self.assertTrue(host.try_begin_exclusive("music_dance", PRIORITY_BACKGROUND))

        self.assertTrue(host.play_single("music_dance", "dance_single"))
        self.assertEqual(host._single_player._player._timer.interval(), 200)
        self.assertEqual(host.playback_loop_progress("music_dance")[1], 400)
        self.assertIsNone(host.playback_loop_progress("other_owner"))

        # 互动暂停期间 play_single 被暂停，外部 single（eat_clip）不受插件进度读取影响
        host.pause_for_interaction()
        self.assertTrue(host._single_player.play(eat_clip, resume=False, interruptible=True))
        self.assertIsNone(host.playback_loop_progress("music_dance"))

        host._single_player._player._on_tick()
        host.resume_after_interaction()
        self.assertEqual(host.playback_loop_progress("music_dance")[1], 400)
        host.end_exclusive("music_dance", resume_mode=False)

    def test_pet_glow_ownership_pause_cleanup_and_display_effect(self) -> None:
        from ui.pet_display import PetDisplay

        host, runtime, _, _ = self._build_host(
            extra_modes={
                ("dance_music_1", "normal"): _phased_mode(self._frame_path, "dance_music_1")
            }
        )
        glow_color = QColor(120, 200, 255, 180)
        self.assertFalse(host.set_pet_glow("music_dance", glow_color, 12.0))

        self.assertTrue(host.try_begin_exclusive("music_dance", PRIORITY_BACKGROUND))
        self.assertTrue(host.play_phased("music_dance", "dance_music_1"))
        self.assertFalse(host.set_pet_glow("other_owner", glow_color, 12.0))
        self.assertFalse(host.set_pet_glow("music_dance", glow_color, True))
        self.assertFalse(host.set_pet_glow("music_dance", glow_color, float("nan")))

        self.assertTrue(host.set_pet_glow("music_dance", glow_color, 12.0))
        self.assertEqual(host._window.glows[-1], (glow_color, 12.0))

        # 互动暂停自动清光且暂停期拒绝写光，恢复后可再次写光
        host.pause_for_interaction()
        self.assertEqual(host._window.glows[-1], (None, 0.0))
        self.assertFalse(host.set_pet_glow("music_dance", glow_color, 12.0))
        host.resume_after_interaction()
        self.assertTrue(host.set_pet_glow("music_dance", glow_color, 14.0))

        # 被高优先级抢占自动清光
        self.assertTrue(runtime.try_begin_action("side_hide", PRIORITY_QUIET_MODE, quiet=True))
        self.assertEqual(host._window.glows[-1], (None, 0.0))
        runtime.end_action("side_hide")

        # end_exclusive 自动清光
        self.assertTrue(host.try_begin_exclusive("music_dance", PRIORITY_BACKGROUND))
        self.assertTrue(host.set_pet_glow("music_dance", glow_color, 10.0))
        host.end_exclusive("music_dance", resume_mode=False)
        self.assertEqual(host._window.glows[-1], (None, 0.0))

        # PetDisplay.set_glow 复用效果实例并干净卸载
        display = PetDisplay(SimpleNamespace(rows=1, cols=1), dev_mode=False)
        self.addCleanup(display.deleteLater)
        display.set_glow(glow_color, 12.0)
        first_effect = display.graphicsEffect()
        self.assertIsInstance(first_effect, QGraphicsDropShadowEffect)
        display.set_glow(QColor(255, 100, 180, 200), 15.0)
        self.assertIs(display.graphicsEffect(), first_effect)
        self.assertEqual(first_effect.blurRadius(), 15.0)
        display.set_glow(None)
        self.assertIsNone(display.graphicsEffect())

    def test_host_single_external_clock_pause_isolation_against_eat_clip(self) -> None:
        single_clip = Clip((self._frame_path,) * 2, (200, 200), action_id="dance_single", phase="single")
        eat_clip = Clip((self._frame_path,) * 2, (100, 100), action_id="eat", phase="single")
        host, *_ = self._build_host(
            use_real_single_player=True,
            singles={("dance_single", "normal"): single_clip},
        )
        single_player = host._single_player

        self.assertTrue(host.try_begin_exclusive("music_dance", PRIORITY_BACKGROUND))
        self.assertTrue(host.play_single("music_dance", "dance_single", external_clock=True))
        self.assertTrue(single_player._player.is_external_clock())
        self.assertTrue(host.sync_playback_elapsed_ms("music_dance", 210.0))
        self.assertEqual(single_player._player._index, 1)

        # 互动暂停期间外部 eat_clip 走 QTimer，music_dance 同步调用绝不能污染 eat_clip
        host.pause_for_interaction()
        self.assertFalse(single_player._player.is_external_clock())
        self.assertTrue(single_player.play(eat_clip, resume=False, interruptible=True))
        self.assertFalse(single_player._player.is_external_clock())
        self.assertTrue(single_player._player._timer.isActive())
        self.assertFalse(host.sync_playback_elapsed_ms("music_dance", 150.0))
        self.assertEqual(single_player._player._index, 0)

        single_player._player._on_tick()
        single_player._player._on_tick()
        host.resume_after_interaction()
        self.assertTrue(single_player._player.is_external_clock())

        # _finish() 在 on_finished 回调前必须复位 external_clock
        seen_ext_in_cb: list[bool] = []
        host.stop_playback("music_dance")
        self.assertTrue(
            host.play_single(
                "music_dance",
                "dance_single",
                external_clock=True,
                on_finished=lambda: seen_ext_in_cb.append(single_player._player.is_external_clock()),
            )
        )
        self.assertTrue(host.sync_playback_elapsed_ms("music_dance", 400.0))
        self.assertEqual(seen_ext_in_cb, [False])
        host.end_exclusive("music_dance", resume_mode=False)

    def test_notify_plugin_state_changed_syncs_custom_panel(self) -> None:
        host, *_ = self._build_host()
        synced: list[bool] = []
        host._window._sync_custom_panel = lambda: synced.append(True)
        host.notify_plugin_state_changed()
        self.assertEqual(synced, [True])

    def test_loader_skips_missing_plugin_entry_but_raises_internal_import_error(self) -> None:
        import json
        from core.plugin_host import loader

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            loader_cfg = tmp / "plugin_loader.json"
            plugins_dir = tmp / "plugins"
            (plugins_dir / "present_pkg").mkdir(parents=True)
            (plugins_dir / "present_pkg" / "plugin.py").write_text("", encoding="utf-8")
            (plugins_dir / "broken_plugin.py").write_text("", encoding="utf-8")

            class PresentPkgPlugin:
                pass

            loader_cfg.write_text(
                json.dumps({"plugins": ["deleted_plugin", "present_pkg"]}),
                encoding="utf-8",
            )
            with (
                patch.object(loader, "PLUGINS", plugins_dir),
                patch.object(loader, "config_path", return_value=loader_cfg),
                patch.object(
                    loader.importlib,
                    "import_module",
                    return_value=SimpleNamespace(PresentPkgPlugin=PresentPkgPlugin),
                ) as import_mock,
            ):
                creators = loader._load_plugin_creators()
            self.assertEqual(creators, [PresentPkgPlugin])
            import_mock.assert_called_once_with("plugins.present_pkg.plugin")

            loader_cfg.write_text(json.dumps({"plugins": ["broken_plugin"]}), encoding="utf-8")
            with (
                patch.object(loader, "PLUGINS", plugins_dir),
                patch.object(loader, "config_path", return_value=loader_cfg),
                patch.object(
                    loader.importlib,
                    "import_module",
                    side_effect=ImportError("internal missing dep"),
                ),
            ):
                with self.assertRaises(ImportError):
                    loader._load_plugin_creators()


class PlaybackSpeedAndProgressTest(unittest.TestCase):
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

    def test_flipbook_elapsed_ms_stopped_and_interpolated_with_hold_frame(self) -> None:
        player = FlipbookPlayer(self.app)
        self.addCleanup(player.stop)
        clip = Clip((self._frame_path,) * 3, (125, 250, 125))
        self.assertEqual(player.elapsed_ms(), 0)

        now = [100.0]
        with patch("core.playback.flipbook.time.monotonic", side_effect=lambda: now[0]):
            player.play(clip, loop=False)
            self.assertEqual(player._timer.interval(), 125)
            self.assertGreater(player._frame_started_at, 0.0)
            now[0] = 100.060
            self.assertEqual(player.elapsed_ms(), 60)

            # 进入 250ms 保持帧，按真实耗时插值
            now[0] = 100.125
            player._on_tick()
            self.assertEqual(player._index, 1)
            self.assertEqual(player._timer.interval(), 250)
            now[0] = 100.225  # +100ms
            self.assertEqual(player.elapsed_ms(), 125 + 100)

            # 超出当前帧延时时钳制到 frame_ms=250
            now[0] = 100.600
            self.assertEqual(player.elapsed_ms(), 125 + 250)

        player.stop()
        self.assertEqual(player._frame_started_at, 0.0)
        self.assertEqual(player.elapsed_ms(), 0)

    def test_phased_player_loop_progress_and_switch_to_loop_preservation(self) -> None:
        player = PhasedSequencePlayer(self.app)
        self.addCleanup(player.stop)
        mode1 = _phased_mode(self._frame_path, "dance_music_1", (125, 250, 125))
        mode2 = _phased_mode(self._frame_path, "dance_music_2", (125, 125, 250))

        self.assertIsNone(player.loop_progress())  # idle
        finished: list[bool] = []
        self.assertTrue(player.play(mode1, loop_count=3, on_finished=lambda: finished.append(True)))
        self.assertIsNone(player.loop_progress())  # start

        player._on_clip_finished()  # start -> loop (_loop_left=3)
        progress = player.loop_progress()
        self.assertIsNotNone(progress)
        assert progress is not None
        self.assertEqual(progress[1], 500)

        self.assertTrue(player.pause())
        self.assertIsNone(player.loop_progress())  # paused
        self.assertTrue(player.resume())
        self.assertIsNotNone(player.loop_progress())

        # 有限循环切变体：保留剩余 _loop_left 与 _loop_forever=False
        player._on_clip_finished()  # _loop_left: 3 -> 2
        self.assertTrue(player.switch_to_loop(mode2))
        self.assertEqual(player._loop_left, 2)
        self.assertFalse(player._loop_forever)
        player._on_clip_finished()  # _loop_left: 2 -> 1
        self.assertEqual(player._phase, "loop")
        player._on_clip_finished()  # _loop_left: 1 -> 0 -> end
        self.assertEqual(player._phase, "end")
        self.assertIsNone(player.loop_progress())  # end
        player._on_clip_finished()  # end -> finished
        self.assertEqual(finished, [True])
        self.assertIsNone(player.loop_progress())

        # 无限循环切变体：保留 _loop_forever=True
        self.assertTrue(player.play_forever(mode1))
        player._on_clip_finished()  # start -> loop
        self.assertTrue(player.switch_to_loop(mode2))
        self.assertTrue(player._loop_forever)
        self.assertEqual(player._loop_left, 0)
        player._on_clip_finished()
        self.assertEqual(player._phase, "loop")
        player.stop()

    def test_process_lock_lifecycle_and_clear_frame_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            lock_path = Path(tmpdir) / "pet.lock"
            self.assertFalse(is_pet_running(lock_path))
            fd = acquire_pet_runtime_lock(lock_path)
            self.assertIsNotNone(fd)
            assert fd is not None
            try:
                self.assertFalse(os.get_inheritable(fd))
                self.assertTrue(is_pet_running(lock_path))
                self.assertIsNone(acquire_pet_runtime_lock(lock_path))
            finally:
                release_pet_runtime_lock(fd)
            self.assertFalse(is_pet_running(lock_path))

            fd_reacquired = acquire_pet_runtime_lock(lock_path)
            self.assertIsNotNone(fd_reacquired)
            release_pet_runtime_lock(fd_reacquired)
            self.assertFalse(is_pet_running(lock_path))

            clear_frame_cache()
            self.assertEqual(len(_FRAME_CACHE), 0)
            frame_path = Path(tmpdir) / "cache_test_000_10.png"
            pix = QPixmap(8, 8)
            pix.fill()
            assert pix.save(str(frame_path), "PNG")
            Clip((frame_path,), (10,)).frame(0)
            self.assertGreater(len(_FRAME_CACHE), 0)
            clear_frame_cache()
            self.assertEqual(len(_FRAME_CACHE), 0)

    def test_single_player_progress_pause_resume_and_finish_reset_order(self) -> None:
        sp = SinglePlayer(parent=self.app, director=_FakeDirector("normal"), window=SimpleNamespace(set_pixmap=lambda _p: None), animation_catalog=_FakeCatalog({}))
        self.addCleanup(sp.stop)
        clip1 = Clip((self._frame_path,) * 2, (200, 200), action_id="dance_single", phase="single")
        clip2 = Clip((self._frame_path,), (200,), action_id="dance_single_2", phase="single")
        other_clip = Clip((self._frame_path,), (100,), action_id="eat", phase="single")

        now = [200.0]
        with patch("core.playback.flipbook.time.monotonic", side_effect=lambda: now[0]):
            self.assertTrue(sp.play(clip1, resume=False, interruptible=True))
            self.assertEqual(sp._player._timer.interval(), 200)
            now[0] = 200.080
            self.assertEqual(sp.progress(), (80, 400))
            sp.stop()
            self.assertIsNone(sp.progress())

            self.assertTrue(sp.play(clip1, resume=False, interruptible=True))
            self.assertTrue(sp.pause())
            self.assertIsNone(sp.progress())

            self.assertTrue(sp.play(other_clip, resume=False, interruptible=True))
            self.assertEqual(sp._player._timer.interval(), 100)
            sp._player._on_tick()

            self.assertTrue(sp.resume())
            self.assertEqual(sp._player._timer.interval(), 200)
            self.assertTrue(sp.replay_current_action())
            self.assertEqual(sp._player._timer.interval(), 200)
            sp.stop()

        # _finish() 先复位 _player 状态再调用 on_finished()
        continued: list[bool] = []
        self.assertTrue(
            sp.play(
                clip2,
                on_finished=lambda: continued.append(sp.play(clip1, resume=False, interruptible=True)),
                resume=False, interruptible=True,
            )
        )
        sp._player._on_tick()
        self.assertEqual(continued, [True])
        sp.stop()

    def test_flipbook_external_clock_bisect_and_non_loop_finish_order(self) -> None:
        player = FlipbookPlayer(self.app)
        self.addCleanup(player.stop)
        clip = Clip((self._frame_path,) * 3, (125, 250, 125))
        frames: list[object] = []
        finished_state: list[tuple[bool, bool]] = []
        player.frame_changed.connect(frames.append)
        player.finished.connect(
            lambda: finished_state.append((player.is_playing(), player._clip is None))
        )

        player.set_external_clock(True)
        player.play(clip, loop=False)
        self.assertTrue(player.is_playing())
        self.assertFalse(player._timer.isActive())
        self.assertEqual(player.clip_duration_ms(), 500)
        self.assertEqual(len(frames), 1)

        # bisect_right 仅在跨帧边界时发射 frame_changed
        self.assertTrue(player.sync_elapsed_ms(124.9))
        self.assertEqual((player._index, len(frames), player.elapsed_ms()), (0, 1, 125))
        self.assertTrue(player.sync_elapsed_ms(125.0))
        self.assertEqual((player._index, len(frames)), (1, 2))
        self.assertTrue(player.sync_elapsed_ms(375.0))
        self.assertEqual((player._index, len(frames)), (2, 3))

        for bad in (True, float("nan"), float("inf")):
            self.assertFalse(player.sync_elapsed_ms(bad))

        # 非循环到达 duration 时必须先 stop() 再 emit finished
        self.assertTrue(player.sync_elapsed_ms(500.0))
        self.assertEqual(finished_state, [(False, True)])
        self.assertTrue(player.is_external_clock())

        # 循环模式按 duration 取模回绕，负值钳制至 0；切回非外部时钟立即恢复 QTimer
        player.play(clip, loop=True)
        self.assertTrue(player.sync_elapsed_ms(-10.0))
        self.assertEqual((player._index, player.elapsed_ms()), (0, 0))
        self.assertTrue(player.sync_elapsed_ms(630.0))  # 630 % 500 = 130 -> frame 1
        self.assertEqual((player._index, player.elapsed_ms()), (1, 130))
        player.set_external_clock(False)
        self.assertTrue(player.is_playing())
        self.assertTrue(player._timer.isActive())

    def test_phased_player_external_loop_clock_auto_teardown_across_phases(self) -> None:
        player = PhasedSequencePlayer(self.app)
        self.addCleanup(player.stop)
        mode = _phased_mode(self._frame_path, "dance_music_1", (125, 250, 125))
        mode2 = _phased_mode(self._frame_path, "dance_music_2", (200, 300))

        self.assertTrue(player.play(mode, loop_count=1, external_loop_clock=True))
        self.assertFalse(player._player.is_external_clock())  # start 使用 QTimer
        self.assertTrue(player._player._timer.isActive())

        player._on_clip_finished()  # start -> loop
        self.assertTrue(player._player.is_external_clock())
        self.assertFalse(player._player._timer.isActive())
        self.assertTrue(player.switch_to_loop(mode2))
        self.assertTrue(player._player.is_external_clock())
        self.assertTrue(player.sync_loop_elapsed_ms(200.0))
        self.assertEqual(player.loop_progress(), (200, 500))

        # loop 播完自动进入 end：必须关闭 external_clock 并恢复 QTimer
        self.assertTrue(player.sync_loop_elapsed_ms(500.0))
        self.assertEqual(player._phase, "end")
        self.assertFalse(player._player.is_external_clock())
        self.assertTrue(player._player._timer.isActive())
        player.stop()

        # finish() 从 loop 提前收尾同样自动关闭 external_clock
        self.assertTrue(player.play_forever(mode, external_loop_clock=True))
        player._on_clip_finished()  # start -> loop
        self.assertTrue(player._player.is_external_clock())
        self.assertTrue(player.finish())
        self.assertEqual(player._phase, "end")
        self.assertFalse(player._player.is_external_clock())
        self.assertTrue(player._player._timer.isActive())
        player.stop()
        self.assertFalse(player._external_loop_clock)
        self.assertFalse(player._player.is_external_clock())


if __name__ == "__main__":
    unittest.main()
