"""音频节拍 Helper 进程级 JSONL 连接器与协议契约。

Helper 进程级替换协议：
将任意可替换 Helper 可执行文件放入：
    plugins/music_dance/helpers/<helper_name>/bin/audio_helper
并在 config/plugin_config/music_dance.json 设置 `"helper": "<helper_name>"`
（未设置或非法时默认 `"btrack"`），遵守以下契约即可零代码接入：

1. 启动参数与生命周期
   - 接收命令行参数 `--music-apps <comma_separated_lowercase_bundle_ids>`（空串表示无白名单）。
   - `stderr` 仅用于诊断日志，宿主通过 `ForwardedErrorChannel` 透传至应用日志。
   - 收到 `SIGTERM`、`SIGINT` 或 `stdin` EOF 后，必须在 200ms 内释放音频设备并以退出码 0 退出；
     初始化失败、系统版本不满足或设备重建彻底失败时以非 0 退出码退出。

2. 输出格式（`stdout` UTF-8 JSON Lines，建议 50ms / 20Hz，每行 `fflush`）
   - `rms`（必填，`float`，`[0.0, 1.0]`）：当前帧块归一化音量；系统静音或总音量为 0 时须输出 `0.0`。
   - `bpm`（可选，默认 `0.0`，`[0.0, 300.0]`）：当前估计 BPM，未锁定时为 `0.0`。
   - `music_app`（可选，默认 `false`，`bool`）：舞蹈门控标志——仅在白名单应用活跃输出、系统未静音且存在有效声音活动时为 `true`。
   - `audio_route`（可选，默认 `"builtin"`）：`"builtin"` | `"wired"` | `"bluetooth"`。
   - `beat_seq`（可选，默认 `0`，非负 `int`）：进程生命周期内严格单调递增的拍点序号（静音或重置时不可清零）。
   - `beat_t_mono_ms`（可选，默认 `0.0`，`float`）：最新拍点单调时钟毫秒值，须与 Python `time.monotonic()` 同源；无有效拍点时置 `0.0`。
   - `beat_phase`（可选，默认 `0.0`，`[0.0, 1.0)`）：可选连续拍内相位。
   - `silent_tap`（可选，默认 `false`，`bool`）：进程启动以来从未收到非零原始采样、系统未静音、确有采集帧块且白名单应用连续活跃输出满 10.0s 时置 `true`。

3. 批处理交付语义
   - 单次 `readyReadStandardOutput` 读取全部完整行并按原顺序以 `list[AudioSample]` 整批交付；
     调用方据此用中间样本打断起舞/停舞保持计时，并将所有 `beat_seq > 0` 的中间拍点依次喂给主节拍时钟。
"""

from __future__ import annotations

from collections.abc import Callable
import ctypes
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import platform
import re
import struct
import sys
from typing import Any, Literal

from PyQt6.QtCore import QObject, QProcess

from core.app_paths import resource_root
from core.playback.beat_clock import AUDIO_ROUTES

DEFAULT_HELPER = "btrack"
_HELPER_NAME_RE = re.compile(r"[A-Za-z0-9_-]+")
FailureReason = Literal["missing_binary", "arch_mismatch", "process_exited"]

_MH_MAGIC_64 = 0xFEEDFACF
_FAT_MAGIC = 0xCAFEBABE
_FAT_MAGIC_64 = 0xCAFEBABF
_MACHO_CPUTYPES = {
    0x0100000C: "arm64",
    0x01000007: "x86_64",
}


@dataclass(frozen=True)
class AudioSample:
    rms: float
    bpm: float = 0.0
    music_app: bool = False
    audio_route: str = "builtin"
    beat_seq: int = 0
    beat_t_mono_ms: float = 0.0
    beat_phase: float = 0.0
    silent_tap: bool = False


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def parse_audio_sample(raw_line: bytes | str) -> AudioSample | None:
    """解析 helper 输出的单行 JSON；畸形行或非有限数值返回 None。"""

    if isinstance(raw_line, bytes):
        text = raw_line.decode("utf-8", errors="ignore").strip()
    else:
        text = str(raw_line).strip()
    if not text:
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or "rms" not in payload:
        return None

    rms = _finite_float(payload.get("rms"))
    bpm = _finite_float(payload.get("bpm", 0.0))
    music_app = payload.get("music_app", False)
    raw_route = payload.get("audio_route", "builtin")
    raw_seq = payload.get("beat_seq", 0)
    beat_t_mono_ms = _finite_float(payload.get("beat_t_mono_ms", 0.0))
    beat_phase = _finite_float(payload.get("beat_phase", 0.0))
    silent_tap = payload.get("silent_tap", False)

    if (
        rms is None
        or bpm is None
        or beat_t_mono_ms is None
        or beat_phase is None
        or not isinstance(music_app, bool)
        or not isinstance(silent_tap, bool)
        or not isinstance(raw_route, str)
        or isinstance(raw_seq, bool)
        or not isinstance(raw_seq, int)
        or raw_seq < 0
    ):
        return None

    route = raw_route.strip().lower()
    if route not in AUDIO_ROUTES:
        route = "builtin"

    return AudioSample(
        rms=max(0.0, min(1.0, rms)),
        bpm=max(0.0, min(300.0, bpm)),
        music_app=music_app,
        audio_route=route,
        beat_seq=raw_seq,
        beat_t_mono_ms=max(0.0, beat_t_mono_ms),
        beat_phase=beat_phase % 1.0,
        silent_tap=silent_tap,
    )


def detect_macho_arches(binary_path: Path) -> set[str]:
    """解析 Mach-O 头部包含的 CPU 架构集合；非 Mach-O 或无法读取时返回空集。"""

    if not isinstance(binary_path, (str, os.PathLike)):
        return set()
    try:
        with open(os.fspath(binary_path), "rb") as fh:
            data = fh.read(512)
    except (OSError, TypeError, ValueError):
        return set()
    if not isinstance(data, (bytes, bytearray)) or len(data) < 8:
        return set()

    magic_le, cputype_le = struct.unpack_from("<II", data, 0)
    if magic_le == _MH_MAGIC_64:
        arch = _MACHO_CPUTYPES.get(cputype_le)
        return {arch} if arch else set()

    magic_be, second_be = struct.unpack_from(">II", data, 0)
    if magic_be == _MH_MAGIC_64:
        arch = _MACHO_CPUTYPES.get(second_be)
        return {arch} if arch else set()

    if magic_be in (_FAT_MAGIC, _FAT_MAGIC_64):
        entry_size = 20 if magic_be == _FAT_MAGIC else 32
        arches: set[str] = set()
        for idx in range(min(second_be, (len(data) - 8) // entry_size)):
            cputype = struct.unpack_from(">I", data, 8 + idx * entry_size)[0]
            arch = _MACHO_CPUTYPES.get(cputype)
            if arch:
                arches.add(arch)
        return arches

    return set()


def _is_rosetta_process() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        libc = ctypes.CDLL(None)
        val = ctypes.c_int(0)
        size = ctypes.c_size_t(ctypes.sizeof(val))
        return (
            libc.sysctlbyname(
                b"sysctl.proc_translated", ctypes.byref(val), ctypes.byref(size), None, 0
            )
            == 0
            and val.value == 1
        )
    except (OSError, AttributeError):
        return False


def _host_supported_arches() -> set[str]:
    arch = platform.machine()
    arches = {arch} if arch else set()
    if arch == "x86_64" and _is_rosetta_process():
        arches.add("arm64")
    return arches


def normalize_helper_name(helper_name: Any = DEFAULT_HELPER) -> str:
    candidate = helper_name.strip() if isinstance(helper_name, str) else ""
    return candidate if _HELPER_NAME_RE.fullmatch(candidate) else DEFAULT_HELPER


def resolve_helper_binary(helper_name: str = DEFAULT_HELPER) -> Path:
    name = normalize_helper_name(helper_name)
    return resource_root() / "plugins" / "music_dance" / "helpers" / name / "bin" / "audio_helper"


class SubprocessJsonlConnector(QObject):
    """管理音频 Helper 子进程生命周期并按行批处理解析 stdout JSONL。"""

    def __init__(
        self,
        *,
        helper_name: str = DEFAULT_HELPER,
        on_samples: Callable[[list[AudioSample]], None],
        on_failed: Callable[[FailureReason, Path], None],
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._helper_name = helper_name
        self._on_samples = on_samples
        self._on_failed = on_failed
        self._stopping = False
        self._binary_path = resolve_helper_binary(helper_name)
        self._process = QProcess(self)
        self._process.setProcessChannelMode(QProcess.ProcessChannelMode.ForwardedErrorChannel)
        self._process.readyReadStandardOutput.connect(self._on_output_ready)
        self._process.finished.connect(self._on_process_finished)
        self._process.errorOccurred.connect(self._on_process_error)

    def start(self, music_apps: tuple[str, ...]) -> bool:
        self.stop()
        binary = resolve_helper_binary(self._helper_name)
        self._binary_path = binary
        if not binary.is_file():
            self._on_failed("missing_binary", binary)
            return False
        self._process.start(str(binary), ["--music-apps", ",".join(music_apps)])
        return True

    def stop(self) -> None:
        if self._process.state() == QProcess.ProcessState.NotRunning:
            return
        self._stopping = True
        try:
            self._process.terminate()
            if not self._process.waitForFinished(200):
                self._process.kill()
                self._process.waitForFinished(800)
        finally:
            self._stopping = False

    def _on_output_ready(self) -> None:
        samples: list[AudioSample] = []
        while self._process.canReadLine():
            sample = parse_audio_sample(bytes(self._process.readLine()))
            if sample is not None:
                samples.append(sample)
        if samples:
            self._on_samples(samples)

    def _on_process_error(self, error: QProcess.ProcessError) -> None:
        if error != QProcess.ProcessError.FailedToStart or self._stopping:
            return
        arches = detect_macho_arches(self._binary_path)
        supported = _host_supported_arches()
        reason: FailureReason = (
            "arch_mismatch" if arches and supported and not (arches & supported) else "process_exited"
        )
        self._on_failed(reason, self._binary_path)

    def _on_process_finished(self) -> None:
        if self._stopping:
            return
        self._on_failed("process_exited", self._binary_path)
