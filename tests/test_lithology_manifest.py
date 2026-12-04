"""M2 钻孔岩芯清单持久化与乐观锁单元测试（覆盖 TRAP-26）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core_sample_index.borehole_record_clean import BoreholeRecordCleaner
from core_sample_index.core_repository import CoreCatalogStore
from core_sample_index.lithology_manifest import LithologyManifestService


def _make_sample(sample_id: str, lithology: str = "硅化花岗闪长岩", top: str = "10.0", bottom: str = "25.0"):
    cleaner = BoreholeRecordCleaner()
    summary = cleaner.clean_batch(
        [
            {
                "sample_id": sample_id,
                "borehole_id": "ZK-204",
                "top_m": top,
                "bottom_m": bottom,
                "lithology": lithology,
                "minerals": "黄铜矿,石英",
                "bulk_density": "2.75 g/cm³",
                "recovery_pct": "96.0%",
                "description": "测试钻孔岩芯记录",
                "batch_code": "B-TEST",
            }
        ]
    )
    return summary.cleaned[0]


class TestLithologyManifest(unittest.TestCase):
    """验证 SQLite WAL 持久化、乐观锁版本冲突拦截与状态流转。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "manifest_test.sqlite3"
        self.store = CoreCatalogStore(self.db_path)
        self.manifest = LithologyManifestService(self.store)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_trap26_optimistic_lock_rejects_stale_version_update(self) -> None:
        # TRAP-26: 陈旧版本号提交必须被乐观锁拒绝且不得覆盖最新岩性记录
        initial = _make_sample("CORE-LOCK-01", lithology="初始花岗岩")
        first_report = self.manifest.commit_samples([initial])
        self.assertEqual(first_report.inserted_ids, ("CORE-LOCK-01",))

        v2_sample = _make_sample("CORE-LOCK-01", lithology="复核硅化花岗岩")
        ok_update = self.manifest.commit_samples([v2_sample], expected_versions={"CORE-LOCK-01": 1})
        self.assertEqual(ok_update.updated_ids, ("CORE-LOCK-01",))
        self.assertEqual(len(ok_update.lock_conflicts), 0)

        stale_sample = _make_sample("CORE-LOCK-01", lithology="过时提交岩性")
        stale_res = self.manifest.commit_samples([stale_sample], expected_versions={"CORE-LOCK-01": 1})
        self.assertEqual(len(stale_res.updated_ids), 0)
        self.assertEqual(len(stale_res.lock_conflicts), 1)
        self.assertEqual(stale_res.lock_conflicts[0].expected_version, 1)
        self.assertEqual(stale_res.lock_conflicts[0].actual_version, 2)

        fetched = self.manifest.fetch_sample("CORE-LOCK-01")
        self.assertIsNotNone(fetched)
        assert fetched is not None
        self.assertEqual(fetched.lithology, "复核硅化花岗岩")
        self.assertEqual(fetched.row_version, 2)

    def test_trap26_missing_expected_version_blocks_blind_overwrite(self) -> None:
        # TRAP-26: 未显式携带 expected_version 时拒绝盲写覆盖已有记录
        sample = _make_sample("CORE-LOCK-02", lithology="绿泥石安山岩")
        self.manifest.commit_samples([sample])
        overwrite = _make_sample("CORE-LOCK-02", lithology="未加锁覆盖岩性")
        report = self.manifest.commit_samples([overwrite])
        self.assertEqual(len(report.updated_ids), 0)
        self.assertEqual(len(report.lock_conflicts), 1)
        self.assertEqual(report.lock_conflicts[0].expected_version, -1)

    def test_commit_insert_and_matching_version_update_increments_row_version(self) -> None:
        sample_v1 = _make_sample("CORE-VER-01", lithology="大理岩")
        self.manifest.commit_samples([sample_v1])
        sample_v2 = _make_sample("CORE-VER-01", lithology="矽卡岩化大理岩")
        report = self.manifest.commit_samples([sample_v2], expected_versions={"CORE-VER-01": 1})
        self.assertEqual(report.updated_ids, ("CORE-VER-01",))
        row = self.manifest.fetch_sample("CORE-VER-01")
        assert row is not None
        self.assertEqual(row.row_version, 2)
        self.assertEqual(row.lithology, "矽卡岩化大理岩")

    def test_nonzero_expected_version_for_absent_sample_rejected(self) -> None:
        absent = _make_sample("CORE-NEW-01")
        report = self.manifest.commit_samples([absent], expected_versions={"CORE-NEW-01": 3})
        self.assertEqual(len(report.inserted_ids), 0)
        self.assertEqual(len(report.lock_conflicts), 1)
        self.assertEqual(report.lock_conflicts[0].actual_version, 0)

    def test_sqlite_wal_journal_mode_enabled(self) -> None:
        self.assertEqual(self.store.active_journal_mode(), "wal")

    def test_mark_sample_states_transitions_and_filtering(self) -> None:
        s1 = _make_sample("CORE-ST-01", top="0.0", bottom="30.0")
        s2 = _make_sample("CORE-ST-02", top="30.0", bottom="60.0")
        self.manifest.commit_samples([s1, s2])
        changed = self.manifest.mark_sample_states(["CORE-ST-02"], "retracted")
        self.assertEqual(changed, 1)
        active_rows = self.manifest.list_samples(state="active")
        retracted_rows = self.manifest.list_samples(state="retracted")
        self.assertEqual([r.sample_id for r in active_rows], ["CORE-ST-01"])
        self.assertEqual([r.sample_id for r in retracted_rows], ["CORE-ST-02"])
        self.assertEqual(retracted_rows[0].row_version, 2)


if __name__ == "__main__":
    unittest.main()
