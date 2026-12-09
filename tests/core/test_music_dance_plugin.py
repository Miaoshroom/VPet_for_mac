from __future__ import annotations

import json
import math
import os
import struct
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = next(path for path in Path(__file__).resolve().parents if (path / "main.py").is_file())
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PyQt6.QtCore import QObject, QProcess, QRect, Qt
from PyQt6.QtWidgets import QApplication, QMessageBox

from core.playback.beat_clock import DEFAULT_SYNC_OFFSETS_MS
from core.plugin_host.runtime import PRIORITY_BACKGROUND
from plugins.music_dance import (
    DEFAULT_MUSIC_APPS,
    NATIVE_BEAT_MS,
    START_HOLD_MS,
    STOP_HOLD_MS,
    AudioSample,
    MusicDancePlugin,
    compute_dance_glow,
    detect_macho_arches,
    parse_audio_sample,
)


def _default_settings(**overrides) -> dict:
    cfg = {
        "enabled": True,
        "start_threshold": 0.03,
        "stop_threshold": 0.015,
        "beat_sync": True,
        "phased_modes": ["dance_music_1", "dance_music_2", "dance_kawaii"],
        "phased_loop_min": 5,
        "phased_loop_max": 5,
        "single_modes": ["dance_single"],
        "single_insert_chance": 0.0,
        "single_repeat_min": 3,
        "single_repeat_max": 3,
    }
    cfg.update(overrides)
    return cfg


class _FakeSignal:
    def __init__(self) -> None:
        self._slots: list = []

    def connect(self, slot) -> None:
        self._slots.append(slot)

    def emit(self, *args) -> None:
        for slot in tuple(self._slots):
            slot(*args)


class _FakeHost:
    def __init__(self) -> None:
        self.pet_state_changed = _FakeSignal()
        self.interaction_finished = _FakeSignal()
        self.drag_moved = _FakeSignal()
        self.window_resized = _FakeSignal()
        self.pet_rect = QRect(300, 300, 200, 200)
        self.screen_rect = QRect(0, 0, 1440, 900)
        self.can_start = True
        self.interaction_active = False
        self.available_phased = {"dance_music_1", "dance_music_2", "dance_kawaii"}
        self.available_singles = {"dance_single"}
        self.refresh_ok = True
        self.loop_progress: tuple[int, int] | None = (0, 4000)
        self.exclusive_owner: str | None = None
        self.exclusive_priority: int | None = None
        self.preempt_cb = None
        self.phased_on_finished = None
        self.phased_on_loop_entered = None
        self.single_on_finished = None
        self.sync_on_wrap = None
        self.phased_calls: list[tuple[str, str, bool, int]] = []
        self.phased_external_clock_calls: list[bool] = []
        self.single_calls: list[tuple[str, str]] = []
        self.single_external_clock_calls: list[bool] = []
        self.sync_calls: list[tuple[str, float]] = []
        self.glow_calls: list[tuple[str, object, float]] = []
        self.stop_calls: list[str] = []
        self.end_calls: list[tuple[str, bool]] = []
        self.refresh_calls: list[str] = []
        self.state_changed_calls: int = 0

    def can_start_exclusive(self) -> bool:
        return self.can_start

    def is_interaction_active(self, owner: str | None = None) -> bool:
        return self.interaction_active

    def is_action_available(self, action_id: str) -> bool:
        return action_id in self.available_phased

    def is_single_available(self, action_id: str) -> bool:
        return action_id in self.available_singles

    def try_begin_exclusive(self, owner: str, priority: int, *, on_preempted=None, quiet=False) -> bool:
        if self.exclusive_owner is not None:
            return False
        self.exclusive_owner = owner
        self.exclusive_priority = priority
        self.preempt_cb = on_preempted
        return True

    def end_exclusive(self, owner: str, *, resume_mode: bool = True) -> None:
        self.end_calls.append((owner, resume_mode))
        if self.exclusive_owner == owner:
            self.exclusive_owner = None
            self.exclusive_priority = None
            self.preempt_cb = None

    def play_phased(
        self,
        owner: str,
        action_id: str,
        *,
        loop_forever: bool = True,
        loop_count: int = 1,
        on_finished=None,
        on_loop_entered=None,
        external_loop_clock: bool = False,
    ) -> bool:
        if self.exclusive_owner != owner or action_id not in self.available_phased:
            return False
        self.phased_calls.append((owner, action_id, loop_forever, loop_count))
        self.phased_external_clock_calls.append(bool(external_loop_clock))
        self.phased_on_finished = on_finished
        self.phased_on_loop_entered = on_loop_entered
        return True

    def play_single(
        self,
        owner: str,
        action_id: str,
        *,
        on_finished=None,
        external_clock: bool = False,
    ) -> bool:
        if self.exclusive_owner != owner or action_id not in self.available_singles:
            return False
        self.single_calls.append((owner, action_id))
        self.single_external_clock_calls.append(bool(external_clock))
        self.single_on_finished = on_finished
        return True

    def refresh_phased_state(self, owner: str) -> bool:
        self.refresh_calls.append(owner)
        return self.refresh_ok

    def finish_phased(self, owner: str) -> bool:
        if self.exclusive_owner != owner or self.phased_on_finished is None:
            return False
        self.phased_on_loop_entered = None
        self.loop_progress = None
        return True

    def stop_playback(self, owner: str) -> None:
        self.stop_calls.append(owner)
        self.phased_on_finished = None
        self.phased_on_loop_entered = None
        self.single_on_finished = None

    def playback_loop_progress(self, owner: str) -> tuple[int, int] | None:
        if self.exclusive_owner != owner:
            return None
        return self.loop_progress

    def sync_playback_elapsed_ms(self, owner: str, elapsed_ms: float) -> bool:
        if self.exclusive_owner != owner or self.loop_progress is None:
            return False
        self.sync_calls.append((owner, elapsed_ms))
        if self.sync_on_wrap is not None and elapsed_ms >= self.loop_progress[1]:
            self.sync_on_wrap(elapsed_ms)
        return True

    def set_pet_glow(self, owner: str, color, blur_radius: float = 0.0) -> bool:
        if color is not None and self.exclusive_owner != owner:
            return False
        self.glow_calls.append((owner, color, blur_radius))
        return True

    def window_rect(self) -> QRect:
        return QRect(self.pet_rect)

    def screen_bounds(self) -> tuple[QRect, QRect]:
        return (QRect(self.screen_rect), QRect(self.screen_rect))

    def notify_plugin_state_changed(self) -> None:
        self.state_changed_calls += 1

    def preempt(self) -> None:
        cb = self.preempt_cb
        self.exclusive_owner = "side_hide"
        self.preempt_cb = None
        if cb is not None:
            cb()


class _LineBufferedFakeProcess:
    def __init__(self) -> None:
        self._buf = bytearray()

    def state(self) -> QProcess.ProcessState:
        return QProcess.ProcessState.NotRunning

    def feed(self, chunk: bytes) -> None:
        self._buf.extend(chunk)

    def canReadLine(self) -> bool:
        return b"\n" in self._buf

    def readLine(self) -> bytes:
        idx = self._buf.index(b"\n") + 1
        line = bytes(self._buf[:idx])
        del self._buf[:idx]
        return line


class MusicDancePluginTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def _make_plugin(
        self,
        host: _FakeHost | None = None,
        *,
        clock_start: float = 100.0,
        config_save_path: Path | None = None,
        **setting_overrides,
    ) -> tuple[MusicDancePlugin, _FakeHost, list[float]]:
        fake_host = host or _FakeHost()
        now = [clock_start]
        plugin = MusicDancePlugin(
            fake_host,
            settings=_default_settings(**setting_overrides),
            clock=lambda: now[0],
            config_save_path=config_save_path,
        )
        self.addCleanup(plugin.shutdown)
        return plugin, fake_host, now

    def test_construct_with_non_qobject_simple_namespace_host(self) -> None:
        ns_host = SimpleNamespace()
        plugin = MusicDancePlugin(ns_host, settings=_default_settings())
        self.addCleanup(plugin.shutdown)
        self.assertIsNone(plugin.parent())
        self.assertNotIsInstance(ns_host, QObject)
        self.assertEqual(plugin.menu_title(), "随音乐跳舞")
        self.assertTrue(plugin.is_enabled())

    def test_parse_audio_sample_validation_and_clamping(self) -> None:
        sample = parse_audio_sample(
            b'{"rms": 0.25, "bpm": 128.5, "beat_phase": 0.5, '
            b'"audio_route": " Bluetooth ", "beat_seq": 42, "beat_t_mono_ms": 1234.5}\n'
        )
        self.assertEqual(
            sample,
            AudioSample(
                rms=0.25,
                bpm=128.5,
                music_app=False,
                audio_route="bluetooth",
                beat_seq=42,
                beat_t_mono_ms=1234.5,
                beat_phase=0.5,
            ),
        )
        self.assertEqual(
            parse_audio_sample(
                '{"rms": 0.2, "music_app": true, "audio_route": "usb_dac"}'
            ),
            AudioSample(rms=0.2, music_app=True, audio_route="builtin"),
        )
        self.assertEqual(
            parse_audio_sample('{"rms": 0.2, "audio_route": "WIRED", "beat_seq": 0, "silent_tap": true}'),
            AudioSample(rms=0.2, audio_route="wired", beat_seq=0, silent_tap=True),
        )

        clamped = parse_audio_sample(
            '{"rms": 1.8, "bpm": 450.0, "beat_phase": -0.25, "beat_t_mono_ms": -10.0}'
        )
        self.assertEqual(
            clamped,
            AudioSample(
                rms=1.0,
                bpm=300.0,
                beat_t_mono_ms=0.0,
                beat_phase=0.75,
            ),
        )

        clamped_low = parse_audio_sample('{"rms": -0.2, "bpm": -10, "beat_phase": 1.25}')
        self.assertEqual(clamped_low, AudioSample(rms=0.0, bpm=0.0, beat_phase=0.25))

        bad_inputs = [
            b"",
            "   \n",
            b'{"rms": 0.2',
            "not json",
            "[0.2]",
            '{"bpm": 120.0}',
            '{"rms": NaN}',
            '{"rms": Infinity}',
            '{"rms": -Infinity}',
            '{"rms": true}',
            '{"rms": 0.2, "bpm": false}',
            '{"rms": 0.2, "bpm": NaN}',
            '{"rms": 0.2, "beat_phase": Infinity}',
            '{"rms": 0.2, "music_app": 1}',
            '{"rms": 0.2, "music_app": 0}',
            '{"rms": 0.2, "music_app": "true"}',
            '{"rms": 0.2, "music_app": null}',
            '{"rms": 0.2, "audio_route": 123}',
            '{"rms": 0.2, "audio_route": null}',
            '{"rms": 0.2, "beat_seq": -1}',
            '{"rms": 0.2, "beat_seq": true}',
            '{"rms": 0.2, "beat_seq": 1.5}',
            '{"rms": 0.2, "beat_seq": "1"}',
            '{"rms": 0.2, "beat_seq": null}',
            '{"rms": 0.2, "beat_t_mono_ms": NaN}',
            '{"rms": 0.2, "beat_t_mono_ms": Infinity}',
            '{"rms": 0.2, "beat_t_mono_ms": false}',
            '{"rms": 0.2, "beat_t_mono_ms": "100"}',
            '{"rms": 0.2, "silent_tap": 1}',
            '{"rms": 0.2, "silent_tap": "true"}',
            '{"rms": 0.2, "silent_tap": null}',
        ]
        for raw in bad_inputs:
            self.assertIsNone(parse_audio_sample(raw), f"Expected None for {raw!r}")

    def test_on_output_ready_line_buffered_chunked_reading(self) -> None:
        plugin, *_ = self._make_plugin()
        fake_proc = _LineBufferedFakeProcess()
        plugin._connector._process = fake_proc  # type: ignore[assignment]
        seen: list[AudioSample] = []
        with patch.object(plugin, "_handle_sample", side_effect=seen.append):
            fake_proc.feed(b'{"rms": 0.12, "bpm": 12')
            plugin._connector._on_output_ready()
            self.assertEqual(seen, [])

            fake_proc.feed(
                b'0.0, "beat_phase": 0.5}\n'
                b'{"truncated":\n'
                b'{"rms": true}\n'
                b'{"rms": 0.45, "bpm": 130.0}\n'
                b'{"rms": 0.3'
            )
            plugin._connector._on_output_ready()
            self.assertEqual(
                seen,
                [
                    AudioSample(rms=0.45, bpm=130.0, beat_phase=0.0),
                ],
            )

            fake_proc.feed(b"}\n")
            plugin._connector._on_output_ready()
            self.assertEqual(len(seen), 2)
            self.assertEqual(seen[-1].rms, 0.3)

    def test_on_output_ready_backlog_threshold_break_protection(self) -> None:
        # 1) 响→静→响积压在同一批时，不能误触发起舞；持续响积压 >= 800ms 才起舞
        plugin, _, now = self._make_plugin(beat_sync=False)
        fake_proc = _LineBufferedFakeProcess()
        plugin._connector._process = fake_proc  # type: ignore[assignment]

        plugin._handle_sample(AudioSample(rms=0.05, music_app=True))
        now[0] += 0.500
        plugin._handle_sample(AudioSample(rms=0.05, music_app=True))
        self.assertEqual(plugin._start_hold_ms, 500.0)

        now[0] += 0.400
        fake_proc.feed(
            b'{"rms": 0.05, "music_app": true}\n'
            b'{"rms": 0.01, "music_app": true}\n'
            b'{"rms": 0.05, "music_app": true}\n'
        )
        plugin._connector._on_output_ready()
        self.assertFalse(plugin._dance_active)
        self.assertEqual(plugin._start_hold_ms, 0.0)
        self.assertTrue(plugin._start_holding)

        # 从当前 _start_holding=True 预保持 500ms 后，连续响积压推进到 900ms -> 起舞
        now[0] += 0.500
        plugin._handle_sample(AudioSample(rms=0.05, music_app=True))
        self.assertEqual(plugin._start_hold_ms, 500.0)
        now[0] += 0.400
        fake_proc.feed(
            b'{"rms": 0.05, "music_app": true}\n'
            b'{"rms": 0.05, "music_app": true}\n'
            b'{"rms": 0.05, "music_app": true}\n'
        )
        plugin._connector._on_output_ready()
        self.assertTrue(plugin._dance_active)

        # 2) 静→响→静积压在同一批时，不能误触发停舞
        plugin2, _, now2 = self._make_plugin(beat_sync=False)
        fake_proc2 = _LineBufferedFakeProcess()
        plugin2._connector._process = fake_proc2  # type: ignore[assignment]
        self.assertTrue(plugin2._start_dance())

        plugin2._handle_sample(AudioSample(rms=0.01, music_app=True))
        now2[0] += 1.000
        plugin2._handle_sample(AudioSample(rms=0.01, music_app=True))
        self.assertEqual(plugin2._stop_hold_ms, 1000.0)

        now2[0] += 0.600
        fake_proc2.feed(
            b'{"rms": 0.01, "music_app": true}\n'
            b'{"rms": 0.05, "music_app": true}\n'
            b'{"rms": 0.01, "music_app": true}\n'
        )
        plugin2._connector._on_output_ready()
        self.assertTrue(plugin2._dance_active)
        self.assertEqual(plugin2._stop_hold_ms, 0.0)
        self.assertTrue(plugin2._stop_holding)

    def test_rms_hysteresis_hold_timers_and_interaction_freeze(self) -> None:
        plugin, host, now = self._make_plugin(beat_sync=False)

        # 1) 短尖峰 (< START_HOLD_MS=800ms) 不起舞
        plugin._handle_sample(AudioSample(rms=0.05, music_app=True))  # t=100.0 (dt=0)
        now[0] += 0.400
        plugin._handle_sample(AudioSample(rms=0.05, music_app=True))  # hold=400ms
        now[0] += 0.350
        plugin._handle_sample(AudioSample(rms=0.05, music_app=True))  # hold=750ms < 800ms
        self.assertFalse(plugin._dance_active)
        now[0] += 0.100
        plugin._handle_sample(AudioSample(rms=0.02, music_app=True))  # 回落，重置 start hold
        self.assertFalse(plugin._start_holding)
        self.assertEqual(plugin._start_hold_ms, 0.0)

        # 2) 持续 >= 800ms 起舞，且互动期间冻结计时，不把互动间隔倾倒到 dt_ms
        plugin._handle_sample(AudioSample(rms=0.05, music_app=True))  # t=100.850, start_holding=True
        now[0] += 0.500
        plugin._handle_sample(AudioSample(rms=0.05, music_app=True))  # hold=500ms
        host.interaction_active = True
        now[0] += 5.000
        plugin._handle_sample(AudioSample(rms=0.05, music_app=True))  # 互动中冻结
        self.assertFalse(plugin._dance_active)
        self.assertEqual(plugin._start_hold_ms, 500.0)
        self.assertIsNone(plugin._last_sample_at)

        host.interaction_active = False
        now[0] += 3.000
        plugin._handle_sample(AudioSample(rms=0.05, music_app=True))  # 恢复首帧 dt=0, 仍为 500ms
        self.assertFalse(plugin._dance_active)
        now[0] += 0.290
        plugin._handle_sample(AudioSample(rms=0.05, music_app=True))  # ~790ms < 800ms
        self.assertFalse(plugin._dance_active)
        now[0] += 0.015
        plugin._handle_sample(AudioSample(rms=0.05, music_app=True))  # > 800ms -> 起舞
        self.assertTrue(plugin._dance_active)
        self.assertEqual(host.exclusive_owner, "music_dance")
        self.assertEqual(host.exclusive_priority, PRIORITY_BACKGROUND)
        self.assertEqual(len(host.phased_calls), 1)

        # 3) 短静音 (< STOP_HOLD_MS=1500ms) 不停舞；迟滞带内数值重置停舞计时
        now[0] += 0.100
        plugin._handle_sample(AudioSample(rms=0.01, music_app=True))  # stop_holding=True, dt_ms 暂未计入 stop_hold_ms
        now[0] += 1.000
        plugin._handle_sample(AudioSample(rms=0.01, music_app=True))  # stop_hold_ms=1000ms < 1500ms
        self.assertTrue(plugin._dance_active)
        now[0] += 0.100
        plugin._handle_sample(AudioSample(rms=0.02, music_app=True))  # 处于 (0.015, 0.03) 迟滞带，重置停舞计时
        self.assertTrue(plugin._dance_active)
        self.assertFalse(plugin._stop_holding)
        self.assertEqual(plugin._stop_hold_ms, 0.0)

        # 互动期间冻结停舞计时
        now[0] += 0.100
        plugin._handle_sample(AudioSample(rms=0.01, music_app=True))
        now[0] += 1.000
        plugin._handle_sample(AudioSample(rms=0.01, music_app=True))  # stop_hold_ms=1000ms
        host.interaction_active = True
        now[0] += 5.000
        plugin._handle_sample(AudioSample(rms=0.01, music_app=True))
        self.assertTrue(plugin._dance_active)
        self.assertEqual(plugin._stop_hold_ms, 1000.0)
        host.interaction_active = False
        now[0] += 2.000
        plugin._handle_sample(AudioSample(rms=0.01, music_app=True))  # 恢复首帧 dt=0
        self.assertTrue(plugin._dance_active)

        # 4) 持续静音 >= 1500ms 停舞（phased 阶段）
        now[0] += 0.490
        plugin._handle_sample(AudioSample(rms=0.01, music_app=True))  # ~1490ms < 1500ms
        self.assertTrue(plugin._dance_active)
        now[0] += 0.015
        plugin._handle_sample(AudioSample(rms=0.01, music_app=True))  # > 1500ms
        self.assertFalse(plugin._dance_active)
        self.assertEqual(host.end_calls[-1], ("music_dance", True))

        # 5) dance_single 阶段持续静音同样停舞
        plugin._start_dance()
        plugin._playing_single = True
        now[0] += 0.100
        plugin._handle_sample(AudioSample(rms=0.01, music_app=True))
        now[0] += (STOP_HOLD_MS + 10) / 1000.0
        plugin._handle_sample(AudioSample(rms=0.01, music_app=True))
        self.assertFalse(plugin._dance_active)
        self.assertFalse(plugin._playing_single)
        self.assertEqual(host.end_calls[-1], ("music_dance", True))

    def test_preemption_single_insertion_and_state_sync_recovery(self) -> None:
        plugin, host, now = self._make_plugin(
            single_insert_chance=1.0,
            single_repeat_min=2,
            single_repeat_max=2,
            phased_modes=["dance_music_1"],
        )

        # 1) 抢占回调干净复位且旧 token 不再推进
        self.assertTrue(plugin._start_dance(AudioSample(
            rms=0.1, bpm=120, beat_seq=1, beat_t_mono_ms=now[0] * 1000,
        )))
        stale_phased_finished = host.phased_on_finished
        plugin._clip_start_beat = 4.0
        plugin._pending_state_sync = True
        self.assertTrue(plugin._render_timer.isActive())
        host.preempt()
        self.assertFalse(plugin._dance_active)
        self.assertFalse(plugin._playing_single)
        self.assertIsNone(plugin._current_phased_mode_id)
        self.assertFalse(plugin._pending_state_sync)
        self.assertIsNone(plugin._clip_start_beat)
        self.assertFalse(plugin._render_timer.isActive())
        assert stale_phased_finished is not None
        stale_phased_finished()
        self.assertEqual(len(host.single_calls), 0)

        # 2) phased 结束 -> 插入 2 次 dance_single -> 回到下一轮 phased
        host.exclusive_owner = None
        plugin._start_dance()
        phased_count_1 = len(host.phased_calls)
        self.assertEqual(host.phased_external_clock_calls[-1], True)
        assert host.phased_on_finished is not None
        host.phased_on_finished()
        self.assertTrue(plugin._playing_single)
        self.assertEqual(host.single_calls, [("music_dance", "dance_single")])
        self.assertEqual(host.single_external_clock_calls[-1], True)
        assert host.single_on_finished is not None
        host.single_on_finished()
        self.assertEqual(len(host.single_calls), 2)
        assert host.single_on_finished is not None
        host.single_on_finished()
        self.assertFalse(plugin._playing_single)
        self.assertEqual(len(host.phased_calls), phased_count_1 + 1)

        # 3) 互动期间 pet_state_changed 延迟至 interaction_finished 后执行
        host.interaction_active = True
        host.pet_state_changed.emit("happy")
        self.assertTrue(plugin._pending_state_sync)
        self.assertEqual(host.refresh_calls, [])

        host.interaction_active = False
        host.interaction_finished.emit()
        self.assertFalse(plugin._pending_state_sync)
        self.assertEqual(host.refresh_calls, ["music_dance"])
        self.assertTrue(plugin._dance_active)
        self.assertIsNotNone(plugin._clip_start_beat)

        # 4) 切到 ill（无可用舞蹈动作）时停舞并释放独占锁
        host.available_phased.clear()
        host.refresh_ok = False
        host.pet_state_changed.emit("ill")
        self.assertFalse(plugin._dance_active)
        self.assertIn("music_dance", host.stop_calls)
        self.assertEqual(host.end_calls[-1], ("music_dance", True))

        # 5) playing_single 期间切状态：停止 single 并重新开启下一段 phased（或不可用时停舞）
        host.available_phased = {"dance_music_1"}
        plugin._start_dance()
        host.phased_on_finished()
        self.assertTrue(plugin._playing_single)
        phased_before = len(host.phased_calls)
        host.pet_state_changed.emit("happy")
        self.assertFalse(plugin._playing_single)
        self.assertEqual(len(host.phased_calls), phased_before + 1)

    def test_phased_switch_does_not_repeat_consecutive_action(self) -> None:
        plugin, host, _ = self._make_plugin(
            phased_modes=["dance_music_1", "dance_music_2"],
            single_insert_chance=0.0,
        )
        host.available_phased = {"dance_music_1", "dance_music_2"}
        self.assertTrue(plugin._start_dance())
        picked = [host.phased_calls[-1][1]]
        for _ in range(10):
            assert host.phased_on_finished is not None
            host.phased_on_finished()
            picked.append(host.phased_calls[-1][1])
        self.assertTrue(all(a != b for a, b in zip(picked, picked[1:])))

        # 仅剩 1 个可用动作时回退到自身继续跳
        host.available_phased = {picked[-1]}
        host.phased_on_finished()
        self.assertEqual(host.phased_calls[-1][1], picked[-1])

    def test_unexpected_process_exit_and_shutdown_terminate_before_kill(self) -> None:
        plugin, host, _ = self._make_plugin(beat_sync=False)
        self.assertEqual(
            plugin._connector._process.processChannelMode(),
            QProcess.ProcessChannelMode.ForwardedErrorChannel,
        )
        plugin._start_dance()
        self.assertTrue(plugin.is_enabled())
        self.assertTrue(plugin._dance_active)

        # 非 FailedToStart 错误不提前禁用
        plugin._connector._process.errorOccurred.emit(QProcess.ProcessError.Timedout)
        self.assertTrue(plugin.is_enabled())
        self.assertTrue(plugin._dance_active)

        # helper 启动阶段 FailedToStart（Qt 不发 finished）：同样停舞并回落 is_enabled() == False
        plugin._connector._process.errorOccurred.emit(QProcess.ProcessError.FailedToStart)
        self.assertFalse(plugin.is_enabled())
        self.assertFalse(plugin._dance_active)
        self.assertEqual(host.end_calls[-1], ("music_dance", True))

        # helper 意外退出：停舞并置 is_enabled() == False
        plugin_exit, host_exit, _ = self._make_plugin(beat_sync=False)
        plugin_exit._start_dance()
        plugin_exit._connector._on_process_finished()
        self.assertFalse(plugin_exit.is_enabled())
        self.assertFalse(plugin_exit._dance_active)
        self.assertEqual(host_exit.end_calls[-1], ("music_dance", True))

        # shutdown(): 先 terminate，waitForFinished(200) 成功时不 kill；且 end_exclusive(..., resume_mode=False)
        plugin2, host2, _ = self._make_plugin(beat_sync=False)
        plugin2._start_dance()
        proc_ok = MagicMock()
        proc_ok.state.return_value = QProcess.ProcessState.Running
        proc_ok.waitForFinished.return_value = True
        plugin2._connector._process = proc_ok
        plugin2.shutdown()
        proc_ok.state.return_value = QProcess.ProcessState.NotRunning
        proc_ok.terminate.assert_called_once()
        proc_ok.waitForFinished.assert_called_once_with(200)
        proc_ok.kill.assert_not_called()
        self.assertFalse(plugin2.is_enabled())
        self.assertFalse(plugin2._dance_active)
        self.assertEqual(host2.end_calls[-1], ("music_dance", False))

        # waitForFinished(200) 返回 False 时才回退 kill() + waitForFinished(800)
        plugin3, host3, _ = self._make_plugin(beat_sync=False)
        plugin3._start_dance()
        proc_hang = MagicMock()
        proc_hang.state.return_value = QProcess.ProcessState.Running
        proc_hang.waitForFinished.side_effect = [False, True]
        plugin3._connector._process = proc_hang
        plugin3.shutdown()
        proc_hang.state.return_value = QProcess.ProcessState.NotRunning
        proc_hang.terminate.assert_called_once()
        proc_hang.kill.assert_called_once()
        self.assertEqual(
            [call.args for call in proc_hang.waitForFinished.call_args_list],
            [(200,), (800,)],
        )
        self.assertEqual(host3.end_calls[-1], ("music_dance", False))

    def test_music_apps_config_normalization_and_helper_cli_args(self) -> None:
        cases = [
            ({}, DEFAULT_MUSIC_APPS),
            ({"music_apps": "com.foo"}, DEFAULT_MUSIC_APPS),
            ({"music_apps": 123}, DEFAULT_MUSIC_APPS),
            ({"music_apps": None}, DEFAULT_MUSIC_APPS),
            (
                {"music_apps": [" Com.Foo ", "com.foo", "", "  ", 123, None, "Dev.Bar.App"]},
                ("com.foo", "dev.bar.app"),
            ),
            ({"music_apps": []}, ()),
        ]
        for overrides, expected in cases:
            expected_arg = ",".join(expected)
            for is_binary in (True, False):
                plugin, _, _ = self._make_plugin(**overrides)
                self.assertEqual(plugin._music_apps, expected)
                proc = MagicMock()
                proc.state.return_value = QProcess.ProcessState.NotRunning
                plugin._connector._process = proc
                bin_path = MagicMock()
                bin_path.is_file.return_value = is_binary
                bin_path.__str__.return_value = "/tmp/audio_helper"
                with patch(
                    "plugins.music_dance.connector.resolve_helper_binary",
                    return_value=bin_path,
                ):
                    started = plugin._start_helper()
                if is_binary:
                    self.assertTrue(started)
                    proc.start.assert_called_once_with(
                        "/tmp/audio_helper", ["--music-apps", expected_arg]
                    )
                    self.assertTrue(plugin.is_enabled())
                else:
                    self.assertFalse(started)
                    proc.start.assert_not_called()
                    self.assertFalse(plugin.is_enabled())

    def test_whitelist_uses_fresh_bpm_at_each_loop_without_a_locked_beat(self) -> None:
        plugin, host, now = self._make_plugin(sync_offsets_ms={"builtin": 0})
        host.loop_progress = (0, 1000)
        estimate = AudioSample(rms=0.06, bpm=90, music_app=True)
        plugin._handle_sample(estimate)
        now[0] += 1.0
        plugin._handle_sample(estimate)
        self.assertTrue(plugin._dance_active)
        host.phased_on_loop_entered()
        self.assertFalse(plugin._beat_clock.sample(now[0]).locked)
        self.assertEqual(plugin._beat_clock.sample(now[0]).locked_bpm, 90)

        changed = replace(estimate, bpm=150)
        now[0] += 60 / 90
        plugin._handle_sample(changed)
        plugin._on_render_tick()
        self.assertEqual(plugin._beat_clock.sample(now[0]).locked_bpm, 90)
        self.assertGreater(host.sync_calls[-1][1], 0)

        now[0] += 1.0
        plugin._handle_sample(changed)
        plugin._on_render_tick()
        self.assertTrue(plugin._dance_active)
        self.assertEqual(plugin._beat_clock.sample(now[0]).locked_bpm, 150)
        self.assertFalse(plugin._beat_clock.sample(now[0]).locked)

        now[0] += 1.0
        plugin._handle_sample(replace(changed, bpm=0))
        plugin._on_render_tick()
        self.assertEqual(plugin._beat_clock.sample(now[0]).locked_bpm, 120)
        self.assertTrue(plugin._dance_active)

        plugin._handle_sample(replace(
            changed, bpm=136, beat_seq=1, beat_t_mono_ms=now[0] * 1000,
        ))
        self.assertTrue(plugin._beat_clock.sample(now[0]).locked)
        self.assertEqual(len(host.phased_calls), 1)

    def test_whitelist_finishes_on_audio_timeout_and_restarts(self) -> None:
        plugin, host, now = self._make_plugin(sync_offsets_ms={"builtin": 0})
        init = AudioSample(
            rms=0.08,
            bpm=144.0,
            music_app=True,
            beat_seq=1,
            beat_t_mono_ms=100_000.0,
        )
        self.assertTrue(plugin._start_dance(init))
        snap0 = plugin._beat_clock.sample(now[0])
        self.assertTrue(snap0.locked)
        self.assertAlmostEqual(snap0.locked_bpm, 144.0)

        host.phased_on_loop_entered()
        now[0] += 1.0
        plugin._on_render_tick()
        self.assertGreater(host.sync_calls[-1][1], 0.0)
        sync_calls = len(host.sync_calls)

        now[0] += 0.6
        plugin._on_render_tick()
        self.assertIsNone(host.loop_progress)
        self.assertEqual(len(host.sync_calls), sync_calls)
        self.assertIsNone(host.glow_calls[-1][1])
        host.pet_state_changed.emit("happy")
        self.assertEqual(host.refresh_calls, [])
        host.phased_on_finished()
        self.assertFalse(plugin._dance_active)
        self.assertEqual(host.end_calls, [("music_dance", True)])

        plugin._handle_sample(
            AudioSample(
                rms=0.08,
                bpm=96.0,
                music_app=True,
                beat_seq=2,
                beat_t_mono_ms=now[0] * 1000.0,
            )
        )
        snap_restarted = plugin._beat_clock.sample(now[0])
        self.assertTrue(snap_restarted.locked)
        self.assertAlmostEqual(snap_restarted.locked_bpm, 96.0)
        self.assertTrue(plugin._dance_active)

    def test_whitelist_is_required_to_start_and_continue_dancing(self) -> None:
        plugin, host, now = self._make_plugin()
        proc = _LineBufferedFakeProcess()
        plugin._connector._process = proc  # type: ignore[assignment]
        other = AudioSample(rms=0.1, bpm=120, beat_seq=1, beat_t_mono_ms=now[0] * 1000)
        plugin._handle_sample(other)
        now[0] += 1.0
        plugin._handle_sample(other)
        self.assertEqual(host.phased_calls, [])
        self.assertEqual(plugin._start_hold_ms, 0.0)

        whitelisted = replace(other, music_app=True)
        plugin._handle_sample(whitelisted)
        now[0] += 0.6
        plugin._handle_sample(whitelisted)
        now[0] += 0.3
        proc.feed(b'{"rms": 0.1, "music_app": false}\n{"rms": 0.1, "music_app": true}\n')
        plugin._connector._on_output_ready()
        self.assertFalse(plugin._dance_active)
        self.assertEqual(plugin._start_hold_ms, 0.0)

        now[0] += (START_HOLD_MS + 10) / 1000
        plugin._handle_sample(whitelisted)
        self.assertTrue(plugin._dance_active)
        plugin._handle_sample(other)
        self.assertFalse(plugin._dance_active)
        self.assertEqual(host.end_calls, [("music_dance", True)])

        plugin._handle_sample(whitelisted)
        self.assertFalse(plugin._dance_active)
        now[0] += (START_HOLD_MS + 10) / 1000
        plugin._handle_sample(whitelisted)
        self.assertTrue(plugin._dance_active)

        host.interaction_active = True
        plugin._handle_sample(other)
        host.interaction_active = False
        host.interaction_finished.emit()
        self.assertFalse(plugin._dance_active)

    def test_dance_glow_follows_beat_rms_and_clears_on_stop_or_preempt(self) -> None:
        init = AudioSample(rms=0.12, bpm=120.0, beat_phase=0.0, music_app=True)
        mid = AudioSample(rms=0.12, bpm=120.0, beat_phase=0.5, music_app=True)
        lost_beat = AudioSample(rms=0.12, bpm=0.0, music_app=True)

        self.assertEqual(compute_dance_glow(AudioSample(rms=0.0), hue=0.5), (None, 0.0))
        self.assertEqual(compute_dance_glow(lost_beat, hue=0.25), (None, 0.0))

        # phase=0.0 落重拍峰值，phase=0.5 落拍中，非对称包络对比度显著
        on_color, on_blur = compute_dance_glow(init, hue=0.5)
        off_color, off_blur = compute_dance_glow(mid, hue=0.5)
        assert on_color is not None and off_color is not None
        self.assertGreater(on_color.alpha(), off_color.alpha() * 3)
        self.assertGreater(on_blur, off_blur * 2.0)

        # 起舞推光、推进色相，停舞与抢占均清光
        plugin, host, now = self._make_plugin(beat_sync=False, sync_offsets_ms={"builtin": 0})
        self.assertTrue(plugin._start_dance(init))
        self.assertEqual(len(host.glow_calls), 1)
        first_color = host.glow_calls[-1][1]
        assert first_color is not None

        now[0] += 1.0  # +2.0 整拍 -> 仍在重拍 phase=0.0，色相推进
        plugin._handle_sample(init)
        plugin._on_render_tick()
        second_color = host.glow_calls[-1][1]
        assert second_color is not None
        self.assertNotAlmostEqual(first_color.hsvHueF(), second_color.hsvHueF(), places=3)

        # 失拍时 glow_without_bpm=True 沿用 MasterBeatClock 120 BPM (250ms 推进半拍，亮度与半径骤降)
        now[0] += 0.25
        plugin._handle_sample(lost_beat)
        plugin._on_render_tick()
        held_mid_color, held_mid_blur = host.glow_calls[-1][1], host.glow_calls[-1][2]
        assert held_mid_color is not None
        self.assertLess(held_mid_color.alpha(), second_color.alpha() / 3)
        self.assertLess(held_mid_blur, host.glow_calls[-2][2] / 2.0)

        now[0] += 0.25  # 再过 250ms 回到下一整拍，重新弹出亮光
        plugin._handle_sample(lost_beat)
        plugin._on_render_tick()
        held_peak_color = host.glow_calls[-1][1]
        assert held_peak_color is not None
        self.assertGreater(held_peak_color.alpha(), held_mid_color.alpha() * 3)

        plugin._stop_dance(resume_mode=True)
        self.assertEqual(host.glow_calls[-1], ("music_dance", None, 0.0))

        self.assertTrue(plugin._start_dance(init))
        host.preempt()
        self.assertEqual(host.glow_calls[-1], ("music_dance", None, 0.0))

        # Bug #8b: glow_without_bpm=False 有 BPM 时亮，失拍样本到达立刻熄灯
        plugin_nobpm, host_nobpm, now_nobpm = self._make_plugin(beat_sync=False, glow_without_bpm=False)
        self.assertTrue(plugin_nobpm._start_dance(init))
        self.assertIsNotNone(host_nobpm.glow_calls[-1][1])
        now_nobpm[0] += 0.1
        plugin_nobpm._handle_sample(lost_beat)
        self.assertEqual(host_nobpm.glow_calls[-1], ("music_dance", None, 0.0))

        # glow_px / glow_decay / glow_min_ratio 支持配置、0 关闭、非法值回退默认值
        _, blur_16 = compute_dance_glow(init, hue=0.5, max_blur_px=16.0)
        _, blur_32 = compute_dance_glow(init, hue=0.5, max_blur_px=32.0)
        self.assertAlmostEqual(blur_32, blur_16 * 2.0)
        self.assertEqual(compute_dance_glow(init, hue=0.5, max_blur_px=0.0), (None, 0.0))

        soft_c, soft_b = compute_dance_glow(mid, hue=0.5, decay=1.5, min_ratio=0.4)
        sharp_c, sharp_b = compute_dance_glow(mid, hue=0.5, decay=5.0, min_ratio=0.05)
        assert soft_c is not None and sharp_c is not None
        self.assertGreater(soft_c.alpha(), sharp_c.alpha())
        self.assertGreater(soft_b, sharp_b)

        plugin_off, host_off, _ = self._make_plugin(beat_sync=False, glow_px=0)
        self.assertTrue(plugin_off._start_dance(init))
        self.assertEqual(host_off.glow_calls, [])

        plugin_bad, host_bad, _ = self._make_plugin(
            beat_sync=False, glow_px="bad", glow_decay="bad", glow_min_ratio="bad"
        )
        self.assertTrue(plugin_bad._start_dance(init))
        self.assertAlmostEqual(host_bad.glow_calls[-1][2], on_blur)

    def test_atomic_60fps_sync_loop_anchoring_single_repeat_and_interaction_reanchor(self) -> None:
        plugin, host, now = self._make_plugin(
            sync_offsets_ms={"builtin": 0},
            single_insert_chance=1.0,
            single_repeat_min=2,
            single_repeat_max=2,
            phased_modes=["dance_music_1"],
        )
        host.loop_progress = (0, 1000)  # 2 拍循环
        beat1 = AudioSample(
            rms=0.20,
            bpm=120.0,
            music_app=True,
            beat_seq=1,
            beat_t_mono_ms=100_000.0,
        )
        self.assertTrue(plugin._start_dance(beat1))
        # start 阶段未进入 loop：不得提前同步帧进度
        self.assertIsNone(plugin._clip_start_beat)
        self.assertEqual(host.sync_calls, [])

        # 推进到 0.30 拍处触发 on_loop_entered：锚定至下一整拍 1.0，未到整拍前钉在 0.0ms
        now[0] += 0.15  # beat_pos = 0.30 -> ceil = 1.0
        assert host.phased_on_loop_entered is not None
        host.phased_on_loop_entered()
        self.assertEqual(plugin._clip_start_beat, 1.0)
        plugin._on_render_tick()
        self.assertEqual(host.sync_calls[-1], ("music_dance", 0.0))

        # 到达整拍 beat_pos = 1.00 (t=100.50)：同一 _on_render_tick 内动作 0ms 切帧且光效达峰值
        host.sync_calls.clear()
        host.glow_calls.clear()
        now[0] = 100.50
        plugin._on_render_tick()
        self.assertEqual(len(host.sync_calls), 1)
        self.assertAlmostEqual(host.sync_calls[0][1], 0.0, places=4)
        self.assertEqual(len(host.glow_calls), 1)
        peak_color, peak_blur = host.glow_calls[0][1], host.glow_calls[0][2]
        assert peak_color is not None
        expected_peak_blur = compute_dance_glow(beat1, hue=plugin._glow_hue, phase=0.0)[1]
        self.assertAlmostEqual(peak_blur, expected_peak_blur, places=5)

        # 半拍后 (beat_pos = 1.50 -> elapsed=250ms)，光效与帧同步在同一 tick 同步衰减推进
        now[0] = 100.75
        plugin._on_render_tick()
        self.assertAlmostEqual(host.sync_calls[-1][1], 250.0, places=3)
        mid_blur = host.glow_calls[-1][2]
        self.assertLess(mid_blur, peak_blur * 0.5)

        # Bug #4：互动拖拽 5s 未改 pet_state (_pending_state_sync=False)，恢复时必须重锚 _clip_start_beat
        host.interaction_active = True
        now[0] += 5.0  # +10 拍
        plugin._handle_sample(replace(beat1, beat_seq=2, beat_t_mono_ms=105_500.0))
        host.interaction_active = False
        host.interaction_finished.emit()
        snap_after_drag = plugin._beat_clock.sample(now[0])
        self.assertGreaterEqual(plugin._clip_start_beat, math.floor(snap_after_drag.beat_pos))
        plugin._on_render_tick()
        self.assertLess(host.sync_calls[-1][1], NATIVE_BEAT_MS)

        # Bug #3：phased 结束切入 dance_single 首轮重锚，连播第 2 轮保持累加零漂移，末轮回 phased 清空锚点
        assert host.phased_on_finished is not None
        now[0] = 106.10  # beat_pos = 12.20 -> _clip_start_beat = 13.0
        host.phased_on_finished()
        self.assertTrue(plugin._playing_single)
        self.assertEqual(plugin._clip_start_beat, 13.0)

        def _wrap_single(_elapsed: float) -> None:
            cb = host.single_on_finished
            if cb is not None:
                cb()

        host.sync_on_wrap = _wrap_single
        now[0] = 107.60  # beat_pos = 15.20 -> elapsed = (15.2 - 13.0)*500 = 1100 >= 1000 -> wrap!
        plugin._handle_sample(replace(beat1, beat_seq=3, beat_t_mono_ms=107_500.0))
        plugin._on_render_tick()
        # 第 1 轮播完自动进第 2 轮 single：_clip_start_beat 精确累加 +2.0 拍至 15.0，并在同 tick 同步第 2 轮 100ms
        self.assertTrue(plugin._playing_single)
        self.assertEqual(len(host.single_calls), 2)
        self.assertAlmostEqual(plugin._clip_start_beat, 15.0, places=6)
        self.assertAlmostEqual(host.sync_calls[-1][1], 100.0, places=2)

        # 第 2 轮播完回到下一段 phased (start 阶段)：_clip_start_beat 置 None 且有界循环安全退出不抛异常
        now[0] = 108.60  # beat_pos = 17.20 -> >= 1000ms -> single 全部结束回 phased
        plugin._handle_sample(replace(beat1, beat_seq=4, beat_t_mono_ms=108_500.0))
        plugin._on_render_tick()
        self.assertFalse(plugin._playing_single)
        self.assertIsNone(plugin._clip_start_beat)

    def test_loop_wrap_follows_the_source_beat_after_tempo_or_phase_change(self) -> None:
        for bpm, source_beat_t, beats_until_wrap in (
            (136.0, 100.86, 0),
            (110.0, 100.62, 1),
            (120.0, 100.68, 1),
        ):
            with self.subTest(bpm=bpm):
                plugin, host, now = self._make_plugin(sync_offsets_ms={"builtin": 0})
                host.loop_progress = (0, 1000)
                wrapped = []
                host.sync_on_wrap = wrapped.append
                first = AudioSample(
                    rms=0.2, bpm=120, music_app=True,
                    beat_seq=1, beat_t_mono_ms=100_000,
                )
                self.assertTrue(plugin._start_dance(first))
                host.phased_on_loop_entered()

                changed = replace(first, bpm=bpm, beat_seq=2, beat_t_mono_ms=source_beat_t * 1000)
                wrap_t = source_beat_t + beats_until_wrap * 60 / bpm
                now[0] = wrap_t - 0.03
                if beats_until_wrap:
                    plugin._handle_sample(changed)
                plugin._on_render_tick()
                self.assertEqual(wrapped, [])

                now[0] = wrap_t
                if not beats_until_wrap:
                    plugin._handle_sample(changed)
                plugin._on_render_tick()
                self.assertEqual(wrapped, [1000])
                self.assertAlmostEqual(host.sync_calls[-1][1], 0.0)
                expected_blur = compute_dance_glow(changed, hue=plugin._glow_hue, phase=0.0)[1]
                self.assertAlmostEqual(host.glow_calls[-1][2], expected_blur)

                now[0] += 30 / bpm
                plugin._on_render_tick()
                self.assertAlmostEqual(host.sync_calls[-1][1], NATIVE_BEAT_MS / 2)

    def test_dev_hud_20hz_status_clickable_nudge_and_atomic_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_file = Path(tmpdir) / "plugin_config" / "music_dance.json"
            cfg_file.parent.mkdir(parents=True, exist_ok=True)
            cfg_file.write_text(
                json.dumps({"enabled": True, "custom_key": "keep_me"}, ensure_ascii=False),
                encoding="utf-8",
            )

            plugin, host, now = self._make_plugin(
                config_save_path=cfg_file,
                dev_mode=True,
                sync_offsets_ms={"builtin": -20, "wired": -20, "bluetooth": 120},
            )
            sample_bt = AudioSample(
                rms=0.18,
                bpm=128.4,
                music_app=True,
                audio_route="bluetooth",
                beat_seq=1,
                beat_t_mono_ms=100_000.0,
            )
            plugin._handle_sample(sample_bt)
            hud = plugin._dev_window
            assert hud is not None
            self.assertTrue(hud.isVisible())
            self.assertEqual(hud._status_label.text(), "BPM 128.4 · err -120ms")
            self.assertEqual(hud._route_label.text(), "[蓝牙] 延迟 +120ms")

            # 点击 [早10] / [晚10] / [重置]：更新主时钟、无回退且原子写盘保留既有字段
            pos_before = plugin._beat_clock.sample(now[0]).beat_pos
            hud._early_btn.click()
            self.assertEqual(plugin._beat_clock.visual_delay_ms, 110)
            self.assertEqual(hud._route_label.text(), "[蓝牙] 延迟 +110ms")
            self.assertGreaterEqual(plugin._beat_clock.sample(now[0] + 0.02).beat_pos, pos_before)

            saved = json.loads(cfg_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["custom_key"], "keep_me")
            self.assertEqual(saved["sync_offsets_ms"]["bluetooth"], 110)
            self.assertFalse(cfg_file.with_suffix(".json.tmp").exists())

            hud._late_btn.click()
            hud._late_btn.click()
            self.assertEqual(plugin._beat_clock.visual_delay_ms, 130)
            self.assertEqual(hud._route_label.text(), "[蓝牙] 延迟 +130ms")

            hud._reset_btn.click()
            self.assertEqual(
                plugin._beat_clock.visual_delay_ms,
                DEFAULT_SYNC_OFFSETS_MS["bluetooth"],
            )
            saved_reset = json.loads(cfg_file.read_text(encoding="utf-8"))
            self.assertEqual(
                saved_reset["sync_offsets_ms"]["bluetooth"],
                DEFAULT_SYNC_OFFSETS_MS["bluetooth"],
            )

            # 注入 settings 但未显式传 config_save_path 时绝不污染磁盘配置
            plugin_mem, _, _ = self._make_plugin(dev_mode=True)
            self.assertIsNone(plugin_mem._config_save_path)
            plugin_mem._handle_sample(sample_bt)
            assert plugin_mem._dev_window is not None
            plugin_mem._dev_window._early_btn.click()
            self.assertEqual(plugin_mem._beat_clock.visual_delay_ms, 110)

            # pipe 积压多拍时 earlier 的有效 beat_seq 也会喂入 MasterBeatClock
            proc = _LineBufferedFakeProcess()
            plugin_mem._connector._process = proc  # type: ignore[assignment]
            now_ms_1 = int(plugin_mem._clock() * 1000)
            proc.feed(
                f'{{"rms":0.2,"bpm":120.0,"beat_seq":10,"beat_t_mono_ms":{now_ms_1}}}\n'.encode()
                + f'{{"rms":0.2,"bpm":120.0,"beat_seq":11,"beat_t_mono_ms":{now_ms_1 + 20}}}\n'.encode()
            )
            plugin_mem._connector._on_output_ready()
            self.assertEqual(plugin_mem._beat_clock._last_beat_seq, 11)

    def test_start_threshold_zero_requires_positive_rms_everywhere(self) -> None:
        plugin, host, now = self._make_plugin(start_threshold=0.0, beat_sync=False)
        proc = _LineBufferedFakeProcess()
        plugin._connector._process = proc  # type: ignore[assignment]

        # 50ms 有声块后连续 900ms rms=0.0 + music_app=True（模拟 1.5s 滑动窗拖尾）：绝不起舞
        plugin._handle_sample(AudioSample(rms=0.05, music_app=True))
        for _ in range(18):
            now[0] += 0.05
            plugin._handle_sample(AudioSample(rms=0.0, music_app=True))
        self.assertFalse(plugin._dance_active)
        self.assertFalse(plugin._start_holding)
        self.assertEqual(plugin._start_hold_ms, 0.0)

        # 积压批中出现 rms=0.0 同样打断待机起舞计时
        plugin._handle_sample(AudioSample(rms=0.05, music_app=True))
        now[0] += 0.50
        plugin._handle_sample(AudioSample(rms=0.05, music_app=True))
        self.assertEqual(plugin._start_hold_ms, 500.0)
        now[0] += 0.40
        proc.feed(
            b'{"rms": 0.05, "music_app": true}\n'
            b'{"rms": 0.0, "music_app": true}\n'
            b'{"rms": 0.05, "music_app": true}\n'
        )
        plugin._connector._on_output_ready()
        self.assertFalse(plugin._dance_active)
        self.assertEqual(plugin._start_hold_ms, 0.0)

        # 超时收尾时若最后样本 rms=0.0，绝不预置 _start_hold_ms
        self.assertTrue(plugin._start_dance(AudioSample(rms=0.0, music_app=True)))
        plugin._stop_after_audio_timeout()
        self.assertFalse(plugin._dance_active)
        self.assertFalse(plugin._start_holding)
        self.assertEqual(plugin._start_hold_ms, 0.0)
        self.assertEqual(host.end_calls[-1], ("music_dance", True))

    def test_macho_arch_detection_and_failure_dialogs_sync_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            arm64_bin = tmp / "arm64_helper"
            arm64_bin.write_bytes(struct.pack("<II", 0xFEEDFACF, 0x0100000C) + b"\x00" * 24)
            x64_bin = tmp / "x64_helper"
            x64_bin.write_bytes(struct.pack("<II", 0xFEEDFACF, 0x01000007) + b"\x00" * 24)
            fat_bin = tmp / "fat_helper"
            fat_bin.write_bytes(
                struct.pack(">II", 0xCAFEBABE, 2)
                + struct.pack(">IIIII", 0x01000007, 3, 0, 0, 0)
                + struct.pack(">IIIII", 0x0100000C, 0, 0, 0, 0)
            )
            self.assertEqual(detect_macho_arches(arm64_bin), {"arm64"})
            self.assertEqual(detect_macho_arches(x64_bin), {"x86_64"})
            self.assertEqual(detect_macho_arches(fat_bin), {"arm64", "x86_64"})
            self.assertEqual(detect_macho_arches(tmp / "missing"), set())

            # 1) arm64 二进制在非 Rosetta x86_64 主机：先尝试启动，FailedToStart 后才归因 arch_mismatch
            plugin, host, _ = self._make_plugin()
            proc = MagicMock()
            proc.state.return_value = QProcess.ProcessState.NotRunning
            plugin._connector._process = proc
            with (
                patch("plugins.music_dance.connector.resolve_helper_binary", return_value=arm64_bin),
                patch("plugins.music_dance.connector.platform.machine", return_value="x86_64"),
                patch("plugins.music_dance.connector._is_rosetta_process", return_value=False),
                patch("plugins.music_dance.plugin.platform.machine", return_value="x86_64"),
            ):
                self.assertTrue(plugin._start_helper())
                proc.start.assert_called_once()
                plugin._connector._on_process_error(QProcess.ProcessError.FailedToStart)
            self.assertFalse(plugin.is_enabled())
            self.assertEqual(host.state_changed_calls, 1)
            dlg = plugin._active_dialog
            assert dlg is not None
            self.assertEqual(dlg.windowModality(), Qt.WindowModality.NonModal)
            self.assertIn("x86_64", dlg.text())
            self.assertIn("build.py", dlg.text())
            btn_map = {b.text(): b for b in dlg.buttons()}
            self.assertEqual(set(btn_map), {"打开系统设置", "关闭"})
            with patch("plugins.music_dance.plugin.QDesktopServices.openUrl") as open_url:
                btn_map["打开系统设置"].click()
            open_url.assert_called_once()
            self.assertIn("Privacy_ScreenCapture", open_url.call_args.args[0].toString())
            self.assertIsNone(plugin._active_dialog)

            # 2) Rosetta (x86_64 进程跑在 Apple Silicon) 不拦 arm64 helper；即使 FailedToStart 也报 process_exited
            plugin_ros, host_ros, _ = self._make_plugin()
            proc_ros = MagicMock()
            proc_ros.state.return_value = QProcess.ProcessState.NotRunning
            plugin_ros._connector._process = proc_ros
            with (
                patch("plugins.music_dance.connector.resolve_helper_binary", return_value=arm64_bin),
                patch("plugins.music_dance.connector.platform.machine", return_value="x86_64"),
                patch("plugins.music_dance.connector._is_rosetta_process", return_value=True),
            ):
                self.assertTrue(plugin_ros._start_helper())
                proc_ros.start.assert_called_once()
                plugin_ros._connector._on_process_error(QProcess.ProcessError.FailedToStart)
            self.assertFalse(plugin_ros.is_enabled())
            assert plugin_ros._active_dialog is not None
            self.assertIn("macOS 14.2", plugin_ros._active_dialog.text())
            self.assertNotIn("build.py", plugin_ros._active_dialog.text())
            # 面板重新启用成功时应关闭上一轮残留的非模态故障弹窗
            with patch("plugins.music_dance.connector.resolve_helper_binary", return_value=arm64_bin):
                plugin_ros.set_enabled(True)
            self.assertTrue(plugin_ros.is_enabled())
            self.assertIsNone(plugin_ros._active_dialog)

            # 3) x86_64 二进制在 x86_64 主机正常启动；运行后退出报 process_exited 而非误导重编
            plugin2, host2, _ = self._make_plugin()
            proc2 = MagicMock()
            proc2.state.return_value = QProcess.ProcessState.NotRunning
            plugin2._connector._process = proc2
            with (
                patch("plugins.music_dance.connector.resolve_helper_binary", return_value=x64_bin),
                patch("plugins.music_dance.connector.platform.machine", return_value="x86_64"),
                patch("plugins.music_dance.connector._is_rosetta_process", return_value=False),
            ):
                self.assertTrue(plugin2._start_helper())
            proc2.start.assert_called_once()
            plugin2._connector._on_process_finished()
            self.assertFalse(plugin2.is_enabled())
            self.assertEqual(host2.state_changed_calls, 1)
            dlg2 = plugin2._active_dialog
            assert dlg2 is not None
            self.assertIn("macOS 14.2", dlg2.text())
            self.assertNotIn("build.py", dlg2.text())
            plugin2.shutdown()
            self.assertIsNone(plugin2._active_dialog)

    def test_silent_tap_prompts_once_and_handles_three_actions(self) -> None:
        # 1) 打开系统设置
        plugin1, host1, _ = self._make_plugin(beat_sync=False)
        plugin1._handle_sample(AudioSample(rms=0.0, music_app=False, silent_tap=True))
        dlg1 = plugin1._active_dialog
        assert dlg1 is not None
        self.assertEqual(dlg1.windowModality(), Qt.WindowModality.NonModal)
        self.assertIn("录屏与系统音频录制", dlg1.text())
        self.assertIn("可能", dlg1.text())
        btns1 = {b.text(): b for b in dlg1.buttons()}
        self.assertEqual(set(btns1), {"打开系统设置", "忽略", "关闭插件"})
        with patch("plugins.music_dance.plugin.QDesktopServices.openUrl") as open_url:
            btns1["打开系统设置"].click()
        open_url.assert_called_once()
        self.assertEqual(
            open_url.call_args.args[0].toString(),
            "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
        )
        self.assertTrue(plugin1.is_enabled())
        self.assertEqual(host1.state_changed_calls, 0)

        # 2) 忽略：单次会话不再重复弹窗，插件保持开启
        plugin2, host2, _ = self._make_plugin(beat_sync=False)
        plugin2._handle_sample(AudioSample(rms=0.0, music_app=False, silent_tap=True))
        dlg2 = plugin2._active_dialog
        assert dlg2 is not None
        {b.text(): b for b in dlg2.buttons()}["忽略"].click()
        self.assertIsNone(plugin2._active_dialog)
        self.assertTrue(plugin2.is_enabled())
        self.assertEqual(host2.state_changed_calls, 0)
        plugin2._handle_sample(AudioSample(rms=0.0, music_app=False, silent_tap=True))
        self.assertIsNone(plugin2._active_dialog)

        # 3) 关闭插件：禁用并触发 notify_plugin_state_changed
        plugin3, host3, _ = self._make_plugin(beat_sync=False)
        plugin3._handle_sample(AudioSample(rms=0.0, music_app=False, silent_tap=True))
        dlg3 = plugin3._active_dialog
        assert dlg3 is not None
        {b.text(): b for b in dlg3.buttons()}["关闭插件"].click()
        self.assertIsNone(plugin3._active_dialog)
        self.assertFalse(plugin3.is_enabled())
        self.assertEqual(host3.state_changed_calls, 1)

        # 4) 批处理中前帧 silent_tap=True、末帧全零仍弹窗；但若末帧已有真实音量则不误弹
        plugin4, _, _ = self._make_plugin(beat_sync=False)
        plugin4._on_samples_batch(
            [
                AudioSample(rms=0.0, silent_tap=True),
                AudioSample(rms=0.0, silent_tap=False),
            ]
        )
        self.assertIsNotNone(plugin4._active_dialog)

        plugin5, _, _ = self._make_plugin(beat_sync=False)
        plugin5._on_samples_batch(
            [
                AudioSample(rms=0.0, silent_tap=True),
                AudioSample(rms=0.1, silent_tap=False),
            ]
        )
        self.assertIsNone(plugin5._active_dialog)

    def test_export_rejects_plugin_with_helpers_dir_missing_executable_binary(self) -> None:
        import export as export_mod

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            plugin_dir = root / "plugins" / "music_dance"
            (plugin_dir / "helpers" / "btrack" / "bin").mkdir(parents=True)
            (plugin_dir / "plugin.py").write_text("# stub\n", encoding="utf-8")

            with patch.object(export_mod, "ROOT", root):
                with self.assertRaises(RuntimeError):
                    export_mod._plugin_pyinstaller_args()

                helper_bin = plugin_dir / "helpers" / "btrack" / "bin" / "audio_helper"
                helper_bin.write_bytes(b"#!/bin/sh\n")
                helper_bin.chmod(0o644)
                with self.assertRaises(RuntimeError):
                    export_mod._plugin_pyinstaller_args()

                helper_bin.chmod(0o755)
                args = export_mod._plugin_pyinstaller_args()
                self.assertIn("--add-binary", args)
                self.assertIn(f"{helper_bin}:plugins/music_dance/helpers/btrack/bin", args)


if __name__ == "__main__":
    unittest.main()
