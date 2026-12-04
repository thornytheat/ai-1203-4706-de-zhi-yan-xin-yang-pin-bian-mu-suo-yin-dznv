"""M5 半开孔深区间检索单元测试（覆盖 TRAP-23、TRAP-43、TRAP-53）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core_sample_index.borehole_record_clean import BoreholeRecordCleaner
from core_sample_index.core_repository import CoreCatalogStore
from core_sample_index.depth_interval_search import (
    DepthIntervalQuery,
    DepthIntervalSearcher,
    compute_half_open_overlap,
    depth_point_in_interval,
    partition_depth_coverage,
)
from core_sample_index.incremental_postings import IncrementalPostingsBuilder
from core_sample_index.lithology_manifest import LithologyManifestService

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestDepthIntervalSearch(unittest.TestCase):
    """验证半开区间端点归属、批不变检索输出以及空命中安全返回。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = CoreCatalogStore(Path(self._tmp.name) / "search_test.sqlite3")
        self.manifest = LithologyManifestService(self.store)
        self.postings = IncrementalPostingsBuilder(self.store, self.manifest, segment_size=3)
        self.searcher = DepthIntervalSearcher()
        self.profile = {
            "temperature": 1.25,
            "lithology_weight": 2.4,
            "mineral_weight": 3.1,
            "enable_bigram_terms": True,
        }
        cleaner = BoreholeRecordCleaner()
        base_clean = cleaner.clean_batch(cleaner.read_tsv_records(SAMPLE_DIR / "zk204_core_baseline.tsv"))
        delta_clean = cleaner.clean_batch(cleaner.read_tsv_records(SAMPLE_DIR / "zk204_delta_batch.tsv"))
        self.manifest.commit_samples(base_clean.cleaned + delta_clean.cleaned)
        self.index = self.postings.build_and_publish_epoch(self.profile, summary_note="full")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_trap23_half_open_boundary_adjacent_no_double_count(self) -> None:
        # TRAP-23: 相邻半开区间 [0.0, 45.5) 与 [45.5, 120.0) 在公共边界 45.5 不重不漏
        self.assertEqual(compute_half_open_overlap(0.0, 45.5, 45.5, 120.0), 0.0)
        self.assertAlmostEqual(compute_half_open_overlap(40.0, 60.0, 45.5, 120.0), 14.5, places=6)

        left_res = self.searcher.search_single(
            self.index,
            DepthIntervalQuery(query_id="Q-L", query_text="", borehole_id="ZK-204", top_m=0.0, bottom_m=45.5),
        )
        right_res = self.searcher.search_single(
            self.index,
            DepthIntervalQuery(query_id="Q-R", query_text="", borehole_id="ZK-204", top_m=45.5, bottom_m=120.0),
        )
        left_ids = {cand.sample_id for cand in left_res.candidates}
        right_ids = {cand.sample_id for cand in right_res.candidates}
        self.assertEqual(left_ids, {"CORE-ZK204-001"})
        self.assertEqual(right_ids, {"CORE-ZK204-002"})
        self.assertTrue(left_ids.isdisjoint(right_ids))

    def test_trap23_partition_depth_coverage_conserves_total_meters(self) -> None:
        # TRAP-23: 连续相邻半开分桶切分 ZK-204，各桶重合长度之和精确等于总孔深 590.0m
        report = partition_depth_coverage(
            self.index,
            borehole_id="ZK-204",
            boundaries_m=[0.0, 45.5, 120.0, 215.0, 340.0, 468.5, 590.0],
        )
        self.assertAlmostEqual(report.total_covered_m, 590.0, places=6)
        flat_assigned = [sid for bucket in report.assigned_sample_ids for sid in bucket]
        self.assertEqual(len(flat_assigned), len(set(flat_assigned)))
        self.assertEqual(len(flat_assigned), 6)

    def test_depth_point_in_interval_left_closed_right_open(self) -> None:
        # TRAP-23: 测深点恰好落在分界点 45.5m 时仅归属右侧区间 [45.5, 120.0)
        self.assertFalse(depth_point_in_interval(45.5, 0.0, 45.5))
        self.assertTrue(depth_point_in_interval(45.5, 45.5, 120.0))
        self.assertTrue(depth_point_in_interval(0.0, 0.0, 45.5))

    def test_trap53_batch_invariance_single_vs_mixed_length_batch_eight(self) -> None:
        # TRAP-53: batch=1 逐条检索与 batch=8 混长短拼批检索的得分与顺序完全一致（误差 <1e-6）
        queries = [
            DepthIntervalQuery("B1", "石英", borehole_id="ZK-204", top_m=0.0, bottom_m=600.0),
            DepthIntervalQuery(
                "B2",
                "硅化蚀变花岗闪长岩 网脉状石英 黄铜矿 辉钼矿 薄膜 热液角砾",
                borehole_id="ZK-204",
                top_m=100.0,
                bottom_m=590.0,
            ),
            DepthIntervalQuery("B3", "黄铁矿", top_m=40.0, bottom_m=350.0),
            DepthIntervalQuery("B4", "磁铁矿 矽卡岩 石榴子石 大理岩 致密块状"),
            DepthIntervalQuery("B5", "褐铁矿", borehole_id="ZK-309", top_m=0.0, bottom_m=100.0),
            DepthIntervalQuery("B6", "斑状二长花岗岩 钾长石 黑云母 黄铜矿"),
            DepthIntervalQuery("B7", "不存在的虚拟岩性词元"),
            DepthIntervalQuery("B8", "绿帘石 闪长玢岩", borehole_id="ZK-309", top_m=190.0, bottom_m=320.0),
        ]
        singles = [self.searcher.search_single(self.index, q) for q in queries]
        batched = self.searcher.search_batch(self.index, queries)

        self.assertEqual(batched.batch_size, 8)
        self.assertGreater(batched.padded_token_width, 5)
        for single_res, batch_res in zip(singles, batched.results):
            self.assertEqual(single_res.status, batch_res.status)
            self.assertEqual(len(single_res.candidates), len(batch_res.candidates))
            for c_single, c_batch in zip(single_res.candidates, batch_res.candidates):
                self.assertEqual(c_single.sample_id, c_batch.sample_id)
                self.assertLess(abs(c_single.lexical_score - c_batch.lexical_score), 1e-6)
                self.assertLess(abs(c_single.overlap_ratio - c_batch.overlap_ratio), 1e-6)

    def test_trap43_empty_result_and_empty_index_safe_return(self) -> None:
        # TRAP-43: 无命中查询与空世代索引均安全返回约定状态码，不抛除零异常
        no_hit = self.searcher.search_single(
            self.index,
            DepthIntervalQuery("Q-MISS", "金伯利金刚石", borehole_id="ZK-204", top_m=1500.0, bottom_m=1800.0),
        )
        self.assertEqual(no_hit.status, "EMPTY_RESULT")
        self.assertEqual(no_hit.empty_reason, "NO_DEPTH_OR_TERM_MATCH")
        self.assertEqual(len(no_hit.candidates), 0)

        empty_index = self.postings.build_and_publish_epoch(
            self.profile,
            summary_note="empty_epoch",
            explicit_sample_ids=[],
        )
        empty_res = self.searcher.search_single(
            empty_index,
            DepthIntervalQuery("Q-EMPTY-IDX", "石英"),
        )
        self.assertEqual(empty_res.status, "EMPTY_RESULT")
        self.assertEqual(empty_res.empty_reason, "EMPTY_INDEX_EPOCH")

    def test_required_minerals_and_borehole_filter_precision(self) -> None:
        res = self.searcher.search_single(
            self.index,
            DepthIntervalQuery(
                query_id="Q-MIN",
                query_text="黄铜矿",
                borehole_id="ZK-204",
                required_minerals=("黄铜矿", "辉钼矿"),
            ),
        )
        self.assertEqual(res.status, "OK")
        self.assertEqual([c.sample_id for c in res.candidates], ["CORE-ZK204-003"])

    def test_invalid_depth_window_returns_empty_without_exception(self) -> None:
        res = self.searcher.search_single(
            self.index,
            DepthIntervalQuery("Q-BADWIN", "石英", borehole_id="ZK-204", top_m=200.0, bottom_m=150.0),
        )
        self.assertEqual(res.status, "EMPTY_RESULT")
        self.assertEqual(res.empty_reason, "INVALID_HALF_OPEN_WINDOW")


if __name__ == "__main__":
    unittest.main()
