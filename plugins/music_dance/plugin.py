"""随音乐跳舞插件（PluginHost v2 + MasterBeatClock 原子同屏节拍对齐）。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import json
import math
from pathlib import Path
import platform
import random
import time
from typing import Any

from PyQt6.QtCore import QObject, Qt, QTimer, QUrl
from PyQt6.QtGui import QColor, QDesktopServices
from PyQt6.QtWidgets import QMessageBox

from core.app_paths import config_path
from core.playback.beat_clock import BEAT_LOSS_UNLOCK_SEC, MasterBeatClock
from core.plugin_host.runtime import PRIORITY_BACKGROUND
from plugins.music_dance.connector import (
    DEFAULT_HELPER,
    AudioSample,
    FailureReason,
    SubprocessJsonlConnector,
    _finite_float,
    normalize_helper_name,
)
from plugins.music_dance.dev_hud import MusicDanceDevHud

START_HOLD_MS = 800               # 过滤系统提示音与短音效
STOP_HOLD_MS = 1500               # 过滤歌曲换气短静音
DEFAULT_MUSIC_APPS = ("com.netease.163music", "dev.egoist.music")
NATIVE_BEAT_MS = 500.0            # 全套 8fps 素材统一基准 120.0 BPM
GLOW_RMS_REF = 0.25               # 常规音乐满亮度参考 RMS
DEFAULT_GLOW_PX = 16.0            # 强拍外发光模糊半径上限（0 表示关闭）
DEFAULT_GLOW_DECAY = 3.0          # 拍内衰减指数（越大收得越干脆）
DEFAULT_GLOW_MIN_RATIO = 0.15     # 拍间残留宽度占 glow_px 的比例
GLOW_HUE_SPEED = 0.00008          # 色相漂移速度（约 12.5s 一轮）
RENDER_INTERVAL_MS = 16
_HUD_EDGE_MARGIN_PX = 8
_HUD_GAP_PX = 8
_HUD_OFFSET_STEP_MS = 10
_ROUTE_LABELS = {
    "builtin": "内置",
    "wired": "有线",
    "bluetooth": "蓝牙",
}
_PRIVACY_SETTINGS_URL = (
    "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"
)


def compute_dance_glow(
    sample: AudioSample,
    *,
    hue: float,
    max_blur_px: float = DEFAULT_GLOW_PX,
    phase: float | None = None,
    decay: float = DEFAULT_GLOW_DECAY,
    min_ratio: float = DEFAULT_GLOW_MIN_RATIO,
) -> tuple[QColor | None, float]:
    """根据音频能量与节拍相位计算脉冲外发光；静音、关闭或无相位返回 (None, 0.0)。"""

    if not math.isfinite(max_blur_px) or max_blur_px <= 0.0:
        return (None, 0.0)
    energy = min(1.0, math.sqrt(max(0.0, sample.rms) / GLOW_RMS_REF))
    if energy <= 0.02:
        return (None, 0.0)

    if phase is None:
        if not 0.0 < sample.bpm < math.inf:
            return (None, 0.0)
        phase = sample.beat_phase
    if not math.isfinite(phase):
        return (None, 0.0)
    phase %= 1.0

    decay = _clamped_float(decay, DEFAULT_GLOW_DECAY, 0.1)
    min_ratio = _clamped_float(min_ratio, DEFAULT_GLOW_MIN_RATIO, 0.0, 1.0)
    beat_pulse = (1.0 - phase) ** decay
    intensity = beat_pulse * (0.55 + 0.45 * energy)
    color = QColor.fromHsvF(
        hue % 1.0,
        0.72 + 0.23 * intensity,
        1.0,
        max(0.02, 0.98 * intensity),
    )
    blur_radius = max_blur_px * (min_ratio + (1.0 - min_ratio) * intensity)
    return (color, blur_radius)


class MusicDancePlugin(QObject):
    PLUGIN_API_VERSION = 2
    PLUGIN_NAME = "music_dance"
    MENU_TITLE = "随音乐跳舞"

    def __init__(
        self,
        host,
        *,
        settings: dict[str, Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        config_save_path: Path | None = None,
    ) -> None:
        super().__init__(host if isinstance(host, QObject) else None)
        self._host = host
        self._clock = clock
        cfg = settings if settings is not None else _load_settings()

        if config_save_path is not None:
            self._config_save_path: Path | None = Path(config_save_path)
        elif settings is None:
            self._config_save_path = config_path("plugin_config/music_dance.json")
        else:
            self._config_save_path = None

        self._enabled = bool(cfg.get("enabled", True))
        self._helper_name = normalize_helper_name(cfg.get("helper", DEFAULT_HELPER))
        self._start_threshold = max(0.0, float(cfg.get("start_threshold", 0.03)))
        self._stop_threshold = max(0.0, float(cfg.get("stop_threshold", 0.015)))
        self._beat_sync = bool(cfg.get("beat_sync", True))
        self._dev_mode = bool(cfg.get("dev_mode", False))
        raw_offsets = cfg.get("sync_offsets_ms")
        self._beat_clock = MasterBeatClock(raw_offsets if isinstance(raw_offsets, Mapping) else None)

        self._glow_px = _clamped_float(cfg.get("glow_px"), DEFAULT_GLOW_PX, 0.0)
        self._glow_decay = _clamped_float(cfg.get("glow_decay"), DEFAULT_GLOW_DECAY, 0.1)
        self._glow_min_ratio = _clamped_float(
            cfg.get("glow_min_ratio"), DEFAULT_GLOW_MIN_RATIO, 0.0, 1.0
        )
        self._glow_without_bpm = bool(cfg.get("glow_without_bpm", True))
        raw_music_apps = cfg.get("music_apps", DEFAULT_MUSIC_APPS)
        if not isinstance(raw_music_apps, (list, tuple)):
            raw_music_apps = DEFAULT_MUSIC_APPS
        self._music_apps = tuple(
            dict.fromkeys(
                cleaned
                for item in raw_music_apps
                if isinstance(item, str) and (cleaned := item.strip().lower())
            )
        )
        self._phased_modes = tuple(
            str(mode_id)
            for mode_id in cfg.get(
                "phased_modes", ("dance_music_1", "dance_music_2", "dance_kawaii")
            )
        )
        self._phased_loop_min = max(1, int(cfg.get("phased_loop_min", 5)))
        self._phased_loop_max = max(
            self._phased_loop_min,
            int(cfg.get("phased_loop_max", 10)),
        )
        self._single_modes = tuple(
            str(mode_id) for mode_id in cfg.get("single_modes", ("dance_single",))
        )
        self._single_insert_chance = max(
            0.0,
            min(1.0, float(cfg.get("single_insert_chance", 0.3))),
        )
        self._single_repeat_min = max(1, int(cfg.get("single_repeat_min", 5)))
        self._single_repeat_max = max(
            self._single_repeat_min,
            int(cfg.get("single_repeat_max", 8)),
        )

        self._dance_active = False
        self._ending_for_audio_timeout = False
        self._playing_single = False
        self._current_phased_mode_id: str | None = None
        self._pending_state_sync = False
        self._session_token = 0
        self._clip_start_beat: float | None = None
        self._last_sample: AudioSample | None = None
        self._last_audio_at = 0.0
        self._start_hold_ms = 0.0
        self._stop_hold_ms = 0.0
        self._start_holding = False
        self._stop_holding = False
        self._last_sample_at: float | None = None
        self._last_render_at: float | None = None
        self._glow_hue = 0.55
        self._glow_active = False
        self._silent_tap_prompted = False
        self._active_dialog: QMessageBox | None = None
        self._dev_window: MusicDanceDevHud | None = None

        self._render_timer = QTimer(self)
        self._render_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._render_timer.setInterval(RENDER_INTERVAL_MS)
        self._render_timer.timeout.connect(self._on_render_tick)

        if hasattr(host, "pet_state_changed"):
            host.pet_state_changed.connect(self._on_pet_state_changed)
        if hasattr(host, "interaction_finished"):
            host.interaction_finished.connect(self._on_interaction_finished)
        if hasattr(host, "drag_moved"):
            host.drag_moved.connect(self._position_dev_window)
        if hasattr(host, "window_resized"):
            host.window_resized.connect(self._position_dev_window)

        self._connector = SubprocessJsonlConnector(
            helper_name=self._helper_name,
            on_samples=self._on_samples_batch,
            on_failed=self._on_connector_failed,
            parent=self,
        )

    def menu_title(self) -> str:
        return self.MENU_TITLE

    def is_enabled(self) -> bool:
        return self._enabled

    def set_enabled(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if not enabled:
            self._close_dialog()
        if self._enabled == enabled:
            return
        self._enabled = enabled
        if enabled:
            self.start()
        else:
            self._connector.stop()
            self._stop_dance(resume_mode=True)
            self._close_dev_window()

    def start(self) -> None:
        if self._enabled:
            self._start_helper()
            if self._enabled and self._dev_mode:
                self._update_dev_hud(self._clock())

    def shutdown(self) -> None:
        self._enabled = False
        self._connector.stop()
        self._stop_dance(resume_mode=False)
        self._close_dev_window(destroy=True)
        self._close_dialog()

    def _start_helper(self) -> bool:
        self._close_dialog()
        self._connector.stop()
        self._reset_hold_timers()
        self._beat_clock.reset_beat_seq()
        self._silent_tap_prompted = False
        return self._connector.start(self._music_apps)

    def _meets_start_level(self, sample: AudioSample) -> bool:
        return sample.music_app and sample.rms > 0.0 and sample.rms >= self._start_threshold

    def _notify_plugin_state_changed(self) -> None:
        notify = getattr(self._host, "notify_plugin_state_changed", None)
        if callable(notify):
            notify()

    def _open_privacy_settings(self) -> None:
        QDesktopServices.openUrl(QUrl(_PRIVACY_SETTINGS_URL))

    def _close_dialog(self) -> None:
        dialog = self._active_dialog
        if dialog is None:
            return
        self._active_dialog = None
        dialog.close()
        dialog.deleteLater()

    def _show_dialog(
        self,
        text: str,
        buttons: tuple[tuple[str, QMessageBox.ButtonRole, Callable[[], None] | None], ...],
    ) -> QMessageBox:
        self._close_dialog()
        box = QMessageBox()
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(self.MENU_TITLE)
        box.setText(text)
        box.setWindowModality(Qt.WindowModality.NonModal)
        actions: dict[object, Callable[[], None]] = {}
        for label, role, action in buttons:
            btn = box.addButton(label, role)
            if action is not None:
                actions[btn] = action

        def _on_finished(_result: int) -> None:
            clicked = box.clickedButton()
            if self._active_dialog is box:
                self._active_dialog = None
                box.deleteLater()
            action = actions.get(clicked)
            if action is not None:
                action()

        box.finished.connect(_on_finished)
        self._active_dialog = box
        box.show()
        return box

    def _disable_from_prompt(self) -> None:
        self.set_enabled(False)
        self._notify_plugin_state_changed()

    def _on_connector_failed(self, reason: FailureReason, binary_path: Path) -> None:
        if not self._enabled:
            return
        self._enabled = False
        self._stop_dance(resume_mode=True)
        self._close_dev_window()
        self._notify_plugin_state_changed()
        build_cmd = f"uv run python plugins/music_dance/helpers/{self._helper_name}/build.py"
        if reason == "missing_binary":
            text = (
                f"未找到音频采集组件：{binary_path}\n\n"
                f"请先在项目目录执行以下命令编译后再重新开启：\n{build_cmd}"
            )
        elif reason == "arch_mismatch":
            arch = platform.machine() or "当前架构"
            text = (
                f"音频采集组件与当前设备架构（{arch}）不兼容：{binary_path}\n\n"
                f"请在项目目录执行以下命令重新编译后再开启：\n{build_cmd}"
            )
        else:
            text = (
                "音频采集组件未能启动或意外退出，已自动关闭「随音乐跳舞」。\n\n"
                "请确认系统版本为 macOS 14.2 及以上，并在「系统设置 -> 隐私与安全性」"
                "中放行被拦截程序并开启「录屏与系统音频录制」权限后重试。"
            )
        self._show_dialog(
            text,
            (
                ("打开系统设置", QMessageBox.ButtonRole.ActionRole, self._open_privacy_settings),
                ("关闭", QMessageBox.ButtonRole.RejectRole, None),
            ),
        )

    def _maybe_prompt_silent_tap(self) -> None:
        if self._silent_tap_prompted:
            return
        self._silent_tap_prompted = True
        self._show_dialog(
            "检测到白名单音乐软件正在输出音频，但连续 10 秒收到全零静音。"
            "这可能是因为未开启「录屏与系统音频录制」权限，或音乐软件内部已静音。",
            (
                ("打开系统设置", QMessageBox.ButtonRole.ActionRole, self._open_privacy_settings),
                ("忽略", QMessageBox.ButtonRole.RejectRole, None),
                ("关闭插件", QMessageBox.ButtonRole.DestructiveRole, self._disable_from_prompt),
            ),
        )

    def _on_samples_batch(self, samples: list[AudioSample]) -> None:
        if not samples:
            return
        if len(samples) > 1:
            earlier = samples[:-1]
            if not self._dance_active:
                if any(not self._meets_start_level(s) for s in earlier):
                    self._start_holding = False
                    self._start_hold_ms = 0.0
                    self._last_sample_at = None
            else:
                if any(s.rms > self._stop_threshold for s in earlier):
                    self._stop_holding = False
                    self._stop_hold_ms = 0.0
                    self._last_sample_at = None
            if self._enabled:
                now = self._clock()
                for s in earlier:
                    if s.beat_seq > 0:
                        self._beat_clock.observe(s, now)
        if self._enabled and any(s.silent_tap for s in samples) and all(s.rms == 0.0 for s in samples):
            self._maybe_prompt_silent_tap()
        self._handle_sample(samples[-1])

    def _handle_sample(self, sample: AudioSample, *, now: float | None = None) -> None:
        if not self._enabled:
            return

        current_time = self._clock() if now is None else float(now)
        self._last_sample = sample
        self._last_audio_at = current_time
        self._beat_clock.observe(sample, current_time)
        if sample.silent_tap and sample.rms == 0.0:
            self._maybe_prompt_silent_tap()
        if self._host.is_interaction_active(self.PLUGIN_NAME):
            self._last_sample_at = None
            return

        dt_ms = (
            max(0.0, (current_time - self._last_sample_at) * 1000.0)
            if self._last_sample_at is not None
            else 0.0
        )
        if self._dance_active:
            self._handle_active_sample(sample, dt_ms)
        else:
            self._handle_idle_sample(sample, dt_ms, current_time)
        self._last_sample_at = current_time
        if self._dev_mode:
            self._update_dev_hud(current_time)

    def _handle_active_sample(self, sample: AudioSample, dt_ms: float) -> None:
        if not sample.music_app:
            self._stop_dance()
            return
        self._start_holding = False
        self._start_hold_ms = 0.0
        if sample.rms <= self._stop_threshold:
            if self._stop_holding:
                self._stop_hold_ms += dt_ms
            else:
                self._stop_holding = True
            if self._stop_hold_ms >= STOP_HOLD_MS:
                self._stop_dance()
                return
        else:
            self._stop_holding = False
            self._stop_hold_ms = 0.0

        if sample.bpm <= 0.0 and not self._glow_without_bpm:
            self._set_dance_glow(None)

    def _handle_idle_sample(
        self, sample: AudioSample, dt_ms: float, current_time: float
    ) -> None:
        self._stop_holding = False
        self._stop_hold_ms = 0.0
        if self._meets_start_level(sample) and self._host.can_start_exclusive():
            if self._start_holding:
                self._start_hold_ms += dt_ms
            else:
                self._start_holding = True
            if self._start_hold_ms >= START_HOLD_MS:
                self._start_dance(sample, now=current_time)
            return

        self._start_holding = False
        self._start_hold_ms = 0.0

    # shortcut: hold frame 0 until the next beat, revisit if the early pose is noticeable.
    def _anchor_clip_start_beat(self) -> None:
        _, self._clip_start_beat = self._beat_clock.align_loop(self._clock())

    def _on_render_tick(self, *, now: float | None = None) -> None:
        if (
            not self._dance_active
            or self._ending_for_audio_timeout
            or self._host.is_interaction_active(self.PLUGIN_NAME)
        ):
            self._last_render_at = None
            return

        current_time = self._clock() if now is None else float(now)
        render_dt_ms = (
            max(0.0, (current_time - self._last_render_at) * 1000.0)
            if self._last_render_at is not None
            else 0.0
        )
        self._last_render_at = current_time

        snap = self._beat_clock.sample(current_time)
        if self._beat_sync and current_time - self._last_audio_at > BEAT_LOSS_UNLOCK_SEC:
            self._finish_on_audio_timeout()
            return

        if self._beat_sync and self._clip_start_beat is not None:
            for _ in range(4):
                if not self._dance_active or self._clip_start_beat is None:
                    break
                progress = self._host.playback_loop_progress(self.PLUGIN_NAME)
                if progress is None:
                    break
                _, duration_ms = progress
                if duration_ms <= 0:
                    break
                next_start = self._clip_start_beat + (duration_ms / NATIVE_BEAT_MS)
                # 倍频时，源拍点最多可比预测拍轴早一拍。
                if snap.beat_pos >= next_start - 1.0:
                    snap, aligned_start = self._beat_clock.align_loop(current_time, next_start)
                    if aligned_start is not None:
                        self._clip_start_beat = aligned_start
                        self._host.sync_playback_elapsed_ms(self.PLUGIN_NAME, duration_ms)
                        continue
                elapsed_ms = max(0.0, snap.beat_pos - self._clip_start_beat) * NATIVE_BEAT_MS
                # 预测拍轴先到时保留尾帧，等源拍点再换轮。
                self._host.sync_playback_elapsed_ms(
                    self.PLUGIN_NAME, min(elapsed_ms, math.nextafter(duration_ms, 0.0))
                )
                break

        if self._dance_active and self._glow_px > 0.0 and self._last_sample is not None:
            if self._last_sample.bpm <= 0.0 and not self._glow_without_bpm:
                self._set_dance_glow(None)
                return
            self._glow_hue = (self._glow_hue + render_dt_ms * GLOW_HUE_SPEED) % 1.0
            color, blur_radius = compute_dance_glow(
                self._last_sample,
                hue=self._glow_hue,
                max_blur_px=self._glow_px,
                phase=snap.beat_phase,
                decay=self._glow_decay,
                min_ratio=self._glow_min_ratio,
            )
            self._set_dance_glow(color, blur_radius)

    def _set_dance_glow(self, color: QColor | None, blur_radius: float = 0.0) -> None:
        if color is None and not self._glow_active:
            return
        self._glow_active = color is not None
        setter = getattr(self._host, "set_pet_glow", None)
        if callable(setter):
            setter(self.PLUGIN_NAME, color, blur_radius)

    def _start_dance(
        self,
        initial_sample: AudioSample | None = None,
        *,
        now: float | None = None,
    ) -> bool:
        if self._dance_active or not self._host.can_start_exclusive():
            return False
        current_time = self._clock() if now is None else float(now)
        if initial_sample is not None and initial_sample is not self._last_sample:
            self._beat_clock.observe(initial_sample, current_time)
        first_mode_id = self._pick_available(self._phased_modes, self._host.is_action_available)
        if first_mode_id is None:
            return False
        if not self._host.try_begin_exclusive(
            self.PLUGIN_NAME,
            PRIORITY_BACKGROUND,
            on_preempted=self._clear_dance_session,
        ):
            return False

        self._session_token += 1
        self._dance_active = True
        self._playing_single = False
        self._pending_state_sync = False
        self._clip_start_beat = None
        self._last_render_at = current_time
        self._last_audio_at = current_time

        if initial_sample is not None:
            self._last_sample = initial_sample

        self._start_holding = False
        self._start_hold_ms = 0.0
        self._stop_holding = False
        self._stop_hold_ms = 0.0
        self._start_next_phased(first_mode_id)
        if self._dance_active:
            self._render_timer.start(RENDER_INTERVAL_MS)
            self._on_render_tick(now=current_time)
        return self._dance_active

    def _stop_dance(self, *, resume_mode: bool = True) -> None:
        was_active = self._dance_active
        self._clear_dance_session()
        if was_active:
            self._host.end_exclusive(self.PLUGIN_NAME, resume_mode=resume_mode)

    def _finish_on_audio_timeout(self) -> None:
        self._ending_for_audio_timeout = True
        self._clip_start_beat = None
        self._render_timer.stop()
        self._set_dance_glow(None)
        if self._playing_single or not self._host.finish_phased(self.PLUGIN_NAME):
            self._stop_after_audio_timeout()

    def _stop_after_audio_timeout(self) -> None:
        sample = self._last_sample
        self._stop_dance()
        if sample is not None and self._meets_start_level(sample):
            self._start_holding = True
            self._start_hold_ms = START_HOLD_MS

    def _clear_dance_session(self) -> None:
        self._session_token += 1
        self._dance_active = False
        self._ending_for_audio_timeout = False
        self._playing_single = False
        self._current_phased_mode_id = None
        self._pending_state_sync = False
        self._clip_start_beat = None
        self._last_sample = None
        self._last_render_at = None
        self._render_timer.stop()
        self._set_dance_glow(None)
        self._reset_hold_timers()

    def _start_next_phased(self, mode_id: str | None = None) -> None:
        if not self._dance_active:
            return
        mode_id = mode_id or self._pick_available(
            self._phased_modes, self._host.is_action_available, exclude=self._current_phased_mode_id
        )
        if mode_id is None:
            self._stop_dance(resume_mode=True)
            return
        self._playing_single = False
        self._current_phased_mode_id = mode_id
        self._clip_start_beat = None
        token = self._session_token

        def _on_loop_entered() -> None:
            if token != self._session_token or not self._dance_active:
                return
            if self._beat_sync:
                self._anchor_clip_start_beat()

        started = self._host.play_phased(
            self.PLUGIN_NAME,
            mode_id,
            loop_forever=False,
            loop_count=random.randint(self._phased_loop_min, self._phased_loop_max),
            on_finished=lambda: self._after_phased(token),
            on_loop_entered=_on_loop_entered,
            external_loop_clock=self._beat_sync,
        )
        if not started:
            self._current_phased_mode_id = None
            self._stop_dance(resume_mode=True)

    def _after_phased(self, token: int) -> None:
        if token != self._session_token or not self._dance_active:
            return
        if self._ending_for_audio_timeout:
            self._stop_after_audio_timeout()
            return
        single_id = self._pick_available(self._single_modes, self._host.is_single_available)
        if single_id is None or not self._should_insert_single():
            self._start_next_phased()
            return
        self._playing_single = True
        self._current_phased_mode_id = None
        self._play_single_repeat(
            token,
            single_id,
            random.randint(self._single_repeat_min, self._single_repeat_max),
            first_repeat=True,
        )

    def _play_single_repeat(
        self,
        token: int,
        action_id: str,
        repeat_left: int,
        *,
        first_repeat: bool = False,
    ) -> None:
        if token != self._session_token or not self._dance_active:
            return
        if repeat_left <= 0:
            self._after_single(token)
            return
        started = self._host.play_single(
            self.PLUGIN_NAME,
            action_id,
            on_finished=lambda: self._play_single_repeat(
                token, action_id, repeat_left - 1, first_repeat=False
            ),
            external_clock=self._beat_sync,
        )
        if not started:
            self._after_single(token)
            return
        if first_repeat and self._beat_sync:
            self._anchor_clip_start_beat()

    def _after_single(self, token: int) -> None:
        if token != self._session_token:
            return
        self._playing_single = False
        if self._dance_active:
            self._start_next_phased()

    def _on_pet_state_changed(self, _pet_state: str) -> None:
        if not self._dance_active or self._ending_for_audio_timeout:
            return
        if self._host.is_interaction_active(self.PLUGIN_NAME):
            self._pending_state_sync = True
            return
        self._sync_after_pet_state_change()

    def _on_interaction_finished(self) -> None:
        if not self._dance_active or self._ending_for_audio_timeout:
            return
        if self._host.is_interaction_active(self.PLUGIN_NAME):
            return
        if self._last_sample is not None and not self._last_sample.music_app:
            self._stop_dance()
            return
        if self._pending_state_sync:
            self._sync_after_pet_state_change()
            return
        if self._beat_sync and self._host.playback_loop_progress(self.PLUGIN_NAME) is not None:
            self._anchor_clip_start_beat()

    def _sync_after_pet_state_change(self) -> None:
        self._pending_state_sync = False
        if not self._dance_active:
            return
        if self._playing_single:
            self._playing_single = False
            self._clip_start_beat = None
            self._host.stop_playback(self.PLUGIN_NAME)
            self._start_next_phased()
            return
        if self._current_phased_mode_id is not None and self._host.refresh_phased_state(
            self.PLUGIN_NAME
        ):
            if self._beat_sync:
                self._anchor_clip_start_beat()
            return
        self._clip_start_beat = None
        self._host.stop_playback(self.PLUGIN_NAME)
        self._current_phased_mode_id = None
        self._start_next_phased()

    def _ensure_dev_window(self) -> MusicDanceDevHud:
        if self._dev_window is None:
            self._dev_window = MusicDanceDevHud(
                on_early=lambda: self._nudge_offset(-_HUD_OFFSET_STEP_MS),
                on_late=lambda: self._nudge_offset(_HUD_OFFSET_STEP_MS),
                on_reset=lambda: self._nudge_offset(None),
            )
        return self._dev_window

    def _close_dev_window(self, *, destroy: bool = False) -> None:
        hud = self._dev_window
        if hud is None:
            return
        if destroy:
            hud.close()
            hud.deleteLater()
            self._dev_window = None
        else:
            hud.hide()

    def _position_dev_window(self) -> None:
        hud = self._dev_window
        if hud is None or not hud.isVisible():
            return
        rect_fn = getattr(self._host, "window_rect", None)
        if not callable(rect_fn):
            return
        pet_rect = rect_fn()
        hud_w = max(1, hud.width())
        hud_h = max(1, hud.height())
        x = pet_rect.x() + (pet_rect.width() - hud_w) // 2
        y = pet_rect.top() - hud_h - _HUD_GAP_PX
        bounds_fn = getattr(self._host, "screen_bounds", None)
        if callable(bounds_fn):
            avail = bounds_fn()[1]
            min_x = avail.left() + _HUD_EDGE_MARGIN_PX
            max_x = max(min_x, avail.x() + avail.width() - hud_w - _HUD_EDGE_MARGIN_PX)
            min_y = avail.top() + _HUD_EDGE_MARGIN_PX
            max_y = max(min_y, avail.y() + avail.height() - hud_h - _HUD_EDGE_MARGIN_PX)
            x = max(min_x, min(x, max_x))
            y = max(min_y, min(y, max_y))
        if hud.x() != x or hud.y() != y:
            hud.move(x, y)

    def _update_dev_hud(self, now: float) -> None:
        if not self._dev_mode:
            return
        hud = self._ensure_dev_window()
        snap = self._beat_clock.sample(now)
        if snap.locked:
            status_text = f"BPM {snap.locked_bpm:.1f} · err {round(snap.phase_err_ms):+d}ms"
        elif self._last_sample is not None and self._last_sample.bpm > 0.0:
            status_text = f"BPM {self._last_sample.bpm:.1f}"
        else:
            status = "自由律动" if self._dance_active else "待命"
            status_text = f"BPM -- · {status}"
        route_label = _ROUTE_LABELS.get(self._beat_clock.audio_route, "内置")
        route_text = f"[{route_label}] 延迟 {self._beat_clock.visual_delay_ms:+d}ms"
        changed = hud.update_status(status_text, route_text)
        was_visible = hud.isVisible()
        if not was_visible:
            hud.show()
            hud.raise_()
        if changed or not was_visible:
            self._position_dev_window()

    def _nudge_offset(self, delta_ms: int | None) -> None:
        now = self._clock()
        if delta_ms is None:
            self._beat_clock.reset_route_offset(now)
        else:
            self._beat_clock.nudge_route_offset(delta_ms, now)
        self._persist_sync_offsets()
        self._update_dev_hud(now)

    def _persist_sync_offsets(self) -> None:
        target = self._config_save_path
        if target is None:
            return
        payload: dict[str, Any] = {}
        if target.exists():
            try:
                loaded = json.loads(target.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    payload = loaded
            except (OSError, json.JSONDecodeError):
                payload = {}
        payload["sync_offsets_ms"] = self._beat_clock.sync_offsets_ms()
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(target)

    def _reset_hold_timers(self) -> None:
        self._start_holding = False
        self._stop_holding = False
        self._start_hold_ms = 0.0
        self._stop_hold_ms = 0.0
        self._last_sample_at = None

    def _should_insert_single(self) -> bool:
        return self._single_insert_chance > 0.0 and random.random() < self._single_insert_chance

    def _pick_available(
        self,
        modes: tuple[str, ...],
        is_available: Callable[[str], bool],
        exclude: str | None = None,
    ) -> str | None:
        candidates = [mode_id for mode_id in modes if is_available(mode_id)]
        pool = [mode_id for mode_id in candidates if mode_id != exclude] or candidates
        return random.choice(pool) if pool else None


def _clamped_float(value: Any, default: float, lo: float, hi: float | None = None) -> float:
    parsed = _finite_float(value)
    result = max(lo, default if parsed is None else parsed)
    return result if hi is None else min(hi, result)


def _load_settings() -> dict[str, Any]:
    return json.loads(config_path("plugin_config/music_dance.json").read_text(encoding="utf-8"))
