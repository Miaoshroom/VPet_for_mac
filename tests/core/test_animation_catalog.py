from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import patch

from core.playback.catalog import ActionSpec, AnimationCatalog
from core.playback.clip import Clip


def _clip(name: str) -> Clip:
    return Clip(
        frame_paths=(Path(f"{name}_000_125.png"),),
        frame_intervals_ms=(125,),
    )


class AnimationCatalogVariantTest(unittest.TestCase):
    def test_phased_stage_variants_are_not_tied_to_loop_variant(self) -> None:
        catalog = AnimationCatalog(
            {
                "raise": {
                    "normal": {
                        "loop": {
                            "01": {"main": _clip("loop_01")},
                        },
                        "start": {
                            "01": {"main": _clip("start_01")},
                            "02": {"main": _clip("start_02")},
                        },
                        "end": {
                            "01": {"main": _clip("end_01")},
                            "02": {"main": _clip("end_02")},
                        },
                    }
                }
            },
            {"raise": ActionSpec(id="raise", title="提起", type="phased")},
        )

        with patch(
            "core.playback.catalog.random.choice",
            side_effect=lambda variants: variants[-1],
        ):
            mode = catalog.mode_for("raise", "normal", action_type="phased")

        self.assertEqual(mode.loop_variant, "01")
        self.assertEqual(mode.start_variant, "02")
        self.assertEqual(mode.end_variant, "02")

    def test_loop_variant_weights_select_weighted_and_fallback_when_all_zero(self) -> None:
        clips = {
            "hide": {
                "happy": {
                    "loop": {
                        "01": {"main": _clip("v1")},
                        "02": {"main": _clip("v2")},
                        "03": {"main": _clip("v3")},
                    },
                    "start": {"01": {"main": _clip("s1")}},
                    "end": {"01": {"main": _clip("e1")}},
                }
            }
        }
        specs = {"hide": ActionSpec(id="hide", title="藏起", type="phased")}
        catalog = AnimationCatalog(
            clips,
            specs,
            loop_variant_weights={"hide": {"happy": {"01": 0, "02": 1, "03": 9}}},
        )

        seen_weights: list[list[float]] = []

        def fake_choices(variants, *, weights, k):
            seen_weights.append(list(weights))
            return [variants[2]]

        with patch("core.playback.catalog.random.choices", side_effect=fake_choices):
            mode = catalog.mode_for("hide", "happy", action_type="phased")
        self.assertEqual(mode.loop_variant, "03")
        self.assertEqual(seen_weights, [[0.0, 1.0, 9.0]])

        all_zero = AnimationCatalog(
            clips,
            specs,
            loop_variant_weights={"hide": {"happy": {"01": 0, "02": 0, "03": 0}}},
        )
        with patch(
            "core.playback.catalog.random.choice",
            side_effect=lambda variants: variants[-1],
        ) as mock_choice:
            self.assertEqual(all_zero.mode_for("hide", "happy", action_type="phased").loop_variant, "03")
            self.assertTrue(mock_choice.called)


if __name__ == "__main__":
    unittest.main()
