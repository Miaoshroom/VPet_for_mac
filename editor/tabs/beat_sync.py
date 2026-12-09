"""卡点编辑 Tab：对照视觉闪框节拍器手动 K 帧，并原子写盘规整素材延时与帧序。"""
# shortcut: 仅支持单层 main 变体、视觉闪框节拍器且需退出桌宠后写盘，若后续需热重载或叠层编辑再扩展

from __future__ import annotations

import json
import os
import re
import shutil
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from PyQt6.QtCore import QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QKeySequence, QMouseEvent, QPainter, QPen, QPixmap, QShortcut
from PyQt6.QtWidgets import (
    QCheckBox, QGroupBox, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
    QMessageBox, QPushButton, QSlider, QSpinBox, QSplitter, QVBoxLayout, QWidget,
)

from core.app_paths import assets_dir, config_path, is_pet_running
from core.loader import _png_files, _visible_dirs
from core.playback.catalog import MATERIAL_STATES, is_valid_variant_name
from core.playback.clip import Clip
from editor.tabs.asset_prep import _is_within

NATIVE_BEAT_MS = 500
MIN_FRAME_MS = 20
MAX_FRAME_MS = 5000
UNDO_LIMIT = 30
PREVIEW_SIZE_PX = 220
ANIM_ROOT = assets_dir() / "animations"
BACKUP_ROOT = Path(__file__).resolve().parent.parent.parent / ".vpet_editor_backups"

FRAME_PREFIX_RE = re.compile(r"^(.*)_(\d+)_(\d+)\.png$")
STAGE_PREFIX = ".beat_sync_stage_"
OLD_PREFIX = ".beat_sync_old_"
TRASH_PREFIX = ".beat_sync_trash_"
ORIGINAL_TMP_PREFIX = ".original_tmp_"
BACKUP_TMP_PREFIX = ".backup_tmp_"

_STATE_ORDER = {state: idx for idx, state in enumerate(MATERIAL_STATES)}
_VARIANT_ROLE = Qt.ItemDataRole.UserRole


# =============================================================================
# 1. 数据模型与均分对齐 / 帧序操作（零 UI 依赖）
# =============================================================================


@dataclass
class BeatFrame:
    source_path: Path
    original_index: int
    delay_ms: int
    anchor_beat: int | None = None


@dataclass(frozen=True)
class EditableVariant:
    action_id: str
    state: str
    phase: str
    variant: str
    main_dir: Path
    is_dance: bool
    frame_count: int
    total_ms: int

    @property
    def label(self) -> str:
        return f"{self.action_id}/{self.state}/{self.phase}/{self.variant}"


@dataclass(frozen=True)
class SaveTarget:
    variant: EditableVariant
    frames: tuple[BeatFrame, ...]


def resize_frame_boundary(
    frames: list[BeatFrame], boundary_idx: int, delta_ms: int, *, min_ms: int = MIN_FRAME_MS
) -> int:
    if not (0 <= boundary_idx < len(frames) - 1):
        raise IndexError(f"边界索引越界: {boundary_idx}")
    left, right = frames[boundary_idx], frames[boundary_idx + 1]
    applied = max(min_ms - left.delay_ms, min(right.delay_ms - min_ms, int(delta_ms)))
    if applied:
        left.delay_ms += applied
        right.delay_ms -= applied
        right.anchor_beat = None
    return applied


def snap_frames_to_beats(
    frames: Sequence[BeatFrame], beat_count: int, *, min_ms: int = MIN_FRAME_MS
) -> list[int]:
    """按拍点锚点切段并均分每帧延时，保证严格落点、>= min_ms 且总长 == beat_count * 500ms。"""
    if not frames:
        return []
    if beat_count < 1 or min_ms < 1:
        raise ValueError(f"无效参数: beat_count={beat_count}, min_ms={min_ms}")
    if frames[0].anchor_beat not in (None, 0):
        raise ValueError("第 0 帧固定对齐第 0 拍，不能锚定到其他拍点")

    anchors: list[tuple[int, int]] = [(0, 0)]
    prev_beat = 0
    for idx in range(1, len(frames)):
        beat = frames[idx].anchor_beat
        if beat is None:
            continue
        if isinstance(beat, bool) or not isinstance(beat, int) or not (0 < beat < beat_count):
            raise ValueError(f"第 {idx} 帧锚定拍点越界: {beat}")
        if beat <= prev_beat:
            raise ValueError(f"锚定拍点必须严格递增: {beat} <= {prev_beat}")
        anchors.append((idx, beat))
        prev_beat = beat
    anchors.append((len(frames), beat_count))

    result: list[int] = []
    for (i0, b0), (i1, b1) in zip(anchors, anchors[1:]):
        n = i1 - i0
        seg_ms = (b1 - b0) * NATIVE_BEAT_MS
        if n * min_ms > seg_ms:
            raise ValueError(f"{n} 帧至少需要 {n * min_ms}ms，超出目标 {seg_ms}ms")
        q, r = divmod(seg_ms, n)
        result.extend(q + (1 if i < r else 0) for i in range(n))
    return result


def rotate_frames(frames: Sequence[BeatFrame], new_start_idx: int) -> list[BeatFrame]:
    if not frames:
        return []
    shift = new_start_idx % len(frames)
    return [BeatFrame(f.source_path, f.original_index, f.delay_ms, None) for f in (*frames[shift:], *frames[:shift])]


def duplicate_frame(frames: Sequence[BeatFrame], idx: int) -> list[BeatFrame]:
    if not (0 <= idx < len(frames)):
        raise IndexError(f"帧索引越界: {idx}")
    copied = [BeatFrame(f.source_path, f.original_index, f.delay_ms, f.anchor_beat) for f in frames]
    src = frames[idx]
    copied.insert(idx + 1, BeatFrame(src.source_path, src.original_index, src.delay_ms, None))
    return copied


def delete_frame(frames: Sequence[BeatFrame], idx: int) -> list[BeatFrame]:
    if len(frames) <= 1:
        raise ValueError("至少需要保留 1 帧")
    if not (0 <= idx < len(frames)):
        raise IndexError(f"帧索引越界: {idx}")
    result = [BeatFrame(f.source_path, f.original_index, f.delay_ms, f.anchor_beat) for i, f in enumerate(frames) if i != idx]
    result[0].anchor_beat = None
    return result


def swap_adjacent_frame(frames: Sequence[BeatFrame], idx: int, delta: int) -> list[BeatFrame]:
    if delta not in (-1, 1):
        raise ValueError(f"位移仅支持 -1 或 1: {delta}")
    target = idx + delta
    if not (0 <= idx < len(frames) and 0 <= target < len(frames)):
        raise IndexError(f"帧索引越界: {idx} -> {target}")
    result = [BeatFrame(f.source_path, f.original_index, f.delay_ms, f.anchor_beat) for f in frames]
    result[idx], result[target] = result[target], result[idx]
    # 清除互换两帧的锚点，避免出现第 0 帧锚定或锚点乱序
    result[idx].anchor_beat = result[target].anchor_beat = None
    return result


# =============================================================================
# 2. 崩溃自恢复与两阶段事务原子写盘（纯函数）
# =============================================================================


def _iter_variant_dirs(anim_root: Path) -> Iterator[tuple[str, str, str, str, Path]]:
    if not anim_root.is_dir():
        return
    for a in _visible_dirs(anim_root):
        for s in _visible_dirs(a):
            for p in _visible_dirs(s):
                for v in _visible_dirs(p):
                    yield a.name, s.name, p.name, v.name, v


def _load_dance_action_ids() -> tuple[str, ...]:
    try:
        payload = json.loads(config_path("plugin_config/music_dance.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    if not isinstance(payload, dict):
        return ()
    ids = [
        str(x)
        for k in ("phased_modes", "single_modes")
        if isinstance(vals := payload.get(k), list)
        for x in vals
        if str(x).strip()
    ]
    return tuple(ids)


def _backup_slot_dir(backup_root: Path, variant: EditableVariant) -> Path:
    return backup_root / "beat_sync" / variant.action_id / variant.state / variant.phase / variant.variant


def _try_load_clip(layer_dir: Path) -> Clip | None:
    pngs = _png_files(layer_dir)
    if not pngs:
        return None
    try:
        return Clip.from_paths(pngs)
    except ValueError:
        return None


def recover_interrupted_swaps(anim_root: Path, backup_root: Path | None = None) -> list[Path]:
    """恢复两次目录改名间中断留下的缺失 main，并清理所有残留临时目录。"""
    recovered: list[Path] = []
    for _, _, _, _, variant_dir in _iter_variant_dirs(anim_root):
        main_dir = variant_dir / "main"
        entries = [p for p in variant_dir.iterdir() if p.is_dir()]
        old_dirs = [p for p in entries if p.name.startswith(OLD_PREFIX)]
        stale_dirs = [p for p in entries if p.name.startswith((STAGE_PREFIX, TRASH_PREFIX))]
        if not main_dir.exists() and old_dirs:
            old_dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            chosen = next((d for d in old_dirs if _try_load_clip(d) is not None), old_dirs[0])
            os.rename(chosen, main_dir)
            recovered.append(main_dir)
            old_dirs = [p for p in old_dirs if p != chosen]
        if main_dir.exists():
            stale_dirs.extend(old_dirs)
        for stale in stale_dirs:
            shutil.rmtree(stale, ignore_errors=True)

    if backup_root is not None and (backup_root / "beat_sync").is_dir():
        for root_dir, dirnames, _ in os.walk(backup_root / "beat_sync", topdown=True):
            for name in list(dirnames):
                if name.startswith((ORIGINAL_TMP_PREFIX, BACKUP_TMP_PREFIX)):
                    shutil.rmtree(Path(root_dir) / name, ignore_errors=True)
                    dirnames.remove(name)
    return recovered


def discover_editable_variants(
    anim_root: Path, dance_ids: Sequence[str] | None = None, *, backup_root: Path | None = None
) -> list[EditableVariant]:
    recover_interrupted_swaps(anim_root, backup_root=backup_root)
    dance_set = set(dance_ids if dance_ids is not None else _load_dance_action_ids())
    variants: list[EditableVariant] = []
    for action_id, state, phase, variant, vdir in _iter_variant_dirs(anim_root):
        if state not in MATERIAL_STATES or phase not in ("loop", "single") or not is_valid_variant_name(variant):
            continue
        if [d.name for d in _visible_dirs(vdir)] != ["main"]:
            continue
        main_dir = vdir / "main"
        clip = _try_load_clip(main_dir)
        if clip is not None:
            is_dance = (action_id in dance_set) if dance_set else action_id.startswith("dance_")
            variants.append(
                EditableVariant(action_id, state, phase, variant, main_dir, is_dance, len(clip), clip.duration_ms)
            )
    variants.sort(key=lambda v: (not v.is_dance, v.action_id, _STATE_ORDER.get(v.state, 99), v.phase, v.variant))
    return variants


def load_beat_frames(main_dir: Path) -> list[BeatFrame]:
    clip = Clip.from_paths(_png_files(main_dir))
    return [BeatFrame(p, i, d) for i, (p, d) in enumerate(zip(clip.frame_paths, clip.frame_intervals_ms))]


def _copy_dir_atomically(src_dir: Path, dst_dir: Path, tmp_prefix: str) -> None:
    src_pngs = _png_files(src_dir)
    if not src_pngs:
        raise ValueError(f"源目录没有 PNG 文件: {src_dir}")
    dst_dir.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = dst_dir.parent / f"{tmp_prefix}{uuid.uuid4().hex[:10]}"
    tmp_dir.mkdir(parents=False, exist_ok=False)
    try:
        copied = [Path(shutil.copy2(src, tmp_dir / src.name)) for src in src_pngs]
        if len(copied) != len(src_pngs):
            raise OSError(f"备份复制数量不完整: {dst_dir}")
        Clip.from_paths(copied)
        os.rename(tmp_dir, dst_dir)
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


def has_original_backup(variant: EditableVariant, backup_root: Path) -> bool:
    orig = _backup_slot_dir(backup_root, variant) / "original"
    return orig.is_dir() and bool(_png_files(orig))


def build_sync_targets(
    primary: EditableVariant,
    frames: Sequence[BeatFrame],
    initial_frame_count: int,
    *,
    anim_root: Path,
    sync_other_states: bool,
) -> tuple[list[SaveTarget], list[tuple[str, str]]]:
    targets, skipped = [SaveTarget(primary, tuple(frames))], []
    if not sync_other_states:
        return targets, skipped
    for state_dir in _visible_dirs(anim_root / primary.action_id):
        state = state_dir.name
        vdir = state_dir / primary.phase / primary.variant
        if state == primary.state or state not in MATERIAL_STATES or not vdir.is_dir():
            continue
        label = f"{primary.action_id}/{state}/{primary.phase}/{primary.variant}"
        layers = [d.name for d in _visible_dirs(vdir)]
        if layers != ["main"]:
            skipped.append((label, f"多图层不可编辑（{','.join(layers)}）"))
            continue
        sib_main = vdir / "main"
        sib_clip = _try_load_clip(sib_main)
        if sib_clip is None:
            skipped.append((label, "素材校验失败"))
            continue
        if len(sib_clip) != initial_frame_count:
            skipped.append((label, f"帧数不一致（{len(sib_clip)} != {initial_frame_count}）"))
            continue
        sib_var = EditableVariant(
            primary.action_id, state, primary.phase, primary.variant,
            sib_main, primary.is_dance, len(sib_clip), sib_clip.duration_ms,
        )
        sib_frames = tuple(
            BeatFrame(sib_clip.frame_paths[f.original_index], f.original_index, f.delay_ms, f.anchor_beat)
            for f in frames
        )
        targets.append(SaveTarget(sib_var, sib_frames))
    return targets, skipped


def _stage_and_commit(
    entries: Sequence[tuple[Path, Sequence[tuple[Path, str]], Path | None]], *, anim_root: Path
) -> list[Path]:
    """两阶段 Prepare-All -> Commit-All 事务提交，任一失败逆序回滚全部已切目录。"""
    if not entries:
        raise ValueError("没有可提交的目标目录")
    seen: set[Path] = set()
    txid = uuid.uuid4().hex[:10]
    prepared: list[tuple[Path, Path, Path]] = []

    try:
        for idx, (main_dir, file_plan, backup_slot) in enumerate(entries):
            resolved = main_dir.resolve()
            if resolved in seen:
                raise ValueError(f"重复的目标目录: {main_dir}")
            seen.add(resolved)
            if not _is_within(main_dir, anim_root) or not main_dir.is_dir() or main_dir.name != "main":
                raise ValueError(f"无效的目标目录: {main_dir}")
            if not file_plan:
                raise ValueError(f"帧列表不能为空: {main_dir}")
            if backup_slot is not None:
                if not (backup_slot / "original").exists():
                    _copy_dir_atomically(main_dir, backup_slot / "original", ORIGINAL_TMP_PREFIX)
                ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                ts_dir = backup_slot / (f"{ts}_{uuid.uuid4().hex[:6]}" if (backup_slot / ts).exists() else ts)
                _copy_dir_atomically(main_dir, ts_dir, BACKUP_TMP_PREFIX)

            stage_dir = main_dir.parent / f"{STAGE_PREFIX}{txid}_{idx}"
            old_dir = main_dir.parent / f"{OLD_PREFIX}{txid}_{idx}"
            stage_dir.mkdir(parents=False, exist_ok=False)
            prepared.append((main_dir, stage_dir, old_dir))
            staged = [Path(shutil.copy2(src, stage_dir / name)) for src, name in file_plan]
            if len(Clip.from_paths(staged)) != len(file_plan):
                raise ValueError(f"暂存帧数量校验失败: {stage_dir}")
    except Exception:
        for _, stage_dir, _ in prepared:
            shutil.rmtree(stage_dir, ignore_errors=True)
        raise

    committed: list[tuple[Path, Path]] = []
    try:
        for main_dir, stage_dir, old_dir in prepared:
            os.rename(main_dir, old_dir)
            try:
                os.rename(stage_dir, main_dir)
            except Exception:
                os.rename(old_dir, main_dir)
                raise
            committed.append((main_dir, old_dir))
    except Exception:
        for main_dir, old_dir in reversed(committed):
            trash_dir = main_dir.parent / f"{TRASH_PREFIX}{uuid.uuid4().hex[:8]}"
            os.rename(main_dir, trash_dir)
            try:
                os.rename(old_dir, main_dir)
            finally:
                shutil.rmtree(trash_dir, ignore_errors=True)
        for _, stage_dir, _ in prepared:
            shutil.rmtree(stage_dir, ignore_errors=True)
        raise
    for _, old_dir in committed:
        shutil.rmtree(old_dir, ignore_errors=True)
    return [main_dir for main_dir, _, _ in prepared]


def commit_variant_save(
    targets: Sequence[SaveTarget], *, anim_root: Path, backup_root: Path
) -> list[SaveTarget]:
    recover_interrupted_swaps(anim_root, backup_root=backup_root)
    entries = []
    for target in targets:
        plan: list[tuple[Path, str]] = []
        for seq, frame in enumerate(target.frames):
            if not frame.source_path.is_file():
                raise FileNotFoundError(f"源帧不存在: {frame.source_path}")
            if not _is_within(frame.source_path, anim_root):
                raise ValueError(f"源帧越界: {frame.source_path}")
            if int(frame.delay_ms) < MIN_FRAME_MS:
                raise ValueError(f"帧延时不能小于 {MIN_FRAME_MS}ms: {frame.delay_ms}")
            match = FRAME_PREFIX_RE.fullmatch(frame.source_path.name)
            if match is None:
                raise ValueError(f"图片命名不符合规范: {frame.source_path}")
            plan.append((frame.source_path, f"{match.group(1)}_{seq:03d}_{int(frame.delay_ms)}.png"))
        entries.append((target.variant.main_dir, plan, _backup_slot_dir(backup_root, target.variant)))
    _stage_and_commit(entries, anim_root=anim_root)
    return list(targets)


def restore_original_backups(
    variants: Sequence[EditableVariant], *, anim_root: Path, backup_root: Path
) -> list[Path]:
    recover_interrupted_swaps(anim_root, backup_root=backup_root)
    entries = []
    for variant in variants:
        orig_pngs = _png_files(_backup_slot_dir(backup_root, variant) / "original")
        if not orig_pngs:
            raise FileNotFoundError(f"未找到原始备份: {variant.label}")
        Clip.from_paths(orig_pngs)
        entries.append((variant.main_dir, [(p, p.name) for p in orig_pngs], None))
    return _stage_and_commit(entries, anim_root=anim_root)


def _frame_index_at(frames: Sequence[BeatFrame], pos_ms: float) -> int:
    acc = 0.0
    for idx, frame in enumerate(frames):
        acc += frame.delay_ms
        if pos_ms < acc:
            return idx
    return max(0, len(frames) - 1)


# =============================================================================
# 3. 双轨时间轴控件与 BeatSyncTab 主界面
# =============================================================================


class _BeatTimelineWidget(QWidget):
    frame_selected = pyqtSignal(int)
    boundary_drag_started = pyqtSignal()
    boundary_dragged = pyqtSignal(int, int)
    _PAD_X, _TOP_Y, _TRACK_H, _RULER_TOP, _HIT_PX = 12, 10, 44, 60, 6

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(96)
        self.setMouseTracking(True)
        self._frames: list[BeatFrame] = []
        self._beat_count, self._selected_idx = 4, 0
        self._playhead_ms: float | None = None
        self._drag_boundary: int | None = None
        self._drag_start_x, self._drag_applied_ms = 0.0, 0

    def set_state(self, frames: Sequence[BeatFrame], beat_count: int, selected_idx: int, playhead_ms: float | None) -> None:
        self._frames, self._beat_count, self._selected_idx, self._playhead_ms = (
            list(frames), max(1, int(beat_count)), selected_idx, playhead_ms
        )
        self.update()

    def _px_per_ms(self) -> float:
        span = max(sum(f.delay_ms for f in self._frames), self._beat_count * NATIVE_BEAT_MS, NATIVE_BEAT_MS)
        return max(1, self.width() - 2 * self._PAD_X) / span

    def _ms_to_x(self, ms: float) -> float:
        return self._PAD_X + ms * self._px_per_ms()

    def _hit_test(self, x: float, y: float) -> tuple[int | None, int | None]:
        if not (self._TOP_Y <= y <= self._TOP_Y + self._TRACK_H) or not self._frames:
            return None, None
        acc, best_b, hit_f = 0, None, None
        for idx, frame in enumerate(self._frames):
            x0, x1 = self._ms_to_x(acc), self._ms_to_x(acc + frame.delay_ms)
            acc += frame.delay_ms
            if x0 <= x <= x1:
                hit_f = idx
            if idx < len(self._frames) - 1 and (dist := abs(x - x1)) <= self._HIT_PX:
                if best_b is None or dist < best_b[0]:
                    best_b = (dist, idx)
        return (best_b[1] if best_b is not None else None), hit_f

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        boundary, frame_idx = self._hit_test(event.position().x(), event.position().y())
        if boundary is not None:
            self._drag_boundary, self._drag_start_x, self._drag_applied_ms = boundary, event.position().x(), 0
            self.boundary_drag_started.emit()
        elif frame_idx is not None:
            self.frame_selected.emit(frame_idx)
        else:
            return super().mousePressEvent(event)
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pos = event.position()
        if self._drag_boundary is not None:
            if step_ms := round((pos.x() - self._drag_start_x) / self._px_per_ms()) - self._drag_applied_ms:
                self._drag_applied_ms += step_ms
                self.boundary_dragged.emit(self._drag_boundary, step_ms)
            event.accept()
            return
        boundary, _ = self._hit_test(pos.x(), pos.y())
        self.setCursor(Qt.CursorShape.SizeHorCursor if boundary is not None else Qt.CursorShape.ArrowCursor)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._drag_boundary is not None:
            self._drag_boundary = None
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#1e1e1e"))
        total_ms = sum(f.delay_ms for f in self._frames)
        span_ms = max(total_ms, self._beat_count * NATIVE_BEAT_MS, NATIVE_BEAT_MS)
        for beat in range(span_ms // NATIVE_BEAT_MS + 1):
            bx, strong = int(self._ms_to_x(beat * NATIVE_BEAT_MS)), beat % 4 == 0
            p.setPen(QPen(QColor("#e5b54c" if strong else "#4a5568"), 2 if strong else 1))
            p.drawLine(bx, self._TOP_Y, bx, self._RULER_TOP + 12)
            p.setPen(QColor("#e5b54c" if strong else "#a0aec0"))
            p.drawText(bx + 3, self._RULER_TOP + 24, str(beat))

        aligned = total_ms == self._beat_count * NATIVE_BEAT_MS and total_ms % NATIVE_BEAT_MS == 0
        p.setPen(QPen(QColor("#38a169" if aligned else "#ed8936"), 2, Qt.PenStyle.DashLine))
        tx = int(self._ms_to_x(self._beat_count * NATIVE_BEAT_MS))
        p.drawLine(tx, 4, tx, self.height() - 4)

        acc = 0
        for idx, frame in enumerate(self._frames):
            x0, x1 = self._ms_to_x(acc), self._ms_to_x(acc + frame.delay_ms)
            acc += frame.delay_ms
            rect = QRectF(x0, self._TOP_Y, max(2.0, x1 - x0), self._TRACK_H)
            fill = "#3182ce" if idx == self._selected_idx else ("#2d3748" if idx % 2 == 0 else "#3a4659")
            p.fillRect(rect, QColor(fill))
            p.setPen(QPen(QColor("#cbd5e0" if idx == self._selected_idx else "#718096"), 1))
            p.drawRect(rect)
            if frame.anchor_beat is not None:
                p.setPen(QPen(QColor("#f6e05e"), 2))
                p.drawLine(int(x0), self._TOP_Y, int(x0), self._TOP_Y + self._TRACK_H)
                p.drawText(int(x0) + 2, self._TOP_Y + 12, f"B{frame.anchor_beat}")
            if rect.width() >= 26:
                p.setPen(QColor("#f7fafc"))
                p.drawText(rect.adjusted(2, 0, -2, 0), Qt.AlignmentFlag.AlignCenter, f"{idx}\n{frame.delay_ms}")

        if self._playhead_ms is not None:
            px = self._ms_to_x(self._playhead_ms)
            p.setPen(QPen(QColor("#fc8181"), 2))
            p.drawLine(QPointF(px, 4), QPointF(px, self.height() - 4))
        p.end()


class BeatSyncTab(QWidget):
    """「卡点编辑」Tab：单时钟独立视觉闪框节拍器与原子写盘。"""

    assets_will_change = pyqtSignal()
    assets_changed = pyqtSignal()

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        anim_root: Path | None = None,
        backup_root: Path | None = None,
        lock_path: Path | None = None,
    ) -> None:
        super().__init__(parent)
        self._anim_root, self._backup_root, self._lock_path = anim_root or ANIM_ROOT, backup_root or BACKUP_ROOT, lock_path
        self._all_variants: list[EditableVariant] = []
        self._current_variant: EditableVariant | None = None
        self._frames: list[BeatFrame] = []
        self._initial_frame_count, self._beat_count, self._selected_idx = 0, 4, 0
        self._dirty = self._loading_ui = self._playing = False
        self._undo_stack: list[tuple[list[BeatFrame], int, int]] = []
        self._pixmap_cache: dict[Path, QPixmap] = {}
        self._elapsed_anim_ms, self._last_beat_num, self._last_tick_at = 0.0, -1, 0.0
        self._beat_events: list[tuple[int, float, bool]] = []

        self._tick_timer = QTimer(self)
        self._tick_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._tick_timer.setInterval(16)
        self._tick_timer.timeout.connect(self._on_tick)
        self._flash_timer = QTimer(self)
        self._flash_timer.setSingleShot(True)
        self._flash_timer.setInterval(120)
        self._flash_timer.timeout.connect(lambda: self._set_preview_border("#333333"))

        self._build_ui()
        QShortcut(QKeySequence.StandardKey.Undo, self).activated.connect(self._undo)
        self._refresh_variants()

    def _build_ui(self) -> None:
        def add_btn(layout: QHBoxLayout, text: str, slot, parent: QWidget, *, max_w: int | None = None) -> QPushButton:
            btn = QPushButton(text, parent)
            if max_w is not None:
                btn.setMaximumWidth(max_w)
            btn.clicked.connect(slot)
            layout.addWidget(btn)
            return btn

        def add_spin(layout: QHBoxLayout, label: str, lo: int, hi: int, val: int, parent: QWidget, slot=None, suffix: str = "") -> QSpinBox:
            layout.addWidget(QLabel(label, parent))
            spin = QSpinBox(parent)
            spin.setRange(lo, hi)
            spin.setValue(val)
            if suffix:
                spin.setSuffix(suffix)
            if slot is not None:
                spin.valueChanged.connect(slot)
            layout.addWidget(spin)
            return spin

        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        left = QWidget(self)
        left_l = QVBoxLayout(left)
        left_l.setContentsMargins(6, 6, 6, 6)
        self._chk_show_all = QCheckBox("显示全部单层动作", left)
        self._chk_show_all.toggled.connect(self._populate_variant_list)
        self._variant_list = QListWidget(left)
        self._variant_list.currentRowChanged.connect(self._on_variant_row_changed)
        btn_refresh = QPushButton("刷新列表", left)
        btn_refresh.clicked.connect(self._refresh_variants)
        left_l.addWidget(self._chk_show_all)
        left_l.addWidget(self._variant_list, 1)
        left_l.addWidget(btn_refresh)
        splitter.addWidget(left)

        right = QWidget(self)
        right_l = QVBoxLayout(right)
        right_l.setContentsMargins(8, 8, 8, 8)
        right_l.setSpacing(6)

        top_row = QHBoxLayout()
        preview_box = QGroupBox("动画预览", right)
        preview_box.setFixedWidth(PREVIEW_SIZE_PX + 28)
        preview_l = QVBoxLayout(preview_box)
        self._preview_label = QLabel("请选择左侧变体", preview_box)
        self._preview_label.setFixedSize(PREVIEW_SIZE_PX, PREVIEW_SIZE_PX)
        self._set_preview_border("#333333")
        self._status_line = QLabel("状态: 暂停 | 拍: - | 帧: -", preview_box)
        self._align_badge = QLabel("", preview_box)
        for w in (self._preview_label, self._status_line, self._align_badge):
            w.setAlignment(Qt.AlignmentFlag.AlignCenter)
            preview_l.addWidget(w, 0, Qt.AlignmentFlag.AlignHCenter)
        top_row.addWidget(preview_box)

        ctrl_box = QGroupBox("节拍与试听控制", right)
        ctrl_l = QVBoxLayout(ctrl_box)

        beat_row = QHBoxLayout()
        self._beat_spin = add_spin(beat_row, "目标拍数:", 1, 32, 4, ctrl_box, self._on_beat_count_changed)
        for preset in (4, 8, 12, 16):
            add_btn(beat_row, str(preset), lambda _=False, b=preset: self._beat_spin.setValue(b), ctrl_box, max_w=36)
        beat_row.addStretch()
        ctrl_l.addLayout(beat_row)

        self._odd_beat_warn = QLabel("奇数拍循环会在偶数轮与 4/4 强拍错位", ctrl_box)
        self._odd_beat_warn.setStyleSheet("color: #ecc94b; font-size: 11px;")
        self._odd_beat_warn.setVisible(False)
        ctrl_l.addWidget(self._odd_beat_warn)

        play_row = QHBoxLayout()
        self._btn_play = add_btn(play_row, "播放", self._toggle_play, ctrl_box)
        add_btn(play_row, "←", lambda: self._step_frame(-1), ctrl_box, max_w=36)
        add_btn(play_row, "→", lambda: self._step_frame(1), ctrl_box, max_w=36)
        add_btn(play_row, "停止", self._stop_playback, ctrl_box)
        play_row.addStretch()
        ctrl_l.addLayout(play_row)

        bpm_row = QHBoxLayout()
        self._bpm_label = QLabel("试听 BPM: 120", ctrl_box)
        bpm_row.addWidget(self._bpm_label)
        self._bpm_slider = QSlider(Qt.Orientation.Horizontal, ctrl_box)
        self._bpm_slider.setRange(80, 160)
        self._bpm_slider.setValue(120)
        self._bpm_slider.valueChanged.connect(lambda v: self._bpm_label.setText(f"试听 BPM: {v}"))
        bpm_row.addWidget(self._bpm_slider, 1)
        for preset in (90, 120, 150):
            add_btn(bpm_row, str(preset), lambda _=False, b=preset: self._bpm_slider.setValue(b), ctrl_box, max_w=40)
        ctrl_l.addLayout(bpm_row)

        align_row = QHBoxLayout()
        add_btn(align_row, "均分对齐", self._apply_snap, ctrl_box)
        self._btn_undo = add_btn(align_row, "撤销", self._undo, ctrl_box)
        self._btn_undo.setEnabled(False)
        align_row.addStretch()
        ctrl_l.addLayout(align_row)
        ctrl_l.addStretch()
        top_row.addWidget(ctrl_box, 1)
        right_l.addLayout(top_row)

        self._timeline = _BeatTimelineWidget(right)
        self._timeline.frame_selected.connect(self._select_frame)
        self._timeline.boundary_drag_started.connect(self._push_undo)
        self._timeline.boundary_dragged.connect(self._on_boundary_dragged)
        right_l.addWidget(self._timeline)

        frame_box = QGroupBox("选中帧编辑", right)
        frame_l = QVBoxLayout(frame_box)
        row1, row2 = QHBoxLayout(), QHBoxLayout()
        self._delay_spin = add_spin(row1, "帧延时:", MIN_FRAME_MS, MAX_FRAME_MS, 125, frame_box, self._on_delay_spin_changed, " ms")
        add_btn(row1, "设为第 1 拍（旋转）", self._rotate_to_selected, frame_box)
        row1.addStretch()

        self._anchor_spin = add_spin(row2, "锚定拍:", 1, 31, 1, frame_box)
        add_btn(row2, "钉到此拍", self._pin_selected_frame, frame_box)
        add_btn(row2, "取消钉点", self._unpin_selected_frame, frame_box)
        add_btn(row2, "复制帧", self._duplicate_selected_frame, frame_box)
        add_btn(row2, "删帧", self._delete_selected_frame, frame_box)
        self._btn_move_prev = add_btn(row2, "前移", lambda: self._move_selected_frame(-1), frame_box)
        self._btn_move_next = add_btn(row2, "后移", lambda: self._move_selected_frame(1), frame_box)
        row2.addStretch()
        frame_l.addLayout(row1)
        frame_l.addLayout(row2)
        right_l.addWidget(frame_box)

        save_row = QHBoxLayout()
        self._chk_sync_states = QCheckBox("同步到同帧数其余状态", right)
        self._chk_sync_states.setChecked(True)
        save_row.addWidget(self._chk_sync_states)
        save_row.addStretch()
        self._btn_restore = add_btn(save_row, "恢复原始素材", lambda: self._guard_io("还原失败", self._restore_original), right)
        self._btn_restore.setEnabled(False)
        self._btn_save = add_btn(save_row, "保存 (Ctrl+S)", lambda: self._guard_io("保存失败", self.save), right)
        right_l.addLayout(save_row)

        splitter.addWidget(right)
        splitter.setSizes([260, 700])
        root_l = QVBoxLayout(self)
        root_l.setContentsMargins(0, 0, 0, 0)
        root_l.addWidget(splitter)

    def _guard_io(self, title: str, fn: Callable[[], object]) -> None:
        try:
            fn()
        except Exception as exc:
            QMessageBox.critical(self, title, str(exc))

    def _refresh_variants(self) -> None:
        current_label = self._current_variant.label if self._current_variant else None
        self._all_variants = discover_editable_variants(self._anim_root, backup_root=self._backup_root)
        self._populate_variant_list(select_label=current_label)

    def _populate_variant_list(self, _checked: bool = False, *, select_label: str | None = None) -> None:
        show_all = self._chk_show_all.isChecked()
        visible = [v for v in self._all_variants if show_all or v.is_dance] or list(self._all_variants)
        self._variant_list.blockSignals(True)
        self._variant_list.clear()
        target_row = 0
        for idx, v in enumerate(visible):
            mark = "●" if v.total_ms % NATIVE_BEAT_MS == 0 else "○"
            item = QListWidgetItem(f"{mark} {'[舞] ' if v.is_dance else ''}{v.label} ({v.frame_count}帧 / {v.total_ms}ms)")
            item.setData(_VARIANT_ROLE, v)
            self._variant_list.addItem(item)
            if select_label == v.label:
                target_row = idx
        self._variant_list.blockSignals(False)
        if visible:
            self._variant_list.setCurrentRow(target_row)
            self._load_variant(visible[target_row])
        else:
            self._current_variant, self._frames = None, []
            self._update_ui_state()

    def _on_variant_row_changed(self, row: int) -> None:
        item = self._variant_list.item(row) if row >= 0 else None
        if item is None:
            return
        variant: EditableVariant = item.data(_VARIANT_ROLE)
        if self._current_variant is not None and variant.label == self._current_variant.label:
            return
        if self._dirty:
            reply = QMessageBox.question(
                self, "未保存的改动", f"{self._current_variant.label if self._current_variant else ''} 有未保存的修改，是否放弃并切换？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                self._variant_list.blockSignals(True)
                for i in range(self._variant_list.count()):
                    if self._variant_list.item(i).data(_VARIANT_ROLE).label == self._current_variant.label:
                        self._variant_list.setCurrentRow(i)
                        break
                self._variant_list.blockSignals(False)
                return
        self._load_variant(variant)

    def _load_variant(self, variant: EditableVariant) -> None:
        self._stop_playback()
        self._pixmap_cache.clear()
        self._current_variant = variant
        self._frames = load_beat_frames(variant.main_dir)
        self._initial_frame_count, self._selected_idx, self._dirty = len(self._frames), 0, False
        self._undo_stack.clear()
        self._beat_count = max(1, min(32, round(sum(f.delay_ms for f in self._frames) / NATIVE_BEAT_MS)))
        self._loading_ui = True
        self._beat_spin.setValue(self._beat_count)
        self._loading_ui = False
        self._update_ui_state()
        if self._frames:
            self._show_frame_pixmap(self._frames[0].source_path)

    # ----- 单时钟独立视觉闪框节拍器 -----

    def _toggle_play(self) -> None:
        self._stop_playback() if self._playing else self._start_loop_playback()

    def _start_loop_playback(self) -> None:
        if not self._frames:
            return
        self._stop_playback()
        self._elapsed_anim_ms, self._last_beat_num, self._playing = 0.0, -1, True
        self._beat_events.clear()
        self._last_tick_at = time.monotonic()
        self._btn_play.setText("暂停")
        self._advance_playback(0.0)
        self._tick_timer.start()

    def _stop_playback(self) -> None:
        self._tick_timer.stop()
        self._flash_timer.stop()
        self._playing, self._elapsed_anim_ms, self._last_beat_num = False, 0.0, -1
        self._btn_play.setText("播放")
        self._set_preview_border("#333333")
        playhead = float(sum(f.delay_ms for f in self._frames[: self._selected_idx])) if self._frames else None
        self._timeline.set_state(self._frames, self._beat_count, self._selected_idx, playhead)
        if self._frames and 0 <= self._selected_idx < len(self._frames):
            self._show_frame_pixmap(self._frames[self._selected_idx].source_path)
            self._status_line.setText(f"状态: 暂停 | 拍: - | 帧: {self._selected_idx + 1}/{len(self._frames)}")

    def _on_tick(self) -> None:
        now = time.monotonic()
        dt = min(0.1, max(0.0, now - self._last_tick_at))
        self._last_tick_at = now
        self._advance_playback(dt)

    def _advance_playback(self, dt_sec: float) -> None:
        if not self._playing or not self._frames:
            return
        total_ms = sum(f.delay_ms for f in self._frames)
        if total_ms <= 0:
            return
        self._elapsed_anim_ms += max(0.0, float(dt_sec)) * 1000.0 * (self._bpm_slider.value() / 120.0)
        curr_beat = int(self._elapsed_anim_ms // NATIVE_BEAT_MS)
        if curr_beat > self._last_beat_num:
            for b in range(self._last_beat_num + 1, curr_beat + 1):
                self._beat_events.append((b, float(b * NATIVE_BEAT_MS), b % 4 == 0))
            self._last_beat_num = curr_beat
            self._set_preview_border("#f6e05e" if curr_beat % 4 == 0 else "#4fd1c5")
            self._flash_timer.start()
        playhead = self._elapsed_anim_ms % total_ms
        idx = _frame_index_at(self._frames, playhead)
        self._show_frame_pixmap(self._frames[idx].source_path)
        self._timeline.set_state(self._frames, self._beat_count, self._selected_idx, playhead)
        self._status_line.setText(f"状态: 播放 | 拍: {(curr_beat % 4) + 1}/4 (#{curr_beat}) | 帧: {idx + 1}/{len(self._frames)}")

    def _set_preview_border(self, color: str) -> None:
        self._preview_label.setStyleSheet(f"background: #1a1a1a; border: 3px solid {color}; border-radius: 6px; color: #888;")

    def _show_frame_pixmap(self, path: Path) -> None:
        pix = self._pixmap_cache.get(path)
        if pix is None:
            pix = QPixmap(str(path))
            if not pix.isNull():
                self._pixmap_cache[path] = pix
        if pix.isNull():
            self._preview_label.setText(f"无法加载: {path.name}")
            return
        # 按边框内侧 contentsRect 缩放，避免 QLabel 因 pixmap+border 撑大导致窗口抖动
        inner = self._preview_label.contentsRect().size()
        target = inner if inner.width() > 0 and inner.height() > 0 else self._preview_label.size()
        self._preview_label.setText("")
        self._preview_label.setPixmap(
            pix.scaled(target, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        )

    # ----- K 帧编辑操作 -----

    def _push_undo(self) -> None:
        snap = [BeatFrame(f.source_path, f.original_index, f.delay_ms, f.anchor_beat) for f in self._frames]
        self._undo_stack.append((snap, self._beat_count, self._selected_idx))
        if len(self._undo_stack) > UNDO_LIMIT:
            del self._undo_stack[:-UNDO_LIMIT]
        self._btn_undo.setEnabled(True)

    def _finish_edit(self, *, refresh_pixmap: bool = False) -> None:
        self._dirty = True
        self._update_ui_state()
        if refresh_pixmap and not self._playing and self._frames:
            self._show_frame_pixmap(self._frames[self._selected_idx].source_path)

    def _undo(self) -> None:
        if not self._undo_stack:
            return
        self._frames, self._beat_count, selected = self._undo_stack.pop()
        self._selected_idx = min(selected, max(0, len(self._frames) - 1))
        self._loading_ui = True
        self._beat_spin.setValue(self._beat_count)
        self._loading_ui = False
        self._finish_edit(refresh_pixmap=True)

    def _step_frame(self, delta: int) -> None:
        if not self._frames:
            return
        if self._playing:
            self._stop_playback()
        self._select_frame((self._selected_idx + delta) % len(self._frames))

    def _select_frame(self, idx: int) -> None:
        if not self._frames:
            return
        self._selected_idx = max(0, min(len(self._frames) - 1, idx))
        self._update_ui_state()
        if not self._playing:
            self._show_frame_pixmap(self._frames[self._selected_idx].source_path)

    def _on_beat_count_changed(self, value: int) -> None:
        if self._loading_ui or not self._frames:
            return
        self._push_undo()
        self._beat_count = int(value)
        for f in self._frames:
            if f.anchor_beat is not None and f.anchor_beat >= self._beat_count:
                f.anchor_beat = None
        self._finish_edit()

    def _on_boundary_dragged(self, boundary_idx: int, delta_ms: int) -> None:
        if self._frames and resize_frame_boundary(self._frames, boundary_idx, delta_ms):
            self._finish_edit()

    def _on_delay_spin_changed(self, value: int) -> None:
        if self._loading_ui or not self._frames or self._frames[self._selected_idx].delay_ms == value:
            return
        self._push_undo()
        self._frames[self._selected_idx].delay_ms = int(value)
        self._finish_edit()

    def _rotate_to_selected(self) -> None:
        if not self._frames or self._selected_idx == 0:
            return
        self._push_undo()
        self._frames, self._selected_idx = rotate_frames(self._frames, self._selected_idx), 0
        self._finish_edit(refresh_pixmap=True)

    def _pin_selected_frame(self) -> None:
        if not self._frames:
            return
        if self._selected_idx == 0:
            QMessageBox.information(self, "提示", "第 0 帧已固定对齐第 0 拍。")
            return
        if self._beat_count <= 1:
            QMessageBox.warning(self, "无法钉拍", "当前目标只有 1 拍，无法在中间钉拍点。")
            return
        beat = self._anchor_spin.value()
        if not (0 < beat < self._beat_count):
            QMessageBox.warning(self, "拍点无效", f"锚定拍必须在 1..{self._beat_count - 1} 之间。")
            return
        self._push_undo()
        self._frames[self._selected_idx].anchor_beat = beat
        self._finish_edit()

    def _unpin_selected_frame(self) -> None:
        if self._frames and self._frames[self._selected_idx].anchor_beat is not None:
            self._push_undo()
            self._frames[self._selected_idx].anchor_beat = None
            self._finish_edit()

    def _duplicate_selected_frame(self) -> None:
        if not self._frames:
            return
        self._push_undo()
        self._frames = duplicate_frame(self._frames, self._selected_idx)
        self._selected_idx += 1
        self._finish_edit()

    def _delete_selected_frame(self) -> None:
        if not self._frames:
            return
        if len(self._frames) <= 1:
            QMessageBox.warning(self, "无法删帧", "至少需要保留 1 帧。")
            return
        self._push_undo()
        self._frames = delete_frame(self._frames, self._selected_idx)
        self._selected_idx = min(self._selected_idx, len(self._frames) - 1)
        self._finish_edit(refresh_pixmap=True)

    def _move_selected_frame(self, delta: int) -> None:
        target = self._selected_idx + delta
        if not self._frames or not (0 <= target < len(self._frames)):
            return
        self._push_undo()
        self._frames = swap_adjacent_frame(self._frames, self._selected_idx, delta)
        self._selected_idx = target
        self._finish_edit(refresh_pixmap=True)

    def _apply_snap(self) -> bool:
        if not self._frames:
            return False
        try:
            delays = snap_frames_to_beats(self._frames, self._beat_count)
        except ValueError as exc:
            QMessageBox.warning(self, "无法对齐", str(exc))
            return False
        self._push_undo()
        for frame, delay in zip(self._frames, delays):
            frame.delay_ms = delay
        self._finish_edit()
        return True

    def _update_ui_state(self) -> None:
        total_ms, target_ms = sum(f.delay_ms for f in self._frames), self._beat_count * NATIVE_BEAT_MS
        self._odd_beat_warn.setVisible(self._beat_count % 2 != 0)
        self._anchor_spin.setMaximum(max(1, self._beat_count - 1))
        if not self._frames:
            self._align_badge.setText("未加载变体")
            self._align_badge.setStyleSheet("color: #888;")
            self._btn_move_prev.setEnabled(False)
            self._btn_move_next.setEnabled(False)
            self._btn_restore.setEnabled(False)
            self._timeline.set_state([], self._beat_count, 0, None)
            return

        aligned = total_ms == target_ms and total_ms % NATIVE_BEAT_MS == 0
        self._align_badge.setText(
            f"● 已对齐（{self._beat_count} 拍 · {total_ms}ms）" if aligned
            else f"● 未对齐（当前 {total_ms}ms / 目标 {target_ms}ms）"
        )
        self._align_badge.setStyleSheet(f"color: {'#48bb78' if aligned else '#ed8936'}; font-weight: bold;")

        frame = self._frames[self._selected_idx]
        self._loading_ui = True
        self._delay_spin.setValue(frame.delay_ms)
        if frame.anchor_beat is not None and 1 <= frame.anchor_beat < self._beat_count:
            self._anchor_spin.setValue(frame.anchor_beat)
        self._loading_ui = False
        self._btn_undo.setEnabled(bool(self._undo_stack))
        self._btn_move_prev.setEnabled(self._selected_idx > 0)
        self._btn_move_next.setEnabled(self._selected_idx < len(self._frames) - 1)
        self._btn_restore.setEnabled(
            self._current_variant is not None and has_original_backup(self._current_variant, self._backup_root)
        )
        if not self._playing:
            playhead = float(sum(f.delay_ms for f in self._frames[: self._selected_idx]))
            self._timeline.set_state(self._frames, self._beat_count, self._selected_idx, playhead)
            self._status_line.setText(f"状态: 暂停 | 拍: - | 帧: {self._selected_idx + 1}/{len(self._frames)}")

    # ----- 保存与还原 -----

    def save(self) -> bool:
        if self._current_variant is None or not self._frames:
            return False
        if is_pet_running(self._lock_path):
            QMessageBox.warning(self, "桌宠正在运行", "检测到桌宠正在运行，请先退出桌宠后再保存素材。")
            return False

        total_ms, target_ms = sum(f.delay_ms for f in self._frames), self._beat_count * NATIVE_BEAT_MS
        align_before_save = False
        if total_ms != target_ms or total_ms % NATIVE_BEAT_MS != 0:
            box = QMessageBox(self)
            box.setWindowTitle("时长未对齐")
            box.setText(f"当前总时长 {total_ms}ms 与目标 {self._beat_count} 拍（{target_ms}ms）不一致。")
            btn_align = box.addButton("均分对齐并保存", QMessageBox.ButtonRole.AcceptRole)
            btn_raw = box.addButton("按当前时长保存", QMessageBox.ButtonRole.DestructiveRole)
            box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
            box.exec()
            if box.clickedButton() not in (btn_align, btn_raw):
                return False
            align_before_save = box.clickedButton() is btn_align

        if self._beat_count % 2 != 0:
            reply = QMessageBox.question(
                self, "确认奇数拍", f"当前目标为 {self._beat_count} 拍（奇数拍），偶数轮会与 4/4 强拍错位。仍要保存吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return False
        if align_before_save and not self._apply_snap():
            return False

        self._stop_playback()
        targets, skipped = build_sync_targets(
            self._current_variant, self._frames, self._initial_frame_count,
            anim_root=self._anim_root, sync_other_states=self._chk_sync_states.isChecked(),
        )
        self.assets_will_change.emit()
        written = commit_variant_save(targets, anim_root=self._anim_root, backup_root=self._backup_root)
        self.assets_changed.emit()

        self._dirty = False
        self._refresh_variants()
        lines = [f"已保存 {len(written)} 个变体：", *(f"  ✓ {t.variant.label}" for t in written)]
        if skipped:
            lines.extend(["已跳过以下状态：", *(f"  - {label}：{reason}" for label, reason in skipped)])
        lines.append("请重启桌宠以生效。")
        QMessageBox.information(self, "保存成功", "\n".join(lines))
        return True

    def _restore_original(self) -> bool:
        if self._current_variant is None:
            return False
        if is_pet_running(self._lock_path):
            QMessageBox.warning(self, "桌宠正在运行", "检测到桌宠正在运行，请先退出桌宠后再还原原始素材。")
            return False
        v = self._current_variant
        if not has_original_backup(v, self._backup_root):
            QMessageBox.warning(self, "无原始备份", f"未找到 {v.label} 的原始备份。")
            return False
        to_restore = [v] + [
            c for c in self._all_variants
            if self._chk_sync_states.isChecked() and c.label != v.label
            and (c.action_id, c.phase, c.variant) == (v.action_id, v.phase, v.variant)
            and has_original_backup(c, self._backup_root)
        ]
        reply = QMessageBox.question(
            self, "恢复原始素材",
            f"将从不可变 original/ 备份还原以下 {len(to_restore)} 个变体：\n" + "\n".join(f"  - {x.label}" for x in to_restore),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return False
        self._stop_playback()
        self.assets_will_change.emit()
        restore_original_backups(to_restore, anim_root=self._anim_root, backup_root=self._backup_root)
        self.assets_changed.emit()
        self._dirty = False
        self._refresh_variants()
        QMessageBox.information(self, "还原完成", "已恢复原始素材。请重启桌宠以生效。")
        return True

    def hideEvent(self, event) -> None:  # type: ignore[override]
        self._stop_playback()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:  # type: ignore[override]
        self._stop_playback()
        super().closeEvent(event)
