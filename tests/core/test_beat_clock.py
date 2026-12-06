from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = next(path for path in Path(__file__).resolve().parents if (path / "main.py").is_file())
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.playback.beat_clock import (
    BEAT_LOSS_UNLOCK_SEC,
    DEFAULT_SYNC_OFFSETS_MS,
    MasterBeatClock,
)


def _sample(
    *,
    bpm: float = 120.0,
    beat_seq: int = 0,
    beat_t_mono_ms: float = 0.0,
    audio_route: str = "builtin",
) -> SimpleNamespace:
    return SimpleNamespace(
        bpm=bpm,
        beat_seq=beat_seq,
        beat_t_mono_ms=beat_t_mono_ms,
        audio_route=audio_route,
    )


class MasterBeatClockTest(unittest.TestCase):
    def test_offsets_estimated_tempo_and_reset_beat_seq(self) -> None:
        clock = MasterBeatClock(
            {"builtin": -999, "wired": 15.6, "bluetooth": True, "unknown": 50}
        )
        self.assertEqual(
            clock.sync_offsets_ms(),
            {"builtin": -400, "wired": 16, "bluetooth": DEFAULT_SYNC_OFFSETS_MS["bluetooth"]},
        )
        self.assertEqual(clock.audio_route, "builtin")
        self.assertEqual(clock.visual_delay_ms, -400)

        # 只有 BPM 时，轮换时采用估算速度，保持未锁拍。
        snap = clock.observe(_sample(bpm=68.0, beat_seq=0), 100.0)
        self.assertFalse(snap.locked)
        self.assertEqual(snap.locked_bpm, 120.0)
        snap, _ = clock.align_loop(100.0)
        self.assertEqual(snap.locked_bpm, 68.0)
        self.assertEqual(clock._fold_mult, 2.0)
        for invalid in (float("nan"), True):
            clock.observe(_sample(bpm=invalid), 100.0)
            snap, _ = clock.align_loop(100.0)
            self.assertEqual(snap.locked_bpm, 120.0)

        # 缺少时间戳时不消费序号，补齐时间戳后照常锁定。
        clock2 = MasterBeatClock()
        snap_missing = clock2.observe(_sample(beat_seq=5), 10.0)
        self.assertFalse(snap_missing.locked)
        snap_ok = clock2.observe(
            _sample(beat_seq=5, beat_t_mono_ms=10000.0), 10.05
        )
        self.assertTrue(snap_ok.locked)

        clock2.sample(10.05 + BEAT_LOSS_UNLOCK_SEC + 0.1)
        clock2.reset_beat_seq()
        snap_re = clock2.observe(
            _sample(bpm=125.0, beat_seq=5, beat_t_mono_ms=12000.0), 12.0
        )
        self.assertTrue(snap_re.locked)
        self.assertEqual(snap_re.locked_bpm, 125.0)

    def test_bpm_jitter_convergence_and_strict_monotonicity(self) -> None:
        clock = MasterBeatClock({"builtin": 0})
        t = 50.0
        prev_pos = -1.0
        seq = 0
        next_beat_t = 50.0
        errors_ms: list[float] = []

        for step in range(400):  # 20s @ 20Hz
            t = 50.0 + step * 0.05
            if t + 1e-9 >= next_beat_t:
                seq += 1
                jitter_bpm = 120.0 + (4.0 if seq % 2 == 0 else -4.0)
                jitter_t = next_beat_t + (0.008 if seq % 3 == 0 else -0.006)
                snap = clock.observe(
                    _sample(
                        bpm=jitter_bpm,
                        beat_seq=seq,
                        beat_t_mono_ms=jitter_t * 1000.0,
                    ),
                    t,
                )
                errors_ms.append(abs(snap.phase_err_ms))
                next_beat_t += 0.5
            else:
                snap = clock.sample(t)

            self.assertGreaterEqual(snap.beat_pos, prev_pos)
            self.assertEqual(snap.beat_index, math.floor(snap.beat_pos))
            self.assertGreaterEqual(snap.beat_phase, 0.0)
            self.assertLess(snap.beat_phase, 1.0)
            prev_pos = snap.beat_pos

        self.assertTrue(snap.locked)
        self.assertAlmostEqual(snap.locked_bpm, 120.0, delta=3.5)
        self.assertLess(sum(errors_ms[-8:]) / 8.0, 12.0)

        # 反向时间与任意偏置微调下依然严格单调不减
        snap_back = clock.sample(t - 0.2)
        self.assertGreaterEqual(snap_back.beat_pos, prev_pos)
        clock.nudge_route_offset(-400, t)
        snap_after = clock.sample(t + 0.02)
        self.assertGreaterEqual(snap_after.beat_pos, snap_back.beat_pos)

    def test_three_tier_octave_folding_even_beat_lock_and_hysteresis(self) -> None:
        clock = MasterBeatClock()
        for bpm, expected in (
            (78.0, 1.0),
            (75.0, 2.0),
            (78.0, 2.0),
            (81.0, 1.0),
            (165.0, 1.0),
            (170.0, 0.5),
            (165.0, 0.5),
            (160.0, 1.0),
            (70.0, 2.0),
            (175.0, 0.5),  # 单次 70 -> 175 直跳
            (68.0, 2.0),   # 单次 175 -> 68 直跳
        ):
            clock._update_fold_mult(bpm)
            self.assertEqual(clock._fold_mult, expected, f"bpm={bpm}")

        # 2.0x 严格锁偶拍（Bug #6）：初始处于奇数拍 3.0，音频拍应把时钟拉向偶拍
        slow_clock = MasterBeatClock({"builtin": 0})
        slow_clock._anchor_t = 10.0
        slow_clock._anchor_beat = 3.0  # 奇数拍
        slow_clock._locked_bpm = 65.0
        slow_clock._fold_mult = 2.0
        slow_clock._locked = True
        slow_clock._last_beat_obs_t = 10.0

        beat_period = 60.0 / 65.0
        for i in range(1, 25):
            beat_t = 10.0 + i * beat_period
            for sub in range(1, 5):
                sub_t = beat_t - beat_period + sub * (beat_period / 4.0)
                if sub < 4:
                    slow_clock.sample(sub_t)
                else:
                    snap = slow_clock.observe(
                        _sample(
                            bpm=65.0,
                            beat_seq=i,
                            beat_t_mono_ms=beat_t * 1000.0,
                        ),
                        beat_t,
                    )
        # 24 拍后应稳定锁定在偶拍（beat_pos / 2.0 接近整数，误差 < 0.05 拍）
        self.assertLess(abs(((snap.beat_pos / 2.0 + 0.5) % 1.0) - 0.5), 0.05)

        # 0.5x 半拍锁相（180 BPM -> 有效 90 BPM）
        fast_clock = MasterBeatClock({"builtin": 0})
        fast_clock.observe(_sample(bpm=180.0, beat_seq=1, beat_t_mono_ms=1000.0), 1.0)
        self.assertEqual(fast_clock._fold_mult, 0.5)
        self.assertEqual(fast_clock._effective_bpm(), 90.0)
        for i in range(2, 20):
            bt = 1.0 + (i - 1) * (60.0 / 180.0)
            snap_fast = fast_clock.observe(
                _sample(bpm=180.0, beat_seq=i, beat_t_mono_ms=bt * 1000.0), bt
            )
        self.assertLess(abs(snap_fast.phase_err_ms), 5.0)

    def test_analytic_nudge_and_reset_route_offset_without_overshoot(self) -> None:
        # Bug #7：正负对称解析冲量积分位移恰好等于 -applied ms 且零过冲
        for delta_ms in (50, -50):
            ref = MasterBeatClock({"bluetooth": 120})
            nudged = MasterBeatClock({"bluetooth": 120})
            for c in (ref, nudged):
                c.observe(
                    _sample(
                        bpm=120.0,
                        beat_seq=1,
                        beat_t_mono_ms=10000.0,
                        audio_route="bluetooth",
                    ),
                    10.0,
                )
            # 先把初锁瞬态跑平
            t = 10.0
            for _ in range(400):
                t += 0.01
                ref.sample(t)
                nudged.sample(t)

            base_diff = nudged.sample(t).beat_pos - ref.sample(t).beat_pos
            self.assertAlmostEqual(base_diff, 0.0, places=6)

            new_offset = nudged.nudge_route_offset(delta_ms, t)
            self.assertEqual(new_offset, 120 + delta_ms)
            expected_shift = -(delta_ms / 1000.0) * (120.0 / 60.0)

            diffs: list[float] = []
            for _ in range(int(6.0 / 0.005)):  # 6s >> TAU_PULL_SEC(0.45s)
                t += 0.005
                diffs.append(nudged.sample(t).beat_pos - ref.sample(t).beat_pos)

            self.assertAlmostEqual(diffs[-1], expected_shift, delta=0.003)
            if expected_shift < 0:
                self.assertGreaterEqual(min(diffs), expected_shift - 0.002)
            else:
                self.assertLessEqual(max(diffs), expected_shift + 0.002)

            # reset_route_offset 反向恢复并钳制 [-400, 400]
            self.assertEqual(nudged.nudge_route_offset(1000, t), 400)
            self.assertEqual(nudged.reset_route_offset(t), DEFAULT_SYNC_OFFSETS_MS["bluetooth"])

        # 锁拍态热切换音频路由（builtin -20ms -> bluetooth +120ms）自动施加平滑冲量且不回退
        live = MasterBeatClock({"builtin": -20, "bluetooth": 120})
        live.observe(_sample(bpm=120.0, beat_seq=1, beat_t_mono_ms=20000.0, audio_route="builtin"), 20.0)
        p0 = live.sample(21.0).beat_pos
        live.observe(_sample(bpm=120.0, beat_seq=1, beat_t_mono_ms=20000.0, audio_route="bluetooth"), 21.05)
        self.assertEqual(live.audio_route, "bluetooth")
        self.assertEqual(live.visual_delay_ms, 120)
        self.assertLess(live._rate_scale, 1.0)
        self.assertGreaterEqual(live.sample(21.10).beat_pos, p0)

    def test_tempo_switch_uses_first_valid_beat_and_lock_expires(self) -> None:
        clock = MasterBeatClock({"builtin": 0})
        clock.observe(_sample(bpm=100.0, beat_seq=1, beat_t_mono_ms=1000.0), 1.0)
        for i in range(2, 6):
            bt = 1.0 + (i - 1) * 0.6
            clock.observe(_sample(bpm=100.0, beat_seq=i, beat_t_mono_ms=bt * 1000.0), bt)

        snap = clock.observe(_sample(bpm=136.0, beat_seq=6, beat_t_mono_ms=4000.0), 4.1)
        self.assertTrue(snap.locked)
        self.assertEqual(snap.locked_bpm, 136.0)
        self.assertTrue(clock.sample(5.0).locked)
        self.assertFalse(clock.sample(4.0 + BEAT_LOSS_UNLOCK_SEC + 0.05).locked)

    def test_align_loop_to_latest_timestamp_with_route_delay(self) -> None:
        clock = MasterBeatClock({"builtin": 50})
        clock.observe(_sample(bpm=90.0, beat_seq=1, beat_t_mono_ms=1000.0), 1.0)
        before = clock.sample(1.05)
        aligned, start = clock.align_loop(1.05)
        self.assertGreaterEqual(aligned.beat_pos, before.beat_pos)
        self.assertAlmostEqual(aligned.beat_pos, start)
        self.assertAlmostEqual(clock.sample(1.05 + 60 / 90).beat_pos - start, 1.0)


if __name__ == "__main__":
    unittest.main()
