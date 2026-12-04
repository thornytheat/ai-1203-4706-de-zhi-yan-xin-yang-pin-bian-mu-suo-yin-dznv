"""M4 勘误撤回与世代原子回滚控制单元测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core_sample_index.borehole_record_clean import BoreholeRecordCleaner
from core_sample_index.core_repository import CoreCatalogStore
from core_sample_index.errata_revert_ctl import ErrataRevertCommand, ErrataRevertController
from core_sample_index.incremental_postings import IncrementalPostingsBuilder
from core_sample_index.lithology_manifest import LithologyManifestService

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestErrataRevertCtl(unittest.TestCase):
    """验证勘误撤回、世代单调递增回滚与缓存失效一致性。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = CoreCatalogStore(Path(self._tmp.name) / "revert_test.sqlite3")
        self.manifest = LithologyManifestService(self.store)
        self.postings = IncrementalPostingsBuilder(self.store, self.manifest, segment_size=3)
        self.revert_ctl = ErrataRevertController(self.store, self.manifest, self.postings)
        self.profile = {
            "temperature": 1.25,
            "lithology_weight": 2.4,
            "mineral_weight": 3.1,
            "enable_bigram_terms": True,
        }
        cleaner = BoreholeRecordCleaner()
        base_clean = cleaner.clean_batch(cleaner.read_tsv_records(SAMPLE_DIR / "zk204_core_baseline.tsv"))
        self.manifest.commit_samples(base_clean.cleaned)
        self.ep1 = self.postings.build_and_publish_epoch(self.profile, summary_note="baseline")

        delta_clean = cleaner.clean_batch(cleaner.read_tsv_records(SAMPLE_DIR / "zk204_delta_batch.tsv"))
        self.manifest.commit_samples(delta_clean.cleaned)
        self.ep2 = self.postings.build_and_publish_epoch(self.profile, summary_note="delta")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_revert_restores_target_epoch_and_monotonically_increments_epoch(self) -> None:
        cmd = ErrataRevertCommand(
            errata_id="ERR-2026-0418",
            engineer="geologist_chen",
            reason="岩芯箱号登记串行，撤回 B-2026-02 异常记录",
            retracted_sample_ids=("CORE-ZK204-006",),
            target_epoch=self.ep1.epoch.epoch_id,
        )
        receipt = self.revert_ctl.execute_revert(cmd, profile=self.profile)
        self.assertEqual(receipt.log.before_epoch, 2)
        self.assertEqual(receipt.log.target_epoch, 1)
        self.assertEqual(receipt.log.after_epoch, 3)
        self.assertGreater(receipt.log.after_epoch, receipt.log.before_epoch)
        self.assertEqual(set(receipt.restored_sample_ids), set(self.ep1.epoch.sample_ids))

    def test_retracted_sample_marked_and_hidden_after_revert(self) -> None:
        cmd = ErrataRevertCommand(
            errata_id="ERR-2026-0419",
            engineer="geologist_li",
            reason="样品编号重复撤回",
            retracted_sample_ids=("CORE-ZK204-006",),
            target_epoch=self.ep1.epoch.epoch_id,
        )
        receipt = self.revert_ctl.execute_revert(cmd, profile=self.profile)
        self.assertEqual(receipt.retracted_row_count, 1)
        row = self.manifest.fetch_sample("CORE-ZK204-006")
        assert row is not None
        self.assertEqual(row.state, "retracted")

        live_index = self.postings.acquire_index(self.profile)
        self.assertNotIn("CORE-ZK204-006", live_index.samples_by_id)
        self.assertIn("CORE-ZK204-006", live_index.epoch.tombstones)

    def test_revert_evicts_memory_cache_preventing_stale_serving(self) -> None:
        # TRAP-54: 勘误回滚必须主动淘汰旧世代内存倒排缓存，防止返回陈旧数据
        self.postings.acquire_index(self.profile)
        cmd = ErrataRevertCommand(
            errata_id="ERR-CACHE-01",
            engineer="geologist_chen",
            reason="测试回滚清缓存",
            retracted_sample_ids=("CORE-ZK204-006",),
            target_epoch=self.ep1.epoch.epoch_id,
        )
        receipt = self.revert_ctl.execute_revert(cmd, profile=self.profile)
        self.assertGreaterEqual(receipt.evicted_cache_count, 1)
        reloaded = self.postings.acquire_index(self.profile)
        self.assertEqual(reloaded.epoch.epoch_id, receipt.log.after_epoch)

    def test_revert_rejects_missing_target_or_future_epoch(self) -> None:
        bad_cmd = ErrataRevertCommand(
            errata_id="ERR-BAD-EP",
            engineer="geologist_chen",
            reason="目标世代不存在",
            retracted_sample_ids=("CORE-ZK204-006",),
            target_epoch=999,
        )
        with self.assertRaises(ValueError) as ctx:
            self.revert_ctl.execute_revert(bad_cmd, profile=self.profile)
        self.assertIn("TARGET_EPOCH_NOT_FOUND", str(ctx.exception))

    def test_revert_rejects_empty_errata_fields(self) -> None:
        empty_id_cmd = ErrataRevertCommand(
            errata_id="",
            engineer="geologist_chen",
            reason="缺少单号",
            retracted_sample_ids=("CORE-ZK204-006",),
            target_epoch=1,
        )
        with self.assertRaises(ValueError):
            self.revert_ctl.execute_revert(empty_id_cmd, profile=self.profile)

        empty_ids_cmd = ErrataRevertCommand(
            errata_id="ERR-EMPTY-IDS",
            engineer="geologist_chen",
            reason="缺少样品列表",
            retracted_sample_ids=(),
            target_epoch=1,
        )
        with self.assertRaises(ValueError):
            self.revert_ctl.execute_revert(empty_ids_cmd, profile=self.profile)

    def test_audit_epoch_monotonicity_across_multiple_reverts(self) -> None:
        cmd1 = ErrataRevertCommand(
            errata_id="ERR-M-01",
            engineer="geologist_chen",
            reason="首次回退",
            retracted_sample_ids=("CORE-ZK204-006",),
            target_epoch=1,
        )
        rec1 = self.revert_ctl.execute_revert(cmd1, profile=self.profile)
        cmd2 = ErrataRevertCommand(
            errata_id="ERR-M-02",
            engineer="geologist_chen",
            reason="二次勘误撤回 ZK309-001",
            retracted_sample_ids=("CORE-ZK309-001",),
            target_epoch=rec1.log.after_epoch,
        )
        rec2 = self.revert_ctl.execute_revert(cmd2, profile=self.profile)
        self.assertEqual(rec2.log.after_epoch, rec1.log.after_epoch + 1)
        self.assertEqual(self.revert_ctl.current_revert_seq(), 2)
        self.assertTrue(self.revert_ctl.audit_epoch_monotonicity())


if __name__ == "__main__":
    unittest.main()
