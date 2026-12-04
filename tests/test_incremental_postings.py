"""M3 增量倒排分段构建与配置缓存失效单元测试（覆盖 TRAP-54）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core_sample_index.borehole_record_clean import BoreholeRecordCleaner
from core_sample_index.core_repository import CoreCatalogStore
from core_sample_index.incremental_postings import (
    IncrementalPostingsBuilder,
    check_pipeline_acyclic,
    digest_rerank_profile,
)
from core_sample_index.lithology_manifest import LithologyManifestService

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestIncrementalPostings(unittest.TestCase):
    """验证倒排增量分段、DAG 环检测与基于世代+配置哈希的缓存失效。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = CoreCatalogStore(Path(self._tmp.name) / "postings_test.sqlite3")
        self.manifest = LithologyManifestService(self.store)
        self.postings = IncrementalPostingsBuilder(self.store, self.manifest, segment_size=2)
        cleaner = BoreholeRecordCleaner()
        baseline = cleaner.clean_batch(cleaner.read_tsv_records(SAMPLE_DIR / "zk204_core_baseline.tsv"))
        self.manifest.commit_samples(baseline.cleaned)
        self.base_profile = {
            "temperature": 1.25,
            "lithology_weight": 2.4,
            "mineral_weight": 3.1,
            "enable_bigram_terms": True,
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_trap54_config_digest_change_invalidates_stale_cache(self) -> None:
        # TRAP-54: 修改上游切词或权重参数后自动拒绝旧缓存并重算分段索引
        first = self.postings.build_and_publish_epoch(self.base_profile, summary_note="baseline")
        self.assertFalse(first.from_cache)
        self.assertEqual(self.postings.rebuild_count, 1)

        cached = self.postings.acquire_index(self.base_profile)
        self.assertTrue(cached.from_cache)
        self.assertEqual(self.postings.rebuild_count, 1)

        changed_profile = dict(self.base_profile)
        changed_profile["enable_bigram_terms"] = False
        changed_profile["lithology_weight"] = 4.0
        rebuilt = self.postings.acquire_index(changed_profile)
        self.assertFalse(rebuilt.from_cache)
        self.assertNotEqual(rebuilt.cache_token, first.cache_token)
        self.assertEqual(self.postings.rebuild_count, 2)

    def test_trap54_dag_cycle_detection_rejects_cyclic_graph(self) -> None:
        # TRAP-54: 阶段计算图存在环依赖时显式抛出异常阻止运行
        cyclic = {
            "tokenize": ("publish",),
            "partition": ("tokenize",),
            "publish": ("partition",),
        }
        with self.assertRaises(ValueError) as ctx:
            check_pipeline_acyclic(cyclic)
        self.assertIn("POSTINGS_DAG_CYCLE_AT", str(ctx.exception))

        acyclic_order = check_pipeline_acyclic(self.postings.BUILD_GRAPH)
        self.assertEqual(acyclic_order[0], "load_manifest")
        self.assertEqual(acyclic_order[-1], "publish_epoch")

    def test_same_epoch_and_config_hits_memory_cache(self) -> None:
        built = self.postings.build_and_publish_epoch(self.base_profile, summary_note="v1")
        reloaded = self.postings.acquire_index(self.base_profile)
        self.assertTrue(reloaded.from_cache)
        self.assertEqual(reloaded.cache_token, built.cache_token)
        self.assertEqual(reloaded.epoch.epoch_id, built.epoch.epoch_id)

    def test_incremental_segments_partition_and_tombstone_exclusion(self) -> None:
        built = self.postings.build_and_publish_epoch(
            self.base_profile,
            summary_note="with_tombstone",
            tombstones=["CORE-ZK204-004"],
        )
        self.assertEqual(len(built.samples_by_id), 5)
        self.assertNotIn("CORE-ZK204-004", built.samples_by_id)
        self.assertEqual(len(built.segments), 3)
        self.assertEqual(built.epoch.tombstones, ("CORE-ZK204-004",))

    def test_multiple_epoch_publishes_track_parent_epoch_chain(self) -> None:
        ep1 = self.postings.build_and_publish_epoch(self.base_profile, summary_note="ep1")
        ep2 = self.postings.build_and_publish_epoch(self.base_profile, summary_note="ep2")
        self.assertIsNone(ep1.epoch.parent_epoch)
        self.assertEqual(ep2.epoch.parent_epoch, ep1.epoch.epoch_id)
        live = self.postings.get_live_epoch()
        assert live is not None
        self.assertEqual(live.epoch_id, ep2.epoch.epoch_id)
        self.assertEqual(len(self.postings.list_epochs()), 2)

    def test_drop_cache_forces_clean_materialization(self) -> None:
        self.postings.build_and_publish_epoch(self.base_profile, summary_note="ep1")
        dropped = self.postings.drop_cache()
        self.assertEqual(dropped, 1)
        reloaded = self.postings.acquire_index(self.base_profile)
        self.assertFalse(reloaded.from_cache)
        self.assertEqual(digest_rerank_profile(self.base_profile), reloaded.epoch.config_digest)


if __name__ == "__main__":
    unittest.main()
