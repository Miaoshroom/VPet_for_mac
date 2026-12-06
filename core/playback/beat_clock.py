"""同源主节拍时钟（纯 Python，零 Qt 依赖）。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math
import time
from typing import Any

AUDIO_ROUTES = ("builtin", "wired", "bluetooth")
DEFAULT_SYNC_OFFSETS_MS: dict[str, int] = {
    "builtin": -20,
    "wired": -20,
    "bluetooth": 120,
}

TAU_PULL_SEC = 0.45
RATE_MIN = 0.85
RATE_MAX = 1.18
K_P = 0.42
K_I = 0.04
OFFSET_LIMIT_MS = 400
BEAT_LOSS_UNLOCK_SEC = 1.5

_BPM_MIN = 30.0
_BPM_MAX = 300.0
_DEFAULT_BPM = 120.0
_EFFECTIVE_BPM_MIN = 72.0
_EFFECTIVE_BPM_MAX = 198.0
_TEMPO_SWITCH_REL = 0.12
_BEAT_TIMESTAMP_WINDOW_SEC = 1.5


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _clamp_bpm(bpm: float) -> float:
    return max(_BPM_MIN, min(_BPM_MAX, bpm))


def _clamp_offset_ms(value: int) -> int:
    return max(-OFFSET_LIMIT_MS, min(OFFSET_LIMIT_MS, value))


def _wrap_signed(x: float) -> float:
    return ((x + 0.5) % 1.0) - 0.5


def _normalize_sync_offsets(raw: Mapping[str, Any] | None) -> dict[str, int]:
    offsets = dict(DEFAULT_SYNC_OFFSETS_MS)
    if raw is None:
        return offsets
    for route in AUDIO_ROUTES:
        if route not in raw:
            continue
        parsed = _finite_float(raw[route])
        if parsed is not None:
            offsets[route] = _clamp_offset_ms(round(parsed))
    return offsets


@dataclass(frozen=True)
class BeatSnapshot:
    """主时钟单次采样快照。"""

    beat_pos: float
    beat_index: int
    beat_phase: float
    locked_bpm: float
    phase_err_ms: float
    locked: bool


class MasterBeatClock:
    """单调拍轴，拍间用 PI 跟踪，动作换轮时用源拍点校准。"""

    def __init__(self, sync_offsets_ms: Mapping[str, Any] | None = None) -> None:
        self._sync_offsets_ms = _normalize_sync_offsets(sync_offsets_ms)
        self._audio_route: str = "builtin"
        self._locked_bpm: float = _DEFAULT_BPM
        self._fold_mult: float = 1.0
        self._rate_scale: float = 1.0
        self._anchor_t: float | None = None
        self._anchor_beat: float = 0.0
        self._last_beat_seq: int = 0
        self._last_beat_obs_t: float | None = None
        self._observed_bpm: float = _DEFAULT_BPM
        self._estimated_bpm: float = _DEFAULT_BPM
        self._phase_err_ms: float = 0.0
        self._locked: bool = False

    @property
    def audio_route(self) -> str:
        return self._audio_route

    @property
    def visual_delay_ms(self) -> int:
        return self._sync_offsets_ms[self._audio_route]

    def sync_offsets_ms(self) -> dict[str, int]:
        return dict(self._sync_offsets_ms)

    def reset_beat_seq(self) -> None:
        self._last_beat_seq = 0
        self._last_beat_obs_t = None
        self._locked = False
        self._estimated_bpm = _DEFAULT_BPM

    def _update_fold_mult(self, bpm: float) -> None:
        if self._fold_mult == 2.0 and bpm > 80.0:
            self._fold_mult = 1.0
        elif self._fold_mult == 0.5 and bpm < 162.0:
            self._fold_mult = 1.0
        if self._fold_mult == 1.0:
            if bpm < 76.0:
                self._fold_mult = 2.0
            elif bpm > 168.0:
                self._fold_mult = 0.5

    def _effective_bpm(self, bpm: float | None = None) -> float:
        bpm = self._locked_bpm if bpm is None else bpm
        return max(
            _EFFECTIVE_BPM_MIN,
            min(_EFFECTIVE_BPM_MAX, bpm * self._fold_mult),
        )

    def _compute_audio_err(self, t_visual_beat: float, now_sec: float) -> float:
        pred_beat = self._anchor_beat + (t_visual_beat - now_sec) * (
            self._effective_bpm() / 60.0
        )
        audio_err = -_wrap_signed(pred_beat / self._fold_mult)
        self._phase_err_ms = audio_err * (60000.0 / self._locked_bpm)
        return audio_err

    def sample(self, now_sec: float) -> BeatSnapshot:
        if self._anchor_t is None:
            self._anchor_t = now_sec
        dt = max(0.0, now_sec - self._anchor_t)
        if dt > 0.0:
            next_scale = 1.0 + (self._rate_scale - 1.0) * math.exp(-dt / TAU_PULL_SEC)
            self._anchor_beat += (
                dt * (self._effective_bpm() * 0.5 * (self._rate_scale + next_scale)) / 60.0
            )
            self._rate_scale = next_scale
            self._anchor_t = now_sec
        if (
            self._locked
            and self._last_beat_obs_t is not None
            and (now_sec - self._last_beat_obs_t) > BEAT_LOSS_UNLOCK_SEC
        ):
            self._locked = False
        beat_pos = self._anchor_beat
        beat_index = math.floor(beat_pos)
        beat_phase = beat_pos - beat_index
        if beat_phase >= 1.0:
            beat_index += 1
            beat_phase = 0.0
        return BeatSnapshot(
            beat_pos=beat_pos,
            beat_index=beat_index,
            beat_phase=beat_phase,
            locked_bpm=self._locked_bpm,
            phase_err_ms=self._phase_err_ms,
            locked=self._locked,
        )

    def observe(self, sample: Any, now_sec: float) -> BeatSnapshot:
        snap = self.sample(now_sec)
        route = getattr(sample, "audio_route", None)
        if route in AUDIO_ROUTES and route != self._audio_route:
            old_delay = self.visual_delay_ms
            self._audio_route = route
            if self._locked and self.visual_delay_ms != old_delay:
                delta_r = -((self.visual_delay_ms - old_delay) / 1000.0) / TAU_PULL_SEC
                self._rate_scale = max(RATE_MIN, min(RATE_MAX, self._rate_scale + delta_r))
                snap = self.sample(now_sec)

        raw_seq = getattr(sample, "beat_seq", 0)
        beat_seq = raw_seq if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else 0
        beat_t_mono_ms = _finite_float(getattr(sample, "beat_t_mono_ms", 0.0)) or 0.0
        bpm = _finite_float(getattr(sample, "bpm", 0.0)) or 0.0
        self._estimated_bpm = _clamp_bpm(bpm) if bpm > 0.0 else _DEFAULT_BPM

        if not (
            beat_seq > self._last_beat_seq
            and beat_t_mono_ms > 0.0
            and bpm > 0.0
            and abs(now_sec - (beat_t_mono_ms / 1000.0)) <= _BEAT_TIMESTAMP_WINDOW_SEC
        ):
            return snap

        self._last_beat_seq = beat_seq
        self._last_beat_obs_t = beat_t_mono_ms / 1000.0
        self._observed_bpm = _clamp_bpm(bpm)
        t_visual_beat = (beat_t_mono_ms + self.visual_delay_ms) / 1000.0

        tempo_changed = (
            not self._locked or abs(bpm - self._locked_bpm) / self._locked_bpm > _TEMPO_SWITCH_REL
        )
        if tempo_changed:
            self._locked_bpm = self._observed_bpm
            self._update_fold_mult(self._locked_bpm)
        audio_err = self._compute_audio_err(t_visual_beat, now_sec)
        if not tempo_changed:
            bpm_blend = self._locked_bpm + 0.15 * (bpm - self._locked_bpm)
            self._locked_bpm = _clamp_bpm(bpm_blend * (1.0 + K_I * audio_err))
            self._update_fold_mult(self._locked_bpm)
        gain = K_P if self._locked else 0.65
        self._rate_scale = max(RATE_MIN, min(RATE_MAX, 1.0 + gain * audio_err))
        self._locked = True
        return self.sample(now_sec)

    def align_loop(
        self, now_sec: float, start_beat: float | None = None
    ) -> tuple[BeatSnapshot, float | None]:
        """在下一轮起点采用源拍点或最新的速度估计。"""
        snap = self.sample(now_sec)
        aligned = snap.beat_pos
        bpm = self._estimated_bpm
        if snap.locked and self._last_beat_obs_t is not None:
            bpm = self._observed_bpm
            source_t = self._last_beat_obs_t + self.visual_delay_ms / 1000.0
            elapsed_beats = (now_sec - source_t) * self._effective_bpm(bpm) / 60.0
            source_index = round((snap.beat_pos - elapsed_beats) / self._fold_mult)
            aligned = source_index * self._fold_mult + elapsed_beats
        if start_beat is not None:
            if aligned < start_beat - 1e-9:
                return snap, None
            aligned = max(aligned, start_beat)

        # 同时移动拍轴和循环起点，保留相位而不回退全局拍号。
        stride = max(1.0, self._fold_mult)
        shift = stride * max(0, math.ceil((snap.beat_pos - aligned) / stride))
        self._anchor_beat = aligned + shift
        self._locked_bpm = bpm
        if not snap.locked:
            self._update_fold_mult(bpm)
        self._rate_scale = 1.0
        self._phase_err_ms = 0.0
        snap = self.sample(now_sec)
        if start_beat is None:
            start_beat = float(snap.beat_index if snap.beat_phase <= 0.05 else snap.beat_index + 1)
        else:
            start_beat += shift
        return snap, start_beat

    def _apply_route_offset(self, target_ms: int, now_sec: float | None) -> int:
        t = time.monotonic() if now_sec is None else now_sec
        self.sample(t)
        route = self._audio_route
        old_val = self._sync_offsets_ms[route]
        new_val = _clamp_offset_ms(target_ms)
        self._sync_offsets_ms[route] = new_val
        applied = new_val - old_val
        if applied != 0:
            delta_r = -(applied / 1000.0) / TAU_PULL_SEC
            self._rate_scale = max(RATE_MIN, min(RATE_MAX, self._rate_scale + delta_r))
        return new_val

    def nudge_route_offset(self, delta_ms: int, now_sec: float | None = None) -> int:
        return self._apply_route_offset(
            self._sync_offsets_ms[self._audio_route] + int(delta_ms),
            now_sec,
        )

    def reset_route_offset(self, now_sec: float | None = None) -> int:
        return self._apply_route_offset(DEFAULT_SYNC_OFFSETS_MS[self._audio_route], now_sec)
