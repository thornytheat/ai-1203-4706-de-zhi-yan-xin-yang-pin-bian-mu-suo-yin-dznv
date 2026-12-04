"""M1 岩芯编目清洗模块单元测试（覆盖 TRAP-06 与 TRAP-45）。"""

from __future__ import annotations

import unittest
from pathlib import Path

from core_sample_index.borehole_record_clean import (
    BoreholeRecordCleaner,
    extract_geology_anchors,
    parse_numeric_with_unit,
)

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestBoreholeRecordClean(unittest.TestCase):
    """验证全角/千分位/单位归一、字符级 Offset 对齐与脏行隔离。"""

    def test_trap06_fullwidth_thousand_and_unit_normalization(self) -> None:
        # TRAP-06: 千分位、全角数字与长度单位后缀归一化
        res_meters = parse_numeric_with_unit("１,０２０.５ m")
        self.assertTrue(res_meters.ok)
        self.assertAlmostEqual(res_meters.value or 0.0, 1020.5, places=6)

        res_zh_unit = parse_numeric_with_unit("1,145.25米")
        self.assertTrue(res_zh_unit.ok)
        self.assertAlmostEqual(res_zh_unit.value or 0.0, 1145.25, places=6)

        res_cm = parse_numeric_with_unit("114525 cm")
        self.assertTrue(res_cm.ok)
        self.assertAlmostEqual(res_cm.value or 0.0, 1145.25, places=6)

    def test_trap06_invalid_numeric_returns_reason_without_crash(self) -> None:
        # TRAP-06: 非法数字与未知单位不崩溃并返回明确错误原因
        bad_text = parse_numeric_with_unit("abc m")
        self.assertFalse(bad_text.ok)
        self.assertIn("MALFORMED_NUMBER", bad_text.error_reason)

        bad_unit = parse_numeric_with_unit("120.5 ft")
        self.assertFalse(bad_unit.ok)
        self.assertIn("UNSUPPORTED_UNIT", bad_unit.error_reason)

        out_of_range = parse_numeric_with_unit("9999.0 m", min_val=0.0, max_val=6000.0)
        self.assertFalse(out_of_range.ok)
        self.assertIn("ABOVE_MAX_BOUND", out_of_range.error_reason)

    def test_trap45_mixed_cjk_emoji_combining_offset_alignment(self) -> None:
        # TRAP-45: 含全角字母、组合附加符、Emoji 与中英混排时原文切片精确吻合
        raw_text = "深孔Ａ段e\u0301CuFeS₂黄铜矿🪨富集带"
        anchors = extract_geology_anchors(raw_text, "description")
        self.assertGreater(len(anchors), 0)
        for anchor in anchors:
            sliced = raw_text[anchor.offset_begin : anchor.offset_end]
            self.assertEqual(sliced, anchor.surface_form)
        norm_terms = {anchor.norm_term for anchor in anchors}
        self.assertIn("黄铜", norm_terms)
        self.assertIn("铜矿", norm_terms)
        self.assertIn("ecufes2", norm_terms)

    def test_clean_dirty_tsv_quarantines_inverted_and_malformed_rows(self) -> None:
        cleaner = BoreholeRecordCleaner()
        raw_rows = cleaner.read_tsv_records(SAMPLE_DIR / "zk_dirty_errata_samples.tsv")
        summary = cleaner.clean_batch(raw_rows)
        self.assertEqual(len(summary.cleaned), 2)
        self.assertEqual(len(summary.quarantined), 2)
        error_map = {item.sample_id: item.error_code for item in summary.quarantined}
        self.assertEqual(error_map["CORE-DIRTY-BAD1"], "INVALID_DEPTH_INTERVAL")
        self.assertEqual(error_map["CORE-DIRTY-BAD2"], "INVALID_DEPTH_VALUE")

    def test_clean_baseline_tsv_all_rows_accepted(self) -> None:
        cleaner = BoreholeRecordCleaner()
        raw_rows = cleaner.read_tsv_records(SAMPLE_DIR / "zk204_core_baseline.tsv")
        summary = cleaner.clean_batch(raw_rows)
        self.assertEqual(len(summary.cleaned), 6)
        self.assertEqual(len(summary.quarantined), 0)
        first = summary.cleaned[0]
        self.assertEqual(first.sample_id, "CORE-ZK204-001")
        self.assertAlmostEqual(first.top_m, 0.0, places=6)
        self.assertAlmostEqual(first.bottom_m, 45.5, places=6)

    def test_missing_required_fields_quarantined(self) -> None:
        cleaner = BoreholeRecordCleaner()
        summary = cleaner.clean_batch(
            [
                {
                    "sample_id": "",
                    "borehole_id": "ZK-204",
                    "top_m": "10",
                    "bottom_m": "20",
                    "lithology": "花岗岩",
                }
            ]
        )
        self.assertEqual(len(summary.cleaned), 0)
        self.assertEqual(len(summary.quarantined), 1)
        self.assertEqual(summary.quarantined[0].error_code, "MISSING_KEY_FIELD")

    def test_density_and_recovery_bounds_validation(self) -> None:
        cleaner = BoreholeRecordCleaner(density_bounds=(1.2, 6.0))
        summary = cleaner.clean_batch(
            [
                {
                    "sample_id": "CORE-DENS-BAD",
                    "borehole_id": "ZK-204",
                    "top_m": "10.0 m",
                    "bottom_m": "20.0 m",
                    "lithology": "花岗岩",
                    "bulk_density": "12.5 g/cm³",
                    "recovery_pct": "95%",
                }
            ]
        )
        self.assertEqual(len(summary.cleaned), 0)
        self.assertEqual(len(summary.quarantined), 1)
        self.assertEqual(summary.quarantined[0].error_code, "INVALID_PHYSICAL_METRIC")


if __name__ == "__main__":
    unittest.main()
