from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = next(path for path in Path(__file__).resolve().parents if (path / "main.py").is_file())
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PyQt6.QtGui import QColor, QHideEvent, QImage, QPixmap
from PyQt6.QtWidgets import QApplication, QMessageBox

from core.app_paths import acquire_pet_runtime_lock, release_pet_runtime_lock
from core.playback import clip as clip_module
from core.playback.clip import clear_frame_cache
import editor.tabs.asset_prep as asset_prep_tab_module
import editor.tabs.assets as assets_tab_module
import editor.tabs.beat_sync as beat_sync_module
from editor.tabs.beat_sync import (
    BeatFrame,
    BeatSyncTab,
    OLD_PREFIX,
    ORIGINAL_TMP_PREFIX,
    PREVIEW_SIZE_PX,
    STAGE_PREFIX,
    TRASH_PREFIX,
    _backup_slot_dir,
    build_sync_targets,
    commit_variant_save,
    delete_frame,
    discover_editable_variants,
    duplicate_frame,
    load_beat_frames,
    resize_frame_boundary,
    rotate_frames,
    snap_frames_to_beats,
    swap_adjacent_frame,
)
from editor.window import EditorWindow


def _rgb(idx: int) -> tuple[int, int, int]:
    return ((idx * 37 + 17) % 256, (idx * 73 + 53) % 256, (idx * 109 + 97) % 256)


def _pixel_rgb(path: Path) -> tuple[int, int, int]:
    c = QImage(str(path)).pixelColor(1, 1)
    return (c.red(), c.green(), c.blue())


def _create_frames(
    layer_dir: Path,
    delays: list[int],
    *,
    prefix: str = "3",
    color_offset: int = 0,
    sizes: list[tuple[int, int]] | None = None,
) -> None:
    layer_dir.mkdir(parents=True, exist_ok=True)
    for idx, delay in enumerate(delays):
        w, h = sizes[idx] if sizes else (4, 4)
        pix = QPixmap(w, h)
        pix.fill(QColor(*_rgb(color_offset + idx)))
        assert pix.save(str(layer_dir / f"{prefix}_{idx:03d}_{delay}.png"), "PNG")


def _snapshot(layer_dir: Path) -> list[tuple[str, tuple[int, int, int]]]:
    return [(p.name, _pixel_rgb(p)) for p in sorted(layer_dir.glob("*.png"))]


class BeatSyncEditorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def _temp_env(self) -> tuple[Path, Path, Path]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        anim_root, backup_root, lock_path = root / "animations", root / "backups", root / "pet.lock"
        anim_root.mkdir()
        backup_root.mkdir()
        return anim_root, backup_root, lock_path

    def _make_tab(self, anim_root: Path, backup_root: Path, lock_path: Path) -> BeatSyncTab:
        tab = BeatSyncTab(anim_root=anim_root, backup_root=backup_root, lock_path=lock_path)
        self.addCleanup(tab.deleteLater)
        self.addCleanup(tab.close)
        return tab

    def test_uniform_snap_boundary_anchors_and_frame_ops(self) -> None:
        b_frames = [BeatFrame(Path("3_000_100.png"), 0, 100), BeatFrame(Path("3_001_100.png"), 1, 100, anchor_beat=1)]
        self.assertEqual(resize_frame_boundary(b_frames, 0, 40), 40)
        self.assertEqual((b_frames[0].delay_ms, b_frames[1].delay_ms, b_frames[1].anchor_beat), (140, 60, None))
        self.assertEqual(resize_frame_boundary(b_frames, 0, 200), 40)
        self.assertEqual((b_frames[0].delay_ms, b_frames[1].delay_ms), (180, 20))
        self.assertEqual(resize_frame_boundary(b_frames, 0, -500), -160)
        self.assertEqual((b_frames[0].delay_ms, b_frames[1].delay_ms), (20, 180))

        anchored = [BeatFrame(Path(f"B_{i:03d}_125.png"), i, 125) for i in range(8)]
        anchored[2].anchor_beat, anchored[5].anchor_beat = 1, 3
        delays = snap_frames_to_beats(anchored, 4)
        self.assertEqual((sum(delays), sum(delays[:2]), sum(delays[:5])), (2000, 500, 1500))
        self.assertTrue(all(d >= 20 for d in delays))

        anchored[5].anchor_beat = 1
        with self.assertRaises(ValueError):
            snap_frames_to_beats(anchored, 4)
        overloaded = [BeatFrame(Path(f"B_{i:03d}_125.png"), i, 125) for i in range(28)]
        overloaded[26].anchor_beat = 1
        with self.assertRaises(ValueError):
            snap_frames_to_beats(overloaded, 4)

        rot = rotate_frames([BeatFrame(Path(f"_{i:03d}_125.png"), i, 125, anchor_beat=1 if i == 2 else None) for i in range(4)], 2)
        self.assertEqual([f.original_index for f in rot], [2, 3, 0, 1])
        self.assertTrue(all(f.anchor_beat is None for f in rot))
        duped = duplicate_frame(rot, 1)
        self.assertEqual([f.original_index for f in duped], [2, 3, 3, 0, 1])
        self.assertEqual([f.original_index for f in delete_frame(duped, 1)], [2, 3, 0, 1])
        with self.assertRaises(ValueError):
            delete_frame([BeatFrame(Path("_000_125.png"), 0, 125)], 0)

        anchored_swap = [BeatFrame(Path(f"_{i:03d}_{100 + i * 25}.png"), i, 100 + i * 25, anchor_beat=i or None) for i in range(4)]
        swapped = swap_adjacent_frame(anchored_swap, 1, 1)
        self.assertEqual([f.original_index for f in swapped], [0, 2, 1, 3])
        self.assertEqual([f.delay_ms for f in swapped], [100, 150, 125, 175])
        self.assertEqual([f.anchor_beat for f in swapped], [None, None, None, 3])
        swapped_back = swap_adjacent_frame(swapped, 1, -1)
        self.assertEqual([f.original_index for f in swapped_back], [2, 0, 1, 3])
        self.assertEqual([f.anchor_beat for f in swapped_back], [None, None, None, 3])
        with self.assertRaises(IndexError):
            swap_adjacent_frame(swapped, 3, 1)
        with self.assertRaises(IndexError):
            swap_adjacent_frame(swapped, 0, -1)

        anim_root, backup_root, lock_path = self._temp_env()
        _create_frames(anim_root / "dance_swap" / "happy" / "loop" / "01" / "main", [100, 150, 250])
        tab = self._make_tab(anim_root, backup_root, lock_path)
        self.assertFalse(tab._btn_move_prev.isEnabled())
        tab._select_frame(1)
        self.assertTrue(tab._btn_move_prev.isEnabled() and tab._btn_move_next.isEnabled())
        tab._btn_move_next.click()
        self.assertEqual(([f.original_index for f in tab._frames], tab._selected_idx), ([0, 2, 1], 2))
        self.assertTrue(tab._btn_move_prev.isEnabled() and not tab._btn_move_next.isEnabled())
        tab._btn_move_prev.click()
        self.assertEqual(([f.original_index for f in tab._frames], tab._selected_idx), ([0, 1, 2], 1))
        tab._btn_move_prev.click()
        self.assertEqual(([f.original_index for f in tab._frames], tab._selected_idx), ([1, 0, 2], 0))
        self.assertFalse(tab._btn_move_prev.isEnabled())
        tab._undo()
        self.assertEqual(([f.original_index for f in tab._frames], tab._selected_idx), ([0, 1, 2], 1))
        self.assertTrue(tab._btn_move_prev.isEnabled() and tab._btn_move_next.isEnabled())

    def test_independent_metronome_clock_odd_beat_drift_and_fixed_preview_size(self) -> None:
        anim_root, backup_root, lock_path = self._temp_env()
        # 含极端异形尺寸帧，验证小窗口播放时预览框尺寸完全固定不抖动
        _create_frames(
            anim_root / "dance_music_2" / "happy" / "loop" / "01" / "main",
            [125] * 22,
            sizes=[(420, 80) if i % 2 == 0 else (80, 420) for i in range(22)],
        )
        tab = self._make_tab(anim_root, backup_root, lock_path)
        tab.resize(640, 420)
        tab.show()
        self.app.processEvents()
        self.assertEqual((tab._preview_label.width(), tab._preview_label.height()), (PREVIEW_SIZE_PX, PREVIEW_SIZE_PX))

        tab._bpm_slider.setValue(120)
        tab._start_loop_playback()
        tab._tick_timer.stop()
        for _ in range(130):  # 6500ms > 2 * 2750ms
            tab._advance_playback(0.050)
        self.app.processEvents()
        self.assertEqual([ts for _, ts, _ in tab._beat_events], [float(i * 500) for i in range(14)])
        self.assertEqual((tab._preview_label.width(), tab._preview_label.height()), (PREVIEW_SIZE_PX, PREVIEW_SIZE_PX))

        anim2, bak2, lock2 = self._temp_env()
        _create_frames(anim2 / "dance_single" / "happy" / "loop" / "01" / "main", [125] * 12, prefix="_")
        tab2 = self._make_tab(anim2, bak2, lock2)
        tab2._start_loop_playback()
        tab2._tick_timer.stop()
        for _ in range(40):
            tab2._advance_playback(0.050)
        by_beat = {b: (ts, strong) for b, ts, strong in tab2._beat_events}
        self.assertEqual((by_beat[0], by_beat[3]), ((0.0, True), (1500.0, False)))

    def test_runtime_lock_blocks_save_and_restore(self) -> None:
        anim_root, backup_root, lock_path = self._temp_env()
        main_dir = anim_root / "dance_music_2" / "happy" / "loop" / "01" / "main"
        _create_frames(main_dir, [100, 150, 125, 125] * 4)
        orig_snap = _snapshot(main_dir)
        tab = self._make_tab(anim_root, backup_root, lock_path)
        self.assertTrue(tab._apply_snap())

        fd = acquire_pet_runtime_lock(lock_path)
        try:
            with patch.object(QMessageBox, "warning") as warn, patch.object(QMessageBox, "information"):
                self.assertFalse(tab.save())
                self.assertTrue(warn.called)
                self.assertEqual(_snapshot(main_dir), orig_snap)
        finally:
            release_pet_runtime_lock(fd)

        with patch.object(QMessageBox, "information"):
            self.assertTrue(tab.save())
        saved_snap = _snapshot(main_dir)
        self.assertEqual([f.delay_ms for f in load_beat_frames(main_dir)], [125] * 16)

        fd2 = acquire_pet_runtime_lock(lock_path)
        try:
            with patch.object(QMessageBox, "warning") as warn, patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                self.assertFalse(tab._restore_original())
                self.assertTrue(warn.called)
                self.assertEqual(_snapshot(main_dir), saved_snap)
        finally:
            release_pet_runtime_lock(fd2)

        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), patch.object(QMessageBox, "information"):
            self.assertTrue(tab._restore_original())
        self.assertEqual(_snapshot(main_dir), orig_snap)

    def test_crash_recovery_and_multilayer_exclusion(self) -> None:
        anim_root, backup_root, _ = self._temp_env()
        vdir = anim_root / "dance_music_2" / "happy" / "loop" / "01"
        main_dir = vdir / "main"
        _create_frames(main_dir, [125, 250, 125, 250], prefix="_")
        expected = _snapshot(main_dir)

        os.rename(main_dir, vdir / f"{OLD_PREFIX}crash1")
        _create_frames(vdir / f"{STAGE_PREFIX}crash1", [200, 200], prefix="_", color_offset=50)
        tmp_bak = backup_root / "beat_sync" / "dance_music_2" / "happy" / "loop" / "01" / f"{ORIGINAL_TMP_PREFIX}deadbeef"
        _create_frames(tmp_bak, [125], prefix="_", color_offset=99)
        for layer in ("back", "main", "front"):
            _create_frames(anim_root / "eat" / "normal" / "single" / "01" / layer, [125, 125], prefix="1")

        variants = discover_editable_variants(anim_root, backup_root=backup_root)
        self.assertEqual(_snapshot(main_dir), expected)
        self.assertFalse(any(p.name.startswith((OLD_PREFIX, STAGE_PREFIX)) for p in vdir.iterdir()))
        self.assertFalse(tmp_bak.exists())
        labels = [v.label for v in variants]
        self.assertIn("dance_music_2/happy/loop/01", labels)
        self.assertNotIn("eat/normal/single/01", labels)

    def test_multistate_phase2_rollback_retry_and_24_24_30_skip(self) -> None:
        anim_root, backup_root, _ = self._temp_env()
        happy_dir = anim_root / "dance_music_2" / "happy" / "loop" / "02" / "main"
        normal_dir = anim_root / "dance_music_2" / "normal" / "loop" / "02" / "main"
        poor_dir = anim_root / "dance_music_2" / "poor_condition" / "loop" / "02" / "main"
        _create_frames(happy_dir, [125, 250, 125] * 8, prefix="1")
        _create_frames(normal_dir, [125, 250, 125] * 8, prefix="4")
        _create_frames(poor_dir, [125] * 30, prefix="9", color_offset=40)
        happy_orig, normal_orig, poor_orig = _snapshot(happy_dir), _snapshot(normal_dir), _snapshot(poor_dir)

        happy_var = next(v for v in discover_editable_variants(anim_root) if v.state == "happy")
        rotated = rotate_frames(load_beat_frames(happy_dir), 3)
        targets, skipped = build_sync_targets(happy_var, rotated, 24, anim_root=anim_root, sync_other_states=True)
        self.assertEqual([t.variant.state for t in targets], ["happy", "normal"])
        self.assertEqual(len(skipped), 1)
        self.assertIn("30 != 24", skipped[0][1])

        real_rename = os.rename

        def fail_second_stage(src, dst) -> None:
            if Path(src).name.startswith(STAGE_PREFIX) and Path(dst) == normal_dir:
                raise OSError("simulated disk error")
            real_rename(src, dst)

        with patch.object(beat_sync_module.os, "rename", side_effect=fail_second_stage):
            with self.assertRaises(OSError):
                commit_variant_save(targets, anim_root=anim_root, backup_root=backup_root)

        self.assertEqual((_snapshot(happy_dir), _snapshot(normal_dir)), (happy_orig, normal_orig))
        for parent in (happy_dir.parent, normal_dir.parent):
            self.assertFalse(any(p.name.startswith((STAGE_PREFIX, OLD_PREFIX, TRASH_PREFIX)) for p in parent.iterdir()))

        commit_variant_save(targets, anim_root=anim_root, backup_root=backup_root)
        h_pngs, n_pngs = sorted(happy_dir.glob("*.png")), sorted(normal_dir.glob("*.png"))
        self.assertTrue(h_pngs[0].name.startswith("1_000_") and n_pngs[0].name.startswith("4_000_"))
        self.assertEqual((_pixel_rgb(h_pngs[0]), _pixel_rgb(n_pngs[0])), (_rgb(3), _rgb(3)))
        self.assertEqual(_snapshot(poor_dir), poor_orig)
        for t in targets:
            orig_pngs = sorted((_backup_slot_dir(backup_root, t.variant) / "original").glob("*.png"))
            self.assertEqual(_pixel_rgb(orig_pngs[0]), _rgb(0))

    def test_hide_event_consecutive_saves_and_editor_window_coordination(self) -> None:
        anim_root, backup_root, lock_path = self._temp_env()
        eat_main = anim_root / "eat" / "normal" / "single" / "01" / "main"
        _create_frames(eat_main, [100, 150, 250, 500], prefix="1")
        orig_snap = _snapshot(eat_main)

        tab = self._make_tab(anim_root, backup_root, lock_path)
        tab._start_loop_playback()
        tab.hideEvent(QHideEvent())
        self.assertFalse(tab._playing or tab._tick_timer.isActive())

        with patch.object(QMessageBox, "information"):
            self.assertTrue(tab._apply_snap() and tab.save())
            tab._select_frame(2)
            tab._rotate_to_selected()
            self.assertTrue(tab.save())
        self.assertEqual(_pixel_rgb(sorted(eat_main.glob("*.png"))[0]), _rgb(2))
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), patch.object(QMessageBox, "information"):
            self.assertTrue(tab._restore_original())
        self.assertEqual(_snapshot(eat_main), orig_snap)

        clear_frame_cache()
        self.addCleanup(clear_frame_cache)
        pet_running = False
        with (
            patch.object(beat_sync_module, "ANIM_ROOT", anim_root),
            patch.object(beat_sync_module, "BACKUP_ROOT", backup_root),
            patch.object(beat_sync_module, "is_pet_running", side_effect=lambda _lp=None: pet_running),
            patch.object(assets_tab_module, "ANIM_ROOT", anim_root),
            patch.object(asset_prep_tab_module, "ANIM_ROOT", anim_root),
        ):
            win = EditorWindow()
            self.addCleanup(win.deleteLater)
            self.addCleanup(win.close)
            self.addCleanup(win._care_overlay_tab._player.stop)
            self.addCleanup(win._assets_tab._player.stop)

            win._assets_tab._preview_variant("eat", "normal", "single", "01")
            win._care_overlay_tab._set_combo_data(win._care_overlay_tab._action, "eat")
            win._care_overlay_tab._set_combo_data(win._care_overlay_tab._state, "normal")
            win._care_overlay_tab._refresh_preview(play=True)
            win._care_overlay_tab._center_x.setValue(0.77)
            self.assertTrue(any("1_000_100.png" in k for k in clip_module._FRAME_CACHE))

            win._beat_sync_tab._apply_snap()
            win._tabs.setCurrentWidget(win._beat_sync_tab)
            pet_running = True
            with patch.object(QMessageBox, "warning") as warn, patch.object(QMessageBox, "information") as info:
                win._save_current()
                self.assertTrue(warn.called and not info.called)

            pet_running = False
            states_before: list[tuple[bool, bool]] = []
            real_commit = beat_sync_module.commit_variant_save

            def spy_commit(*args, **kwargs):
                states_before.append((win._assets_tab._player.is_playing(), win._care_overlay_tab._player.is_playing()))
                return real_commit(*args, **kwargs)

            with patch.object(beat_sync_module, "commit_variant_save", side_effect=spy_commit), patch.object(QMessageBox, "information") as info:
                win._save_current()
                self.assertEqual(info.call_count, 1)

            self.assertEqual(states_before, [(False, False)])
            self.assertFalse(any("1_000_100.png" in k for k in clip_module._FRAME_CACHE))
            win._assets_tab._preview_variant("eat", "normal", "single", "01")
            win._care_overlay_tab._refresh_preview(play=False)
            self.assertAlmostEqual(win._care_overlay_tab._center_x.value(), 0.77, places=3)

    def test_discover_variants_falls_back_to_dance_prefix_when_config_missing_or_empty(self) -> None:
        anim_root, _, _ = self._temp_env()
        _create_frames(anim_root / "dance_custom" / "normal" / "loop" / "01" / "main", [250, 250])
        _create_frames(anim_root / "groove_custom" / "normal" / "loop" / "01" / "main", [250, 250])

        with tempfile.TemporaryDirectory() as tmpdir:
            missing_cfg = Path(tmpdir) / "missing.json"
            with patch.object(beat_sync_module, "config_path", return_value=missing_cfg):
                by_id = {v.action_id: v.is_dance for v in discover_editable_variants(anim_root)}
            self.assertEqual(by_id, {"dance_custom": True, "groove_custom": False})

            cfg = Path(tmpdir) / "music_dance.json"
            cfg.write_text('{"phased_modes": ["groove_custom"]}', encoding="utf-8")
            with patch.object(beat_sync_module, "config_path", return_value=cfg):
                by_id_cfg = {v.action_id: v.is_dance for v in discover_editable_variants(anim_root)}
            self.assertEqual(by_id_cfg, {"dance_custom": False, "groove_custom": True})


if __name__ == "__main__":
    unittest.main()
