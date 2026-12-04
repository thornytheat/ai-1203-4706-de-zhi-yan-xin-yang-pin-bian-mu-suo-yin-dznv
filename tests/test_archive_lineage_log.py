"""M7 岩芯谱系日志与原子 JSON 快照单元测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from core_sample_index.archive_lineage_log import ArchiveLineageService, compute_payload_sha256
from core_sample_index.core_repository import CoreCatalogStore
from core_sample_index.errata_revert_ctl import ErrataRevertLog, ErrataRevertReceipt
from core_sample_index.mineral_rerank_eval import RerankedCoreItem, RerankedCoreResult


def _sample_reranked(epoch_id: int = 2, cfg: str = "abcd1234ef567890") -> RerankedCoreResult:
    item = RerankedCoreItem(
        rank=1,
        sample_id="CORE-ZK204-003",
        borehole_id="ZK-204",
        top_m=120.0,
        bottom_m=215.0,
        lithology="硅化蚀变花岗闪长岩",
        minerals=("黄铜矿", "辉钼矿", "石英"),
        bulk_density=2.79,
        recovery_pct=98.8,
        overlap_m=95.0,
        overlap_ratio=1.0,
        raw_logit=9.82,
        confidence=0.91,
        mineral_hits=("黄铜矿",),
        matched_terms=("黄铜", "石英"),
    )
    return RerankedCoreResult(
        query_id="Q-AUDIT-1",
        epoch_id=epoch_id,
        config_digest=cfg,
        status="OK",
        empty_reason="",
        log_normalizer=8.12,
        items=(item,),
    )


class TestArchiveLineageLog(unittest.TestCase):
    """验证谱系日志落库、原子 JSON 快照写入与篡改校验。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = CoreCatalogStore(Path(self._tmp.name) / "lineage_test.sqlite3")
        self.archive_dir = Path(self._tmp.name) / "snapshots"
        self.lineage = ArchiveLineageService(self.store, self.archive_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_record_search_event_writes_atomic_json_snapshot(self) -> None:
        entry = self.lineage.record_search_event(
            reranked=_sample_reranked(epoch_id=2),
            revert_seq=0,
            query_summary="q=黄铜矿 bh=ZK-204 win=[100,250)",
        )
        snap_path = Path(entry.snapshot_file)
        self.assertTrue(snap_path.is_file())
        part_files = list(self.archive_dir.glob("*.part"))
        self.assertEqual(len(part_files), 0)
        report = self.lineage.verify_snapshot_integrity(entry.event_id)
        self.assertTrue(report.ok)
        self.assertEqual(report.expected_sha256, entry.payload_sha256)

    def test_record_revert_event_binds_epoch_revert_seq_and_config_digest(self) -> None:
        log = ErrataRevertLog(
            revert_seq=1,
            errata_id="ERR-2026-0418",
            engineer="geologist_chen",
            reason="岩芯箱号登记串行",
            retracted_sample_ids=("CORE-ZK204-006",),
            before_epoch=2,
            target_epoch=1,
            after_epoch=3,
            created_at="2026-12-03T00:00:00+00:00",
        )
        receipt = ErrataRevertReceipt(
            log=log,
            restored_sample_ids=("CORE-ZK204-001", "CORE-ZK204-002"),
            evicted_cache_count=1,
            retracted_row_count=1,
        )
        entry = self.lineage.record_revert_event(receipt=receipt, config_digest="digest_v3")
        self.assertEqual(entry.event_kind, "REVERT")
        self.assertEqual(entry.epoch_id, 3)
        self.assertEqual(entry.revert_seq, 1)
        self.assertEqual(entry.config_digest, "digest_v3")
        self.assertTrue(self.lineage.verify_snapshot_integrity(entry.event_id).ok)

    def test_verify_snapshot_integrity_detects_tampering(self) -> None:
        entry = self.lineage.record_search_event(_sample_reranked(epoch_id=1), 0, "q=石英")
        snap_path = Path(entry.snapshot_file)
        doc = json.loads(snap_path.read_text(encoding="utf-8"))
        doc["payload"]["query_summary"] = "tampered_summary"
        snap_path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

        report = self.lineage.verify_snapshot_integrity(entry.event_id)
        self.assertFalse(report.ok)
        self.assertFalse(report.digest_matches)
        self.assertNotEqual(report.actual_sha256, report.expected_sha256)

    def test_verify_snapshot_integrity_handles_missing_file_and_unknown_event(self) -> None:
        missing_event = self.lineage.verify_snapshot_integrity("nonexistent-event")
        self.assertFalse(missing_event.ok)
        self.assertEqual(missing_event.detail, "EVENT_NOT_FOUND_IN_DB")

        entry = self.lineage.record_search_event(_sample_reranked(epoch_id=1), 0, "q=绿泥石")
        Path(entry.snapshot_file).unlink()
        missing_file = self.lineage.verify_snapshot_integrity(entry.event_id)
        self.assertFalse(missing_file.ok)
        self.assertEqual(missing_file.detail, "SNAPSHOT_FILE_MISSING")

    def test_list_events_filters_by_kind_and_epoch(self) -> None:
        self.lineage.record_epoch_publish_event(1, 0, "cfg1", "baseline", 6, {"batch": "B1"})
        self.lineage.record_search_event(_sample_reranked(epoch_id=1, cfg="cfg1"), 0, "q1")
        self.lineage.record_search_event(_sample_reranked(epoch_id=2, cfg="cfg2"), 0, "q2")

        ep1_events = self.lineage.list_events(epoch_id=1)
        self.assertEqual(len(ep1_events), 2)
        search_events = self.lineage.list_events(event_kind="SEARCH")
        self.assertEqual(len(search_events), 2)

    def test_build_lineage_ledger_summarizes_counts_and_verification(self) -> None:
        e1 = self.lineage.record_epoch_publish_event(1, 0, "cfg1", "baseline", 6, {"batch": "B1"})
        e2 = self.lineage.record_search_event(_sample_reranked(epoch_id=1, cfg="cfg1"), 0, "q1")
        self.assertEqual(compute_payload_sha256(e1.payload), e1.payload_sha256)
        self.assertEqual(compute_payload_sha256(e2.payload), e2.payload_sha256)

        ledger = self.lineage.build_lineage_ledger()
        self.assertEqual(ledger.total_events, 2)
        self.assertEqual(ledger.publish_events, 1)
        self.assertEqual(ledger.search_events, 1)
        self.assertEqual(ledger.verified_snapshots, 2)
        self.assertEqual(ledger.corrupted_snapshots, 0)


if __name__ == "__main__":
    unittest.main()
