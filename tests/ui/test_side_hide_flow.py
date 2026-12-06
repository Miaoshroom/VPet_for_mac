from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = next(path for path in Path(__file__).resolve().parents if (path / "main.py").is_file())
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PyQt6.QtCore import QEvent, QMimeData, QPoint, QPointF, QRect, QUrl, Qt
from PyQt6.QtGui import QDragEnterEvent, QDropEvent, QMouseEvent, QPixmap
from PyQt6.QtWidgets import QApplication

from core.animation import PetAnimationDirector, PressHoldAnimator
from core.auto_move import AutoMoveController
from core.interaction_map import load_interaction_map
from core.mode_autoswitch import ModeAutoSwitch
from core.playback.catalog import ActionSpec, AnimationCatalog
from core.playback.clip import Clip
from core.plugin_host import PluginHost, PluginRuntime
from core.single_autoswitch import SingleAutoSwitch
from core.single_player import SinglePlayer
from editor.tabs.plugins import _discover_plugins
from plugins.music_dance import AudioSample, MusicDancePlugin
from plugins.show_sticker import ShowStickerPlugin
from plugins.side_hide import (
    STATE_DESCENDING,
    STATE_ENTERING,
    STATE_EXITING,
    STATE_HIDING_KNOCK,
    STATE_HIDING_MAIN,
    STATE_IDLE,
    SideHidePlugin,
)
from plugins.tomato_clock.plugin import TomatoClockPlugin
from ui.pet_window import PetWindow


def _clip(frame_path: Path, action_id: str, phase: str) -> Clip:
    return Clip((frame_path,), (15,), action_id=action_id, phase=phase)


def _entry(frame_path: Path, action_id: str, kind: str) -> dict:
    if kind == "phased":
        return {p: {"01": {"main": _clip(frame_path, action_id, p)}} for p in ("start", "loop", "end")}
    return {kind: {"01": {"main": _clip(frame_path, action_id, kind)}}}


class _FakeScreen:
    def __init__(self, geom: QRect, avail: QRect) -> None:
        self._geom, self._avail = QRect(geom), QRect(avail)

    def geometry(self) -> QRect:
        return QRect(self._geom)

    def availableGeometry(self) -> QRect:
        return QRect(self._avail)


def _wait_until(app: QApplication, predicate, timeout_ms: int = 800) -> bool:
    deadline = time.monotonic() + timeout_ms / 1000.0
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    app.processEvents()
    return bool(predicate())


class SideHideFlowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])
        cls._tmpdir = tempfile.TemporaryDirectory()
        cls._frame_path = Path(cls._tmpdir.name) / "pet_000_15.png"
        pix = QPixmap(200, 200)
        pix.fill(Qt.GlobalColor.white)
        assert pix.save(str(cls._frame_path), "PNG")

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmpdir.cleanup()

    def _build_catalog(self) -> AnimationCatalog:
        all_states = ("happy", "normal", "poor_condition", "ill")
        non_ill = ("happy", "normal", "poor_condition")
        action_defs = [
            ("default", "默认", "loop", all_states),
            ("state_one", "待机一", "loop", all_states),
            ("raise_raised_static", "提起", "phased", all_states),
            ("touch_head", "摸头", "phased", all_states),
            ("pinch", "捏脸", "phased", all_states),
            ("touch_body_turn", "摸身体转圈", "phased", all_states),
            ("touch_body_shy", "摸身体害羞", "phased", all_states),
            ("touch_body_happy", "摸身体高兴", "phased", all_states),
            ("walk_left", "向左走", "phased", all_states),
            ("yawning", "打哈欠", "single", all_states),
            ("dance_music_1", "音乐舞1", "phased", non_ill),
            ("dance_music_2", "音乐舞2", "phased", non_ill),
            ("dance_kawaii", "可爱舞", "phased", non_ill),
            ("dance_single", "单次舞", "single", non_ill),
            ("work_penspining", "转笔", "phased", non_ill),
            ("side_hide_left_main", "左侧藏起", "phased", non_ill),
            ("side_hide_left_knock", "左侧藏起敲敲", "phased", non_ill),
            ("side_hide_right_main", "右侧藏起", "phased", non_ill),
            ("side_hide_right_knock", "右侧藏起敲敲", "phased", non_ill),
            ("climb_left", "左侧爬墙", "phased", non_ill),
            ("climb_right", "右侧爬墙", "phased", non_ill),
        ]
        clips = {aid: {st: _entry(self._frame_path, aid, kind) for st in states} for aid, _, kind, states in action_defs}
        specs = {aid: ActionSpec(id=aid, title=title, type=kind) for aid, title, kind, _ in action_defs}
        return AnimationCatalog(clips, specs)

    def _build_env(self, *, side_hide_settings: dict | None = None):
        catalog = self._build_catalog()
        modes = {k: catalog.mode_for(k, "normal") for k in ("default", "state_one", "raise_raised_static")}
        rm = modes["raise_raised_static"]
        director = PetAnimationDirector(
            modes=modes,
            default_mode="default",
            interactions={"raise_raised_static": PressHoldAnimator(rm.start, rm.loop, rm.end)},
            default_interaction="raise_raised_static",
            animation_catalog=catalog,
            pet_state="normal",
        )
        director.start_default_mode()

        runtime = PluginRuntime()
        win_ref: list[PetWindow] = []
        blocked = lambda: runtime.action_active() or (win_ref[0].automated_action_active() if win_ref else False)
        mode_autoswitch = ModeAutoSwitch(
            self.app, director, interval_min_ms=60_000, interval_max_ms=120_000,
            mode_ids=("default", "state_one"), action_blocked=blocked,
        )
        with patch("ui.pet_window.dev_mode_from_json", return_value=False):
            win = PetWindow(
                director, QPixmap(str(self._frame_path)),
                interaction_map=load_interaction_map(set(catalog.action_ids())),
                mode_titles={"default": "默认", "state_one": "待机一"},
                mode_autoswitch_enabled=mode_autoswitch.is_enabled,
                on_toggle_mode_autoswitch=mode_autoswitch.set_enabled,
                action_blocked=runtime.action_active,
                animation_catalog=catalog, max_side=200,
            )
        win_ref.append(win)
        director.set_pet_state(win.save_game().pet_state.suggested_visual_state())
        win.resize(200, 200)
        win.move(500, 300)
        win.show()
        self.app.processEvents()

        single_player = SinglePlayer(parent=self.app, director=director, window=win, animation_catalog=catalog)
        win.set_single_player(single_player)
        win.set_single_active_callback(single_player.blocks_interaction)
        single_autoswitch = SingleAutoSwitch(
            parent=self.app, director=director, interval_min_ms=60_000, interval_max_ms=120_000,
            mode_ids=("yawning",), action_blocked=blocked, single_player=single_player,
            animation_catalog=catalog, mode_autoswitch_timer=mode_autoswitch,
        )
        auto_move = AutoMoveController(
            parent=self.app, director=director, window=win, action_blocked=blocked,
            single_autoswitch=single_autoswitch, mode_autoswitch=mode_autoswitch,
            single_active=single_player.is_active,
        )
        win.set_auto_move_interrupt_callback(auto_move.interrupt)
        win.set_auto_move_active_callback(auto_move.is_active)

        fake_screen = _FakeScreen(QRect(0, 0, 1440, 900), QRect(0, 25, 1440, 845))
        win.screen = lambda: fake_screen
        host = PluginHost(
            app=self.app, window=win, director=director, animation_catalog=catalog,
            default_mode="default", plugin_runtime=runtime, mode_autoswitch=mode_autoswitch,
            single_player=single_player, auto_move=auto_move,
        )
        win.set_plugin_host(host)
        side_hide = SideHidePlugin(host, settings=side_hide_settings)

        def cleanup() -> None:
            side_hide.shutdown()
            auto_move.shutdown()
            mode_autoswitch.stop()
            single_autoswitch.stop()
            single_player.stop()
            director.stop()
            win.close()
            self.app.processEvents()

        self.addCleanup(cleanup)
        return {
            "catalog": catalog, "director": director, "runtime": runtime, "win": win,
            "host": host, "side_hide": side_hide, "mode_autoswitch": mode_autoswitch,
            "single_player": single_player, "single_autoswitch": single_autoswitch,
            "auto_move": auto_move, "screen": fake_screen,
        }

    def _mouse(self, etype: QEvent.Type, local_pos: QPoint, global_pos: QPoint,
               button: Qt.MouseButton, buttons: Qt.MouseButton) -> QMouseEvent:
        return QMouseEvent(etype, QPointF(local_pos), QPointF(global_pos), button, buttons, Qt.KeyboardModifier.NoModifier)

    def _drag_seq(self, win: PetWindow, local_pos: QPoint, deltas: list[QPoint], *, release: bool = True) -> QPoint:
        start_global = win.pos() + local_pos
        win.mousePressEvent(self._mouse(QEvent.Type.MouseButtonPress, local_pos, start_global, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton))
        last_global = start_global
        for d in deltas:
            last_global = start_global + d
            win.mouseMoveEvent(self._mouse(QEvent.Type.MouseMove, local_pos, last_global, Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton))
        if release:
            win.mouseReleaseEvent(self._mouse(QEvent.Type.MouseButtonRelease, local_pos, last_global, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton))
        self.app.processEvents()
        return start_global

    def _drag_pet_to(self, win: PetWindow, target_pos: QPoint, *, wait_enter: bool = True) -> None:
        self._drag_seq(win, QPoint(100, 72), [target_pos - win.pos()])
        if wait_enter:
            self.assertTrue(_wait_until(self.app, lambda: not win._director.is_interaction_active()))

    def test_drag_to_left_and_right_edges_waits_for_raise_end_then_snaps(self) -> None:
        env = self._build_env()
        win, director, runtime, side_hide = env["win"], env["director"], env["runtime"], env["side_hide"]

        # 拖住进入 loop 后再松手：先播完 raise.end（保持松手位置不提前出屏），再吸附进贴墙
        start_g = self._drag_seq(win, QPoint(100, 72), [QPoint(8, 280) - win.pos()], release=False)
        self.assertTrue(_wait_until(self.app, lambda: director.debug_snapshot().phase == "loop"))
        end_g = start_g + (QPoint(8, 280) - QPoint(500, 300))
        win.mouseReleaseEvent(self._mouse(QEvent.Type.MouseButtonRelease, QPoint(100, 72), end_g, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton))
        self.app.processEvents()
        self.assertEqual((side_hide.state(), side_hide.side(), win.pos()), (STATE_ENTERING, "left", QPoint(8, 280)))
        self.assertTrue(director.is_interaction_finishing())
        self.assertFalse(director.is_visual_override_active())
        self.assertTrue(runtime.quiet_active())
        self.assertTrue(_wait_until(self.app, lambda: side_hide.state() == STATE_HIDING_MAIN))
        self.assertEqual(win.pos(), QPoint(-88, 280))
        self.assertFalse(director.is_interaction_active())
        self.assertTrue(director.is_visual_override_active())

        # set_enabled(False) 退出并将屏外坐标 clamp 回屏幕内；摔落期间中途禁用也会干净取消
        side_hide.set_enabled(False)
        self.assertEqual((side_hide.state(), win.x()), (STATE_IDLE, 0))
        side_hide.set_enabled(True)
        win.move(500, 300)
        self._drag_pet_to(win, QPoint(8, 280), wait_enter=False)
        self.assertEqual(side_hide.state(), STATE_ENTERING)
        side_hide.set_enabled(False)
        self.assertEqual((side_hide.state(), director.is_interaction_active(), runtime.action_active()), (STATE_IDLE, False, False))

        side_hide.set_enabled(True)
        win.move(500, 300)
        self._drag_pet_to(win, QPoint(1225, 320))
        self.assertEqual((side_hide.state(), side_hide.side(), win.pos()), (STATE_HIDING_MAIN, "right", QPoint(1328, 320)))

        side_hide.shutdown()
        self.assertEqual((side_hide.state(), win.pos()), (STATE_IDLE, QPoint(1328, 320)))
        self.assertFalse(runtime.action_active())

    def test_quiet_mode_blocks_auto_behaviors_sticker_and_file_drop(self) -> None:
        env = self._build_env()
        win, director, runtime = env["win"], env["director"], env["runtime"]
        dropped: list[list[Path]] = []
        win.add_drop_handler(dropped.append)

        sticker = ShowStickerPlugin({"window": win, "plugin_runtime": runtime})
        self.addCleanup(sticker.shutdown)
        sticker._label.show()

        self._drag_pet_to(win, QPoint(5, 300))
        self.assertTrue(runtime.quiet_active())
        self.assertFalse(sticker._label.isVisible())
        sticker._show_random_sticker()
        self.assertFalse(sticker._label.isVisible())

        before_mode = director.current_mode_name()
        env["mode_autoswitch"]._switch_mode_auto()
        self.assertEqual(director.current_mode_name(), before_mode)
        env["single_autoswitch"]._maybe_play()
        self.assertFalse(env["single_player"].is_active())
        env["auto_move"]._maybe_move()
        self.assertFalse(env["auto_move"].is_active())

        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(self._frame_path))])
        enter_ev = QDragEnterEvent(QPoint(50, 50), Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        drop_ev = QDropEvent(QPointF(50, 50), Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        win.dragEnterEvent(enter_ev)
        win.dropEvent(drop_ev)
        self.assertFalse(enter_ev.isAccepted())
        self.assertFalse(drop_ev.isAccepted())
        self.assertEqual(dropped, [])

    def test_side_hide_preempts_music_dance_and_tomato_clock(self) -> None:
        env = self._build_env()
        win, runtime, side_hide = env["win"], env["runtime"], env["side_hide"]
        ctx = {
            "app": self.app, "window": win, "director": env["director"],
            "animation_catalog": env["catalog"], "default_mode": "default",
            "mode_autoswitch": env["mode_autoswitch"], "plugin_runtime": runtime,
            "single_player": env["single_player"], "auto_move": env["auto_move"],
        }
        dance = MusicDancePlugin(env["host"])
        tomato = TomatoClockPlugin(ctx)
        self.addCleanup(dance.shutdown)
        self.addCleanup(tomato.shutdown)
        win.set_plugins([dance, tomato, side_hide])

        # 先抢占 music_dance
        dance._start_dance(AudioSample(
            rms=0.1, bpm=120, beat_seq=1, beat_t_mono_ms=time.monotonic() * 1000,
        ))
        self.assertEqual(runtime.action_owner(), "music_dance")
        self._drag_pet_to(win, QPoint(5, 300))
        self.assertFalse(dance._dance_active)
        self.assertEqual(env["host"]._playback_owner, "side_hide")
        self.assertEqual(runtime.action_owner(), "side_hide")
        self.assertFalse(dance._start_dance())
        self.assertFalse(dance._dance_active)

        # 退出后验证番茄钟：贴墙仅退让动画且计时窗口内移，退出贴墙后 tick 接回
        side_hide.set_enabled(False)
        side_hide.set_enabled(True)
        win.move(500, 300)
        tomato._start()
        tomato._timer.stop()
        timer_win = tomato._timer_window
        self.app.processEvents()
        self.assertEqual(timer_win.x(), win.x() + (win.width() - timer_win.width()) // 2)

        self._drag_pet_to(win, QPoint(1225, 300))
        self.app.processEvents()
        self.assertEqual(runtime.action_owner(), "side_hide")
        self.assertTrue(tomato.is_running())
        self.assertFalse(tomato._has_action_control)
        self.assertLessEqual(timer_win.x() + timer_win.width(), 1440 - 8)
        self.assertLess(timer_win.x(), win.x())

        rem = tomato._remaining_seconds
        tomato._tick()
        self.assertEqual((tomato._remaining_seconds, runtime.action_owner()), (rem - 1, "side_hide"))

        with patch("ui.pet_window_parts.display_controller.QApplication.primaryScreen", return_value=env["screen"]):
            win.return_to_preset_position()
        self.assertEqual((side_hide.state(), runtime.action_owner()), (STATE_IDLE, None))
        tomato._tick()
        self.assertEqual((runtime.action_owner(), tomato._has_action_control), ("tomato_clock", True))

        # 左侧吸附时计时窗口向右移入屏内
        win.move(500, 300)
        self._drag_pet_to(win, QPoint(5, 300))
        self.app.processEvents()
        self.assertGreaterEqual(timer_win.x(), 8)
        self.assertGreater(timer_win.x(), win.x())

    def test_click_knock_disabled_knock_and_drag_out_handoff(self) -> None:
        # enable_knock_on_click=False 时轻点不触发 knock
        env_no_knock = self._build_env(side_hide_settings={"enable_knock_on_click": False})
        self._drag_pet_to(env_no_knock["win"], QPoint(5, 300))
        self._drag_seq(env_no_knock["win"], QPoint(30, 30), [QPoint(10, 0)])
        self.assertEqual(env_no_knock["side_hide"].state(), STATE_HIDING_MAIN)

        # 默认配置：轻点触发 knock，拖过 32px 无缝切入 raise 且不冗余 resume default
        env = self._build_env()
        win, director, runtime, side_hide = env["win"], env["director"], env["runtime"], env["side_hide"]
        mode_autoswitch = env["mode_autoswitch"]
        self._drag_pet_to(win, QPoint(5, 300))
        self.assertFalse(mode_autoswitch.isActive())

        self._drag_seq(win, QPoint(30, 30), [QPoint(10, 0)])
        self.assertEqual(side_hide.state(), STATE_HIDING_KNOCK)
        self.assertFalse(director.is_interaction_active())

        with (
            patch.object(director, "resume_mode", wraps=director.resume_mode) as resume_spy,
            patch.object(win, "on_playback_idle", wraps=win.on_playback_idle) as idle_spy,
        ):
            start_g = self._drag_seq(win, QPoint(30, 30), [QPoint(15, 0)], release=False)
            self.assertEqual((side_hide.state(), win.pos()), (STATE_HIDING_KNOCK, QPoint(-88, 300)))
            drag_g = start_g + QPoint(500, 20)
            win.mouseMoveEvent(self._mouse(QEvent.Type.MouseMove, QPoint(30, 30), drag_g, Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton))
            self.assertEqual((side_hide.state(), runtime.quiet_active(), director.is_interaction_active()), (STATE_IDLE, False, True))
            self.assertEqual((resume_spy.call_count, idle_spy.call_count), (0, 0))
            self.assertEqual(win.pos(), QPoint(412, 320))
            win.mouseReleaseEvent(self._mouse(QEvent.Type.MouseButtonRelease, QPoint(30, 30), drag_g, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton))
        self.assertTrue(mode_autoswitch.isActive())
        self.assertFalse(runtime.action_active())

    def test_knock_returns_to_main_loop_without_replaying_start(self) -> None:
        env = self._build_env(side_hide_settings={"auto_descend_enabled": False})
        win, director, host, side_hide = env["win"], env["director"], env["host"], env["side_hide"]
        self._drag_pet_to(win, QPoint(5, 300))
        self.assertTrue(_wait_until(self.app, lambda: host._phased_player._phase == "loop"))

        played: list[tuple[str | None, str | None]] = []
        orig_play = host._phased_player._player.play

        def record_play(clip, *, loop: bool) -> None:
            played.append((clip.action_id, clip.phase))
            orig_play(clip, loop=loop)

        with patch.object(host._phased_player._player, "play", side_effect=record_play):
            self._drag_seq(win, QPoint(30, 30), [QPoint(5, 0)])
            self.assertEqual(side_hide.state(), STATE_HIDING_KNOCK)
            self.assertTrue(_wait_until(self.app, lambda: side_hide.state() == STATE_HIDING_MAIN))
            self.assertEqual(host._phased_player._phase, "loop")
            self.assertNotIn(("side_hide_left_main", "start"), played)
            self.assertIn(("side_hide_left_main", "loop"), played)

            director.set_pet_state("ill")
            self.assertEqual(side_hide.state(), STATE_EXITING)
            self.assertTrue(_wait_until(self.app, lambda: side_hide.state() == STATE_IDLE))
            self.assertIn(("side_hide_left_main", "end"), played)

    def test_short_drag_out_no_resnap_and_drag_out_back_resnaps(self) -> None:
        env = self._build_env()
        win, runtime, side_hide = env["win"], env["runtime"], env["side_hide"]
        press_local = QPoint(120, 80)

        # 短拖出 40px（仍在屏外）松手：不回吸且水平 clamp 到 x=0
        self._drag_pet_to(win, QPoint(5, 300))
        self._drag_seq(win, press_local, [QPoint(40, 0)])
        self.assertEqual((side_hide.state(), runtime.quiet_active(), win.pos()), (STATE_IDLE, False, QPoint(0, 300)))

        # 拖出 96px（x=8 在触发区内）松手：不回吸
        env["director"].stop_active_interaction(resume=True)
        win.move(500, 300)
        self._drag_pet_to(win, QPoint(5, 300))
        self._drag_seq(win, press_local, [QPoint(96, 0)])
        self.assertEqual((side_hide.state(), win.pos()), (STATE_IDLE, QPoint(8, 300)))

        # 先离开触发区（x=82>24）再折返（x=12）松手 -> 播完 raise.end 后重新吸附
        env["director"].stop_active_interaction(resume=True)
        win.move(500, 300)
        self._drag_pet_to(win, QPoint(5, 300))
        self._drag_seq(win, press_local, [QPoint(170, 0), QPoint(100, 0)])
        self.assertTrue(_wait_until(self.app, lambda: side_hide.state() == STATE_HIDING_MAIN))
        self.assertEqual((side_hide.state(), win.pos()), (STATE_HIDING_MAIN, QPoint(-88, 300)))

    def test_raising_decay_ill_exit_resize_resnap_and_discovery(self) -> None:
        env = self._build_env()
        win, director, runtime, side_hide = env["win"], env["director"], env["runtime"], env["side_hide"]
        win.set_plugins([side_hide])

        self.assertIn(("side_hide", "贴墙藏起", True), win._runtime_plugin_toggle_entries())
        discovered = _discover_plugins()
        self.assertIn("side_hide", discovered)
        self.assertEqual((discovered["side_hide"].title, discovered["side_hide"].source), ("贴墙藏起", "plugins/side_hide.py"))

        # 右侧缩放与恢复尺寸同步重算吸附位置
        self._drag_pet_to(win, QPoint(1225, 300))
        self.assertEqual(win.pos(), QPoint(1328, 300))
        with patch("ui.pet_window_parts.display_controller.save_display_size_to_json"):
            win._zoom(-40)
            self.app.processEvents()
            self.assertEqual((win.width(), win.x()), (160, 1350))
            win._restore_default_size()
            self.app.processEvents()
            self.assertEqual((win.width(), win.x()), (200, 1328))

        # 回到预设位置退出
        with patch("ui.pet_window_parts.display_controller.QApplication.primaryScreen", return_value=env["screen"]):
            win.return_to_preset_position()
        self.assertEqual((side_hide.state(), runtime.quiet_active()), (STATE_IDLE, False))
        self.assertGreater(win.x(), 500)

        # 养成状态衰减到 poor_condition 保持贴墙，到 ill 播完 end 自动退出并 clamp 回屏内
        self._drag_pet_to(win, QPoint(5, 300))
        pet_state = win.save_game().pet_state
        pet_state.health, pet_state.satiety, pet_state.mood = 70, 20, 20
        win._request_visual_state_update()
        self.assertEqual((director.pet_state(), side_hide.state()), ("poor_condition", STATE_HIDING_MAIN))

        pet_state.health = 10
        win._request_visual_state_update()
        self.assertEqual((director.pet_state(), side_hide.state()), ("ill", STATE_EXITING))
        self.assertTrue(_wait_until(self.app, lambda: side_hide.state() == STATE_IDLE and not runtime.action_active()))
        self.assertEqual((win.x(), director.is_visual_override_active()), (0, False))

    def test_left_and_right_auto_descend_full_flow_and_fractional_speed(self) -> None:
        # 左侧低速分数步进（10 px/s -> 0.33 px/tick）沿墙爬到底（available bottom=870-200=670）
        env = self._build_env(
            side_hide_settings={
                "auto_descend_enabled": True,
                "auto_descend_min_ms": 20,
                "auto_descend_max_ms": 20,
                "descend_speed_px_per_sec": 10,
            }
        )
        win, director, runtime, side_hide = env["win"], env["director"], env["runtime"], env["side_hide"]

        self._drag_pet_to(win, QPoint(5, 625))
        self.assertEqual(win.pos(), QPoint(-88, 625))
        self.assertTrue(_wait_until(self.app, lambda: side_hide.state() == STATE_DESCENDING))
        # climb_left.start -> loop 后进入下滑，x 切到 round(200 * -0.28) = -56
        self.assertEqual(win.x(), -56)
        self.assertTrue(_wait_until(self.app, lambda: side_hide._descend_move_timer.isActive()))
        for _ in range(4):
            side_hide._on_descend_tick()
        self.assertGreater(win.y(), 625)

        # 加速收尾：直接推进到底部触发 climb_left.end，最终 clamp 到 (0, 670) 并恢复 default + autoswitch
        side_hide._descend_speed_px_per_sec = 4000.0
        self.assertTrue(_wait_until(self.app, lambda: side_hide.state() == STATE_IDLE and not runtime.action_active(), timeout_ms=1500))
        self.assertEqual(win.pos(), QPoint(0, 670))
        self.assertEqual(director.current_mode_name(), "default")
        self.assertTrue(env["mode_autoswitch"].isActive())

        # 右侧 descend_to_bottom() -> climb_right x=1440-200+56=1296，最终 clamp 到 (1240, 670)
        win.move(500, 600)
        side_hide._auto_descend_enabled = False
        self._drag_pet_to(win, QPoint(1225, 600))
        self.assertEqual(win.pos(), QPoint(1328, 600))
        self.assertTrue(side_hide.descend_to_bottom())
        self.assertEqual((side_hide.state(), win.x()), (STATE_DESCENDING, 1296))
        self.assertTrue(_wait_until(self.app, lambda: side_hide.state() == STATE_IDLE and not runtime.action_active(), timeout_ms=1500))
        self.assertEqual(win.pos(), QPoint(1240, 670))

    def test_descend_near_bottom_knock_deferral_and_disabled_auto_descend(self) -> None:
        env_off = self._build_env(side_hide_settings={"auto_descend_enabled": False})
        self._drag_pet_to(env_off["win"], QPoint(5, 300))
        self.assertFalse(env_off["side_hide"]._auto_descend_timer.isActive())

        # 近底部（y=650，距 670 不足 36px）：从 HIDING_MAIN 走 side_hide_left_main.end 退回 (0, 650)
        env = self._build_env(side_hide_settings={"auto_descend_min_ms": 40, "auto_descend_max_ms": 40})
        win, runtime, side_hide = env["win"], env["runtime"], env["side_hide"]
        self._drag_pet_to(win, QPoint(5, 650))
        self.assertTrue(side_hide.descend_to_bottom())
        self.assertEqual(side_hide.state(), STATE_EXITING)
        self.assertTrue(_wait_until(self.app, lambda: side_hide.state() == STATE_IDLE and not runtime.action_active()))
        self.assertEqual(win.pos(), QPoint(0, 650))

        # HIDING_KNOCK 期间：点击先重置空闲计时器；主动调用 descend_to_bottom() 则延后至 knock 结束再下降
        win.move(500, 300)
        self._drag_pet_to(win, QPoint(5, 300))
        side_hide._auto_descend_timer.start(5)
        self._drag_seq(win, QPoint(30, 30), [QPoint(5, 0)])
        self.assertEqual(side_hide.state(), STATE_HIDING_KNOCK)
        self.assertGreater(side_hide._auto_descend_timer.remainingTime(), 10)
        self.assertTrue(side_hide.descend_to_bottom())
        self.assertEqual(side_hide.state(), STATE_HIDING_KNOCK)
        self.assertTrue(_wait_until(self.app, lambda: side_hide.state() == STATE_DESCENDING))

        # 近底部 knock 延后降落：knock 结束后直接 clamp 到 (0, 650) 并恢复默认
        side_hide.set_enabled(False)
        side_hide.set_enabled(True)
        win.move(500, 650)
        self._drag_pet_to(win, QPoint(5, 650))
        self._drag_seq(win, QPoint(30, 30), [QPoint(5, 0)])
        self.assertTrue(side_hide.descend_to_bottom())
        self.assertTrue(_wait_until(self.app, lambda: side_hide.state() == STATE_IDLE and not runtime.action_active()))
        self.assertEqual(win.pos(), QPoint(0, 650))

    def test_descend_interruptions_drag_resize_pet_state_and_shutdown(self) -> None:
        env = self._build_env(side_hide_settings={"auto_descend_enabled": False, "descend_speed_px_per_sec": 120})
        win, director, runtime, side_hide = env["win"], env["director"], env["runtime"], env["side_hide"]

        # 1) 下滑中缩放窗口重算 climb_x；拖出 > 32px 立即停表并切入 raise，不残留滑动
        self._drag_pet_to(win, QPoint(5, 250))
        self.assertTrue(side_hide.descend_to_bottom())
        self.assertTrue(_wait_until(self.app, lambda: side_hide._descend_move_timer.isActive()))
        with patch("ui.pet_window_parts.display_controller.save_display_size_to_json"):
            win._zoom(-40)
            self.app.processEvents()
            self.assertEqual((win.width(), win.x()), (160, round(160 * -0.28)))
            win._restore_default_size()
            self.app.processEvents()
            self.assertEqual((win.width(), win.x()), (200, -56))

        start_g = self._drag_seq(win, QPoint(30, 30), [QPoint(300, 10)], release=False)
        self.assertEqual((side_hide.state(), director.is_interaction_active()), (STATE_IDLE, True))
        self.assertFalse(side_hide._descend_move_timer.isActive())
        pos_after_drag = win.pos()
        self.app.processEvents()
        self.assertEqual(win.pos(), pos_after_drag)
        win.mouseReleaseEvent(self._mouse(QEvent.Type.MouseButtonRelease, QPoint(30, 30), start_g + QPoint(300, 10), Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton))

        # 2) 下滑中切到 happy 保持下滑并刷新动作，切到 ill 立即退出并 clamp 回屏内
        win.move(500, 250)
        self._drag_pet_to(win, QPoint(5, 250))
        self.assertTrue(side_hide.descend_to_bottom())
        self.assertTrue(_wait_until(self.app, lambda: side_hide._descend_move_timer.isActive()))
        director.set_pet_state("happy")
        self.assertEqual(side_hide.state(), STATE_DESCENDING)
        self.assertTrue(side_hide._descend_move_timer.isActive())
        director.set_pet_state("ill")
        self.assertEqual((side_hide.state(), win.x()), (STATE_IDLE, 0))
        self.assertFalse(side_hide._descend_move_timer.isActive())

        # 3) 下滑中 set_enabled(False) / shutdown() 停止全部定时器并清理状态
        win.move(500, 250)
        self._drag_pet_to(win, QPoint(5, 250))
        self.assertTrue(side_hide.descend_to_bottom())
        side_hide.shutdown()
        self.assertEqual(side_hide.state(), STATE_IDLE)
        self.assertFalse(side_hide._descend_move_timer.isActive())
        self.assertFalse(side_hide._auto_descend_timer.isActive())
        self.assertFalse(runtime.action_active())


if __name__ == "__main__":
    unittest.main()
