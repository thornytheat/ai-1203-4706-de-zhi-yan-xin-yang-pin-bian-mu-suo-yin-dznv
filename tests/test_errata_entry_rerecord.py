"""M8 勘误入口：联合提交、超时幂等、世代快照、同号补测追溯与复录绑定测试。

覆盖需求：
- 增量入库与勘误同时提交，撤回生效后常规发版也查不出已撤样品；
- 同一勘误单超时重试不新增世代/撤回记录，仍返回首次结果；
- 回退/回查旧世代时岩性与孔深按当时记录呈现；
- 同号补测件沿原号可追到来件，当前检索分清旧样与新证据；
- 勘误入口依据补测材料裁定是否复录，并绑定原号到复录记录。
"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from core_sample_index.borehole_record_clean import BoreholeRecordCleaner, CleanedCoreSample
from core_sample_index.catalog_orchestrator import CoreCatalogOrchestrator
from core_sample_index.console_app import run_entrypoint
from core_sample_index.core_repository import CoreCatalogStore
from core_sample_index.depth_interval_search import DepthIntervalQuery
from core_sample_index.errata_entry import (
    DECISION_RERECORD,
    DECISION_UPHOLD_WITHDRAWAL,
    ErrataAdjudication,
    ErrataEntrySubmission,
    SupplementalMaterial,
    normalize_decision,
)
from core_sample_index.errata_entry_ctl import ErrataEntryController
from core_sample_index.errata_revert_ctl import ErrataRevertCommand
from core_sample_index.errata_rerecord_ctl import ErrataRerecordController
from core_sample_index.http_service import CoreIndexHTTPServer
from core_sample_index.incremental_postings import IncrementalPostingsBuilder
from core_sample_index.lithology_manifest import LithologyManifestService
from core_sample_index.supplementary_retest import SupplementaryRetestService

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIR = PROJECT_ROOT / "sample_data"
CONFIG_DIR = PROJECT_ROOT / "configs"

ORIGINAL_006_LITHOLOGY = "角砾状含铜石英脉"


def _load_json(name: str):
    return json.loads((SAMPLE_DIR / name).read_text(encoding="utf-8"))


def _focused_query(query_id: str = "T-Q", top: float = 460.0, bottom: float = 600.0) -> DepthIntervalQuery:
    return DepthIntervalQuery(
        query_id=query_id,
        query_text="黄铜矿 斑铜矿 石英脉",
        borehole_id="ZK-204",
        top_m=top,
        bottom_m=bottom,
        top_k=10,
    )


class TestErrataEntryRerecord(unittest.TestCase):
    """编排层全链路：联合提交 → 幂等重试 → 补测 → 追溯 → 裁定复录 → 检索核对。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "errata_m8.sqlite3"
        self.archive_dir = Path(self._tmp.name) / "lineage_snaps"
        self.orch = CoreCatalogOrchestrator(
            db_file=self.db_path,
            archive_dir=self.archive_dir,
            stratigraphy_cfg_path=CONFIG_DIR / "stratigraphy_rules.json",
            rerank_cfg_path=CONFIG_DIR / "rerank_profile.json",
        )
        self.orch.ingest_tsv(SAMPLE_DIR / "zk204_core_baseline.tsv", summary_note="baseline")
        self.orch.ingest_tsv(SAMPLE_DIR / "zk204_delta_batch.tsv", summary_note="delta")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _combined_submission_body(self, errata_id: str = "ERR-2026-0418") -> dict:
        body = _load_json("errata_entry_submission.json")
        body["errata_id"] = errata_id
        tsv_rows = self.orch.cleaner.read_tsv_records(SAMPLE_DIR / "zk204_errata_incremental.tsv")
        body["records"] = tsv_rows
        return body

    def _search_ids(self, query: DepthIntervalQuery | None = None) -> list[str]:
        result = self.orch.search_single(query or _focused_query(), record_lineage=False)
        return [item["sample_id"] for item in result["reranked"]["items"]]

    def test_combined_submission_commits_incremental_and_withdrawal_in_one_epoch(self) -> None:
        body = self._combined_submission_body()
        out = self.orch.submit_errata_entry(body)

        self.assertFalse(out["idempotent_replay"])
        self.assertEqual(out["cleaning"]["cleaned_count"], 1)
        self.assertEqual(out["commit"]["inserted_ids"], ["CORE-ZK204-007"])
        log = out["receipt"]["log"]
        self.assertEqual(log["errata_id"], "ERR-2026-0418")
        self.assertEqual(log["before_epoch"], 2)
        self.assertEqual(log["target_epoch"], 1)
        self.assertEqual(log["after_epoch"], 3)
        self.assertGreater(log["after_epoch"], log["before_epoch"])

        epoch_ids = out["epoch"]["sample_ids"]
        self.assertIn("CORE-ZK204-007", epoch_ids)
        self.assertIn("CORE-ZK204-003", epoch_ids)
        self.assertNotIn("CORE-ZK204-006", epoch_ids)

        # 孔深检索在撤回生效后查不到已撤样品，但同批增量样品可查
        ids = self._search_ids()
        self.assertNotIn("CORE-ZK204-006", ids)
        live_index = self.orch.postings.acquire_index(self.orch.rerank_profile)
        self.assertNotIn("CORE-ZK204-006", live_index.samples_by_id)
        self.assertIn("CORE-ZK204-007", live_index.samples_by_id)
        row_006 = self.orch.manifest.fetch_sample("CORE-ZK204-006")
        self.assertIsNotNone(row_006)
        self.assertEqual(row_006.state, "retracted")

        counts = {
            name: int(
                self.orch.store.query_single(f"SELECT COUNT(*) AS c FROM {table}")["c"]
            )
            for name, table in (
                ("reverts", "errata_reverts"),
                ("cases", "errata_cases"),
                ("epochs", "posting_epochs"),
            )
        }
        self.assertEqual(counts["reverts"], 1)
        self.assertEqual(counts["cases"], 1)
        self.assertEqual(counts["epochs"], 3)

    def test_same_errata_retry_returns_first_result_without_new_records(self) -> None:
        body = self._combined_submission_body("ERR-IDEM-01")
        first = self.orch.submit_errata_entry(body)
        second = self.orch.submit_errata_entry(dict(body))

        self.assertFalse(first["idempotent_replay"])
        self.assertTrue(second["idempotent_replay"])
        self.assertEqual(second["receipt"], first["receipt"])
        self.assertEqual(
            second["receipt"]["log"]["revert_seq"],
            first["receipt"]["log"]["revert_seq"],
        )
        self.assertEqual(
            second["receipt"]["log"]["after_epoch"],
            first["receipt"]["log"]["after_epoch"],
        )
        self.assertEqual(
            self.orch.store.query_single(
                "SELECT COUNT(*) AS c FROM errata_reverts WHERE errata_id = ?",
                ("ERR-IDEM-01",),
            )["c"],
            1,
        )
        self.assertEqual(
            self.orch.store.query_single("SELECT COUNT(*) AS c FROM errata_cases")["c"],
            1,
        )
        self.assertEqual(
            self.orch.store.query_single("SELECT COUNT(*) AS c FROM posting_epochs")["c"],
            3,
        )

    def test_conflicting_retry_rejected_and_invalid_errata_ingests_nothing(self) -> None:
        body = self._combined_submission_body("ERR-CONFLICT-01")
        self.orch.submit_errata_entry(body)
        changed = dict(body)
        changed["reason"] = "同一单号但内容不同的重试"
        with self.assertRaises(ValueError) as ctx:
            self.orch.submit_errata_entry(changed)
        self.assertIn("ERRATA_SUBMISSION_IDEMPOTENCY_CONFLICT", str(ctx.exception))

        bad_body = {
            "errata_id": "ERR-BAD-TARGET",
            "engineer": "geologist_chen",
            "reason": "目标世代不存在，必须在入库前拒绝",
            "retracted_sample_ids": ["CORE-ZK204-006"],
            "target_epoch": 999,
            "records": [
                {
                    "sample_id": "CORE-BAD-INGEST-1",
                    "borehole_id": "ZK-204",
                    "top_m": 1.0,
                    "bottom_m": 2.0,
                    "lithology": "不应入库的岩性",
                    "minerals": "石英",
                    "bulk_density": 2.6,
                    "recovery_pct": 95.0,
                    "description": "预检失败不得写入",
                    "batch_code": "B-BAD",
                }
            ],
        }
        with self.assertRaises(ValueError) as ctx2:
            self.orch.submit_errata_entry(bad_body)
        self.assertIn("TARGET_EPOCH_NOT_FOUND", str(ctx2.exception))
        self.assertIsNone(self.orch.manifest.fetch_sample("CORE-BAD-INGEST-1"))
        self.assertEqual(
            self.orch.store.query_single(
                "SELECT COUNT(*) AS c FROM errata_cases WHERE errata_id = 'ERR-BAD-TARGET'"
            )["c"],
            0,
        )

    def test_supplement_arrival_retry_is_idempotent(self) -> None:
        material = [
            {
                "material_id": "SUP-RETRY-01",
                "original_sample_id": "CORE-ZK204-006",
                "errata_id": "ERR-2026-0418",
                "borehole_id": "ZK-204",
                "top_m": 468.5,
                "bottom_m": 590.0,
                "lithology": "角砾状含铜石英脉",
                "minerals": "黄铜矿,石英",
                "assay_summary": "补测件重试",
                "catalog_sample_id": "SUP-RETRY-E1",
            }
        ]
        first = self.orch.receive_supplement_materials(material)
        second = self.orch.receive_supplement_materials(material)
        self.assertFalse(first["idempotent_replay"])
        self.assertTrue(second["idempotent_replay"])
        self.assertEqual(
            self.orch.store.query_single(
                "SELECT COUNT(*) AS c FROM supplemental_materials WHERE material_id = 'SUP-RETRY-01'"
            )["c"],
            1,
        )

    def test_regular_release_after_withdrawal_still_cannot_serve_retracted(self) -> None:
        self.orch.submit_errata_entry(self._combined_submission_body("ERR-REG-01"))

        # 常规增量发版（不经勘误入口）
        regular = self.orch.ingest_records(
            [
                {
                    "sample_id": "CORE-REG-01",
                    "borehole_id": "ZK-204",
                    "top_m": "642.0 m",
                    "bottom_m": "680.0 m",
                    "lithology": "安山岩",
                    "minerals": "斜长石,绿泥石",
                    "bulk_density": "2.70",
                    "recovery_pct": "94.0%",
                    "description": "常规发版新增样品",
                    "batch_code": "B-REG",
                }
            ],
            summary_note="regular_release",
        )
        self.assertEqual(regular["epoch"]["epoch_id"], 4)
        ids = self._search_ids()
        self.assertNotIn("CORE-ZK204-006", ids)

        # 再触发一次纯发布（无增量），Tombstone 累积仍屏蔽已撤样品
        self.orch.postings.build_and_publish_epoch(
            self.orch.rerank_profile, summary_note="manual_regular_release"
        )
        live = self.orch.postings.acquire_index(self.orch.rerank_profile)
        self.assertNotIn("CORE-ZK204-006", live.samples_by_id)
        self.assertIn("CORE-ZK204-006", live.epoch.tombstones)
        self.assertIn("CORE-REG-01", live.samples_by_id)

    def test_orchestrator_revert_retry_is_idempotent_and_keeps_single_revert_lineage(self) -> None:
        cmd = ErrataRevertCommand(
            errata_id="ERR-ORCH-IDEM",
            engineer="geologist_chen",
            reason="编排层重试幂等",
            retracted_sample_ids=("CORE-ZK204-006",),
            target_epoch=1,
        )
        first = self.orch.revert_errata(cmd)
        second = self.orch.revert_errata(cmd)

        self.assertFalse(first["idempotent_replay"])
        self.assertTrue(second["idempotent_replay"])
        self.assertEqual(second["receipt"]["log"]["revert_seq"], first["receipt"]["log"]["revert_seq"])
        self.assertEqual(second["lineage_event_id"], first["lineage_event_id"])

        revert_events = [
            e
            for e in self.orch.lineage.list_events(event_kind="REVERT", limit=100)
            if (e.payload or {}).get("log", {}).get("errata_id") == "ERR-ORCH-IDEM"
        ]
        self.assertEqual(len(revert_events), 1)
        self.assertEqual(
            self.orch.store.query_single(
                "SELECT COUNT(*) AS c FROM errata_reverts WHERE errata_id = ?",
                ("ERR-ORCH-IDEM",),
            )["c"],
            1,
        )
        self.assertEqual(
            self.orch.store.query_single("SELECT COUNT(*) AS c FROM posting_epochs")["c"],
            3,
        )

    def test_historical_epochs_render_as_of_records_and_rollback_restores_values(self) -> None:
        row_003 = self.orch.manifest.fetch_sample("CORE-ZK204-003")
        assert row_003 is not None
        mutated = CleanedCoreSample(
            sample_id="CORE-ZK204-003",
            borehole_id=row_003.borehole_id,
            top_m=120.5,
            bottom_m=215.0,
            lithology="被后续提交改写的岩性",
            minerals=row_003.minerals,
            bulk_density=row_003.bulk_density,
            recovery_pct=row_003.recovery_pct,
            description=row_003.description,
            batch_code=row_003.batch_code,
            anchors=(),
        )
        report = self.orch.manifest.commit_samples(
            [mutated], expected_versions={"CORE-ZK204-003": row_003.row_version}
        )
        self.assertEqual(report.updated_ids, ("CORE-ZK204-003",))

        # 回查旧世代：岩性与孔深必须按当时冻结记录呈现
        ep1 = self.orch.postings.acquire_index(self.orch.rerank_profile, epoch_id=1)
        self.assertEqual(ep1.samples_by_id["CORE-ZK204-003"]["lithology"], "硅化蚀变花岗闪长岩")
        self.assertEqual(ep1.samples_by_id["CORE-ZK204-003"]["top_m"], 120.0)
        self.assertEqual(ep1.samples_by_id["CORE-ZK204-003"]["bottom_m"], 215.0)
        ep2 = self.orch.postings.acquire_index(self.orch.rerank_profile, epoch_id=2)
        self.assertEqual(ep2.samples_by_id["CORE-ZK204-003"]["lithology"], "硅化蚀变花岗闪长岩")

        # 勘误回退到世代 1：字段按目标世代快照还原
        self.orch.submit_errata_entry(self._combined_submission_body("ERR-SNAP-01"))
        restored = self.orch.manifest.fetch_sample("CORE-ZK204-003")
        assert restored is not None
        self.assertEqual(restored.lithology, "硅化蚀变花岗闪长岩")
        self.assertEqual(restored.top_m, 120.0)
        self.assertEqual(restored.bottom_m, 215.0)

        after_epoch_id = self.orch.postings.get_live_epoch().epoch_id
        old_view = self.orch.search_single(
            DepthIntervalQuery(
                "SNAP-Q", "花岗闪长岩 黄铜矿", borehole_id="ZK-204",
                top_m=120.0, bottom_m=215.0, top_k=5,
            ),
            epoch_id=after_epoch_id,
            record_lineage=False,
        )
        hit_003 = next(item for item in old_view["reranked"]["items"] if item["sample_id"] == "CORE-ZK204-003")
        self.assertEqual(hit_003["lithology"], "硅化蚀变花岗闪长岩")

        snapshot_count = self.orch.store.query_single(
            "SELECT COUNT(*) AS c FROM sample_epoch_snapshots WHERE epoch_id = 1"
        )["c"]
        self.assertEqual(int(snapshot_count), 6)

    def test_full_arc_supplement_trace_adjudicate_rerecord_binding_and_search_tags(self) -> None:
        self.orch.submit_errata_entry(self._combined_submission_body("ERR-2026-0418"))
        self.assertNotIn("CORE-ZK204-006", self._search_ids())

        materials = _load_json("supplemental_materials.json")
        arrival = self.orch.receive_supplement_materials(materials)
        self.assertEqual(len(arrival["received"]), 2)
        self.assertEqual(arrival["epoch"]["epoch_id"], 4)
        evidence_ids = {item["catalog_sample_id"] for item in arrival["received"]}
        self.assertEqual(
            evidence_ids, {"SUP-ZK204-006-E1", "SUP-ZK204-006-E2"}
        )

        # 沿原号追溯：旧样状态、旧世代当时记录、来件链条齐备
        trace = self.orch.trace_original_number("CORE-ZK204-006")
        self.assertTrue(trace["trace_ok"])
        self.assertEqual(trace["original_record"]["state"], "retracted")
        self.assertEqual(len(trace["supplemental_materials"]), 2)
        ep2_history = next(item for item in trace["epoch_history"] if item["epoch_id"] == 2)
        self.assertEqual(ep2_history["record_at_epoch"]["lithology"], ORIGINAL_006_LITHOLOGY)
        self.assertEqual(ep2_history["record_at_epoch"]["top_m"], 468.5)
        self.assertEqual(ep2_history["record_at_epoch"]["bottom_m"], 590.0)
        stages = [event["stage"] for event in trace["chain"]]
        self.assertIn("ERRATA_WITHDRAWAL", stages)
        self.assertIn("SUPPLEMENTAL_MATERIAL_ARRIVAL", stages)

        # 当前检索分清旧样与新证据
        after_arrival = self.orch.search_single(_focused_query("ARC-Q1"), record_lineage=False)
        items_by_id = {item["sample_id"]: item for item in after_arrival["reranked"]["items"]}
        self.assertNotIn("CORE-ZK204-006", items_by_id)
        self.assertIn("SUP-ZK204-006-E1", items_by_id)
        self.assertEqual(items_by_id["SUP-ZK204-006-E1"]["record_role"], "supplementary_evidence")
        self.assertEqual(items_by_id["SUP-ZK204-006-E1"]["original_sample_id"], "CORE-ZK204-006")
        self.assertEqual(
            items_by_id["SUP-ZK204-006-E1"]["lineage"]["test_report_no"],
            "LAB-RET-2026-0502-017",
        )

        # 无补测依据不得裁定复录
        with self.assertRaises(ValueError) as ctx:
            self.orch.adjudicate_errata(
                {
                    "errata_id": "ERR-2026-0418",
                    "original_sample_id": "CORE-ZK204-005",
                    "decision": "RERECORD",
                }
            )
        self.assertIn("RERECORD_REQUIRES_SUPPLEMENTAL_BASIS", str(ctx.exception))

        decision_doc = _load_json("errata_adjudication_rerecord.json")
        decision = self.orch.adjudicate_errata(decision_doc)
        self.assertEqual(decision["decision"], DECISION_RERECORD)
        self.assertEqual(decision["rerecorded_sample_id"], "CORE-ZK204-006-R1")
        self.assertTrue(decision["binding"]["is_current"])
        self.assertEqual(decision["binding"]["original_sample_id"], "CORE-ZK204-006")
        self.assertEqual(decision["binding"]["record_sample_id"], "CORE-ZK204-006-R1")
        self.assertEqual(
            set(decision["binding"]["basis_material_ids"]),
            {"SUP-ZK204-006-20260502-01", "SUP-ZK204-006-20260502-02"},
        )

        # 裁定重试幂等：不产生第二份裁定或第二条当前绑定
        decision_retry = self.orch.adjudicate_errata(dict(decision_doc))
        self.assertTrue(decision_retry["idempotent_replay"])
        self.assertEqual(decision_retry["rerecorded_sample_id"], "CORE-ZK204-006-R1")
        self.assertEqual(
            self.orch.store.query_single("SELECT COUNT(*) AS c FROM errata_decisions")["c"],
            1,
        )
        binding_count = self.orch.store.query_single(
            "SELECT COUNT(*) AS c FROM sample_number_bindings WHERE original_sample_id = ?",
            ("CORE-ZK204-006",),
        )["c"]
        self.assertEqual(int(binding_count), 1)

        # 复录后孔深检索能查到可用样品，且原号关联到 R1；旧样仍不可见
        final = self.orch.search_single(_focused_query("ARC-Q2"), record_lineage=False)
        final_by_id = {item["sample_id"]: item for item in final["reranked"]["items"]}
        self.assertNotIn("CORE-ZK204-006", final_by_id)
        self.assertIn("CORE-ZK204-006-R1", final_by_id)
        r1_hit = final_by_id["CORE-ZK204-006-R1"]
        self.assertEqual(r1_hit["record_role"], "rerecorded")
        self.assertEqual(r1_hit["original_sample_id"], "CORE-ZK204-006")
        self.assertEqual(r1_hit["top_m"], 468.5)
        self.assertEqual(r1_hit["bottom_m"], 590.0)
        self.assertIn("黄铜矿", r1_hit["minerals"])

        r1_row = self.orch.manifest.fetch_sample("CORE-ZK204-006-R1")
        self.assertIsNotNone(r1_row)
        self.assertEqual(r1_row.state, "active")
        self.assertEqual(r1_row.lithology, "角砾状含铜石英脉（同号补测复核）")

        trace_after = self.orch.trace_original_number("CORE-ZK204-006")
        self.assertEqual(
            trace_after["current_binding"]["record_sample_id"], "CORE-ZK204-006-R1"
        )
        stage_names = [event["stage"] for event in trace_after["chain"]]
        self.assertIn("ERRATA_ADJUDICATION", stage_names)
        self.assertIn("ORIGINAL_NUMBER_BINDING", stage_names)

        ledger = self.orch.lineage.build_lineage_ledger()
        self.assertEqual(ledger.corrupted_snapshots, 0)
        self.assertEqual(ledger.verified_snapshots, ledger.total_events)

    def test_uphold_decision_from_plain_revert_keeps_original_withdrawn(self) -> None:
        # 先经 M4 常规撤回（未走勘误入口联合提交），勘误入口仍可补登记案件并裁定
        cmd = ErrataRevertCommand(
            errata_id="ERR-UPHOLD-01",
            engineer="geologist_li",
            reason="补测材料不足以复录",
            retracted_sample_ids=("CORE-ZK204-006",),
            target_epoch=1,
        )
        self.orch.revert_errata(cmd)

        arrival = self.orch.receive_supplement_materials(
            [
                {
                    "material_id": "SUP-UPHOLD-01",
                    "original_sample_id": "CORE-ZK204-006",
                    "errata_id": "ERR-UPHOLD-01",
                    "borehole_id": "ZK-204",
                    "top_m": 468.5,
                    "bottom_m": 590.0,
                    "lithology": "角砾状含铜石英脉",
                    "minerals": "黄铜矿,石英",
                    "assay_summary": "来件残缺，复检无法确认",
                    "test_report_no": "LAB-RET-X",
                    "catalog_sample_id": "SUP-UPHOLD-E1",
                }
            ]
        )
        self.assertEqual(len(arrival["received"]), 1)

        decision = self.orch.adjudicate_errata(
            {
                "errata_id": "ERR-UPHOLD-01",
                "original_sample_id": "CORE-ZK204-006",
                "decision": "UPHOLD_WITHDRAWAL",
                "adjudicator": "geologist_li",
                "reason": "补测材料不完整，维持撤回",
                "basis_material_ids": ["SUP-UPHOLD-01"],
            }
        )
        self.assertEqual(decision["decision"], DECISION_UPHOLD_WITHDRAWAL)
        self.assertIsNone(decision["rerecorded_sample_id"])
        self.assertIsNone(decision["binding"])
        self.assertEqual(decision["case"]["status"], "UPHELD_WITHDRAWAL")

        retry = self.orch.adjudicate_errata(
            {
                "errata_id": "ERR-UPHOLD-01",
                "original_sample_id": "CORE-ZK204-006",
                "decision": "维持撤回",
                "adjudicator": "geologist_li",
                "reason": "补测材料不完整，维持撤回",
                "basis_material_ids": ["SUP-UPHOLD-01"],
            }
        )
        self.assertTrue(retry["idempotent_replay"])

        ids = self._search_ids()
        self.assertNotIn("CORE-ZK204-006", ids)
        trace = self.orch.trace_original_number("CORE-ZK204-006")
        self.assertIsNone(trace["current_binding"])
        self.assertFalse(any(b["is_current"] for b in trace["bindings"]))


class TestErrataEntryHttpAndCli(unittest.TestCase):
    """HTTP 路由与 CLI 入口的端到端验证。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "errata_m8_http.sqlite3"
        self.archive_dir = Path(self._tmp.name) / "snaps"
        self.orch = CoreCatalogOrchestrator(
            db_file=self.db_path,
            archive_dir=self.archive_dir,
            stratigraphy_cfg_path=CONFIG_DIR / "stratigraphy_rules.json",
            rerank_cfg_path=CONFIG_DIR / "rerank_profile.json",
        )
        self.orch.ingest_tsv(SAMPLE_DIR / "zk204_core_baseline.tsv")
        self.orch.ingest_tsv(SAMPLE_DIR / "zk204_delta_batch.tsv")
        self.server = CoreIndexHTTPServer(("127.0.0.1", 0), self.orch)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self._tmp.cleanup()

    def _post(self, path: str, payload: dict) -> dict:
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _get(self, path: str) -> dict:
        with urllib.request.urlopen(f"{self.base_url}{path}", timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def test_http_errata_entry_routes_full_workflow(self) -> None:
        routes = self._get("/routes")
        paths = {item["path"] for item in routes["routes"]}
        for expected in (
            "/api/errata/submit",
            "/api/errata/supplements",
            "/api/errata/adjudicate",
            "/api/errata/cases",
            "/api/errata/trace",
        ):
            self.assertIn(expected, paths)

        submit_body = {
            "errata_id": "ERR-HTTP-M8",
            "engineer": "geologist_chen",
            "reason": "HTTP 勘误入口联合提交",
            "retracted_sample_ids": ["CORE-ZK204-006"],
            "target_epoch": 1,
            "records": [
                {
                    "sample_id": "CORE-ZK204-007",
                    "borehole_id": "ZK-204",
                    "top_m": "590.0 m",
                    "bottom_m": "642.0 m",
                    "lithology": "黄铁矿化硅质岩",
                    "minerals": "黄铁矿,石英",
                    "bulk_density": "2.88",
                    "recovery_pct": "96.8%",
                    "description": "HTTP 联合提交增量",
                    "batch_code": "B-2026-03",
                }
            ],
        }
        first = self._post("/api/errata/submit", submit_body)
        self.assertEqual(first["receipt"]["log"]["after_epoch"], 3)
        retry = self._post("/api/errata/submit", dict(submit_body))
        self.assertTrue(retry["idempotent_replay"])
        self.assertEqual(retry["receipt"]["log"]["revert_seq"], first["receipt"]["log"]["revert_seq"])

        cases = self._get("/api/errata/cases?errata_id=ERR-HTTP-M8")
        self.assertEqual(cases["case"]["status"], "SUBMITTED")

        arrival = self._post(
            "/api/errata/supplements",
            {
                "materials": [
                    {
                        "material_id": "SUP-HTTP-01",
                        "original_sample_id": "CORE-ZK204-006",
                        "errata_id": "ERR-HTTP-M8",
                        "borehole_id": "ZK-204",
                        "top_m": 468.5,
                        "bottom_m": 590.0,
                        "lithology": "角砾状含铜石英脉（HTTP补测）",
                        "minerals": "黄铜矿,斑铜矿,石英",
                        "assay_summary": "HTTP 补测复检通过",
                        "test_report_no": "LAB-HTTP-01",
                        "catalog_sample_id": "SUP-HTTP-E1",
                    }
                ]
            },
        )
        self.assertEqual(arrival["received"][0]["catalog_sample_id"], "SUP-HTTP-E1")

        trace = self._get("/api/errata/trace?original_sample_id=CORE-ZK204-006")
        self.assertEqual(len(trace["supplemental_materials"]), 1)

        decision = self._post(
            "/api/errata/adjudicate",
            {
                "errata_id": "ERR-HTTP-M8",
                "original_sample_id": "CORE-ZK204-006",
                "decision": "RERECORD",
                "basis_material_ids": ["SUP-HTTP-01"],
                "rerecord_sample_id": "CORE-ZK204-006-R1",
            },
        )
        self.assertEqual(decision["binding"]["record_sample_id"], "CORE-ZK204-006-R1")

        search = self._post(
            "/api/search",
            {
                "query": "黄铜矿 斑铜矿 石英脉",
                "borehole_id": "ZK-204",
                "top_m": 460.0,
                "bottom_m": 600.0,
                "top_k": 10,
            },
        )
        by_id = {item["sample_id"]: item for item in search["reranked"]["items"]}
        self.assertNotIn("CORE-ZK204-006", by_id)
        self.assertIn("CORE-ZK204-006-R1", by_id)
        self.assertEqual(by_id["CORE-ZK204-006-R1"]["record_role"], "rerecorded")
        self.assertEqual(by_id["SUP-HTTP-E1"]["record_role"], "supplementary_evidence")

    def test_cli_errata_flow_command_end_to_end(self) -> None:
        # CLI 进程内入口使用独立的全新库，等价于用户首次按 README 分步运行
        cli_db = Path(self._tmp.name) / "cli_flow.sqlite3"
        cli_archive = Path(self._tmp.name) / "cli_snaps"
        buf = io.StringIO()
        with redirect_stdout(buf):
            exit_code = run_entrypoint(
                [
                    "--db",
                    str(cli_db),
                    "--archive-dir",
                    str(cli_archive),
                    "--stratigraphy-cfg",
                    str(CONFIG_DIR / "stratigraphy_rules.json"),
                    "--rerank-cfg",
                    str(CONFIG_DIR / "rerank_profile.json"),
                    "errata-flow",
                    "--data-dir",
                    str(SAMPLE_DIR),
                ]
            )
        self.assertEqual(exit_code, 0)
        report = json.loads(buf.getvalue())
        self.assertEqual(report["first_submit"]["after_epoch"], 3)
        self.assertTrue(report["retry_submit"]["idempotent_replay"])
        self.assertEqual(report["counts_after_retry"]["errata_reverts"], 1)
        self.assertEqual(report["counts_after_retry"]["errata_cases"], 1)
        self.assertEqual(report["counts_after_retry"]["errata_decisions"], 1)
        self.assertEqual(report["adjudication"]["rerecorded_sample_id"], "CORE-ZK204-006-R1")
        self.assertTrue(report["adjudication_retry"]["idempotent_replay"])
        hit_roles = {hit["sample_id"]: hit["record_role"] for hit in report["final_depth_search_hits"]}
        self.assertEqual(hit_roles.get("CORE-ZK204-006-R1"), "rerecorded")
        self.assertIn("SUP-ZK204-006-E1", hit_roles)
        self.assertNotIn("CORE-ZK204-006", hit_roles)
        self.assertEqual(report["lineage_ledger"]["corrupted_snapshots"], 0)

    def test_cli_supplement_tsv_trace_and_cases_commands(self) -> None:
        # 先用编排器建好基线/增量（setUp 已建），再走 CLI 补测 TSV
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = run_entrypoint(
                [
                    "--db", str(self.db_path),
                    "--archive-dir", str(self.archive_dir),
                    "--stratigraphy-cfg", str(CONFIG_DIR / "stratigraphy_rules.json"),
                    "--rerank-cfg", str(CONFIG_DIR / "rerank_profile.json"),
                    "supplement",
                    "--input", str(SAMPLE_DIR / "supplemental_materials.tsv"),
                ]
            )
        self.assertEqual(code, 0)
        supp = json.loads(buf.getvalue())
        self.assertEqual(supp["received"][0]["material_id"], "SUP-ZK204-006-TSV1")
        self.assertEqual(supp["received"][0]["original_sample_id"], "CORE-ZK204-006")

        buf = io.StringIO()
        with redirect_stdout(buf):
            code = run_entrypoint(
                [
                    "--db", str(self.db_path),
                    "--archive-dir", str(self.archive_dir),
                    "--stratigraphy-cfg", str(CONFIG_DIR / "stratigraphy_rules.json"),
                    "--rerank-cfg", str(CONFIG_DIR / "rerank_profile.json"),
                    "trace",
                    "--original-sample-id", "CORE-ZK204-006",
                ]
            )
        self.assertEqual(code, 0)
        trace = json.loads(buf.getvalue())
        self.assertTrue(any(m["material_id"] == "SUP-ZK204-006-TSV1" for m in trace["supplemental_materials"]))


class TestErrataEntryDirectService(unittest.TestCase):
    """直接装配 M2/M3/M4 + M8（不传 revert_ctl 时内部自建）的模块级验证。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = CoreCatalogStore(Path(self._tmp.name) / "m8_direct.sqlite3")
        self.manifest = LithologyManifestService(self.store)
        self.postings = IncrementalPostingsBuilder(self.store, self.manifest, segment_size=3)
        self.entry = ErrataEntryController(self.store, self.manifest, self.postings)
        cleaner = BoreholeRecordCleaner()
        base = cleaner.clean_batch(cleaner.read_tsv_records(SAMPLE_DIR / "zk204_core_baseline.tsv"))
        self.manifest.commit_samples(base.cleaned)
        self.ep1 = self.postings.build_and_publish_epoch(self._profile(), summary_note="baseline")
        delta = cleaner.clean_batch(cleaner.read_tsv_records(SAMPLE_DIR / "zk204_delta_batch.tsv"))
        self.manifest.commit_samples(delta.cleaned)
        self.ep2 = self.postings.build_and_publish_epoch(self._profile(), summary_note="delta")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    @staticmethod
    def _profile() -> dict:
        return {
            "temperature": 1.25,
            "lithology_weight": 2.4,
            "mineral_weight": 3.1,
            "enable_bigram_terms": True,
        }

    def test_direct_controller_combined_submit_trace_and_rerecord(self) -> None:
        submission = ErrataEntrySubmission(
            errata_id="ERR-DIRECT-01",
            engineer="geologist_chen",
            reason="直接装配的勘误入口流程",
            retracted_sample_ids=("CORE-ZK204-006",),
            target_epoch=self.ep1.epoch.epoch_id,
            records=(),
        )
        first = self.entry.submit(submission, profile=self._profile())
        self.assertEqual(first["receipt"]["log"]["after_epoch"], 3)
        replay = self.entry.submit(submission, profile=self._profile())
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(replay["receipt"]["log"]["revert_seq"], 1)

        arrival = self.entry.receive_materials(
            [
                {
                    "material_id": "SUP-DIRECT-01",
                    "original_sample_id": "CORE-ZK204-006",
                    "errata_id": "ERR-DIRECT-01",
                    "borehole_id": "ZK-204",
                    "top_m": 468.5,
                    "bottom_m": 590.0,
                    "lithology": "角砾状含铜石英脉",
                    "minerals": "黄铜矿,斑铜矿,石英",
                    "assay_summary": "直接服务补测",
                    "catalog_sample_id": "SUP-DIRECT-E1",
                }
            ],
            profile=self._profile(),
        )
        self.assertEqual(len(arrival["received"]), 1)

        trace = self.entry.trace_original_number("CORE-ZK204-006")
        self.assertEqual(trace["supplemental_materials"][0]["material_id"], "SUP-DIRECT-01")

        decision = ErrataAdjudication(
            errata_id="ERR-DIRECT-01",
            decision=DECISION_RERECORD,
            original_sample_id="CORE-ZK204-006",
            basis_material_ids=("SUP-DIRECT-01",),
            rerecord_sample_id="CORE-ZK204-006-R1",
        )
        result = self.entry.adjudicate(decision, profile=self._profile())
        self.assertEqual(result["binding"]["record_sample_id"], "CORE-ZK204-006-R1")
        replay_decision = self.entry.adjudicate(decision, profile=self._profile())
        self.assertTrue(replay_decision["idempotent_replay"])

        tags = self.entry.lineage_tag_map()
        self.assertEqual(tags["CORE-ZK204-006-R1"]["record_role"], "rerecorded")
        self.assertEqual(tags["SUP-DIRECT-E1"]["record_role"], "supplementary_evidence")
        self.assertEqual(tags["CORE-ZK204-006"]["record_role"], "original_withdrawn")


class TestErrataEntryContractsAndAliases(unittest.TestCase):
    """契约归一化与兼容别名门面。"""

    def test_decision_alias_normalization(self) -> None:
        self.assertEqual(normalize_decision("复录"), DECISION_RERECORD)
        self.assertEqual(normalize_decision("RERECORD"), DECISION_RERECORD)
        self.assertEqual(normalize_decision("reject"), DECISION_UPHOLD_WITHDRAWAL)
        self.assertEqual(normalize_decision("维持撤回"), DECISION_UPHOLD_WITHDRAWAL)
        with self.assertRaises(ValueError):
            normalize_decision("UNKNOWN")

    def test_submission_from_dict_aliases_and_default_target(self) -> None:
        sub = ErrataEntrySubmission.from_dict(
            {
                "errata_order_id": "ERR-X",
                "retracted_ids": ["A", "B"],
                "records": [{"sample_id": "X1"}],
            }
        )
        self.assertEqual(sub.errata_id, "ERR-X")
        self.assertEqual(sub.retracted_sample_ids, ("A", "B"))
        self.assertIsNone(sub.target_epoch)
        cmd = sub.to_revert_command(live_epoch_id=7)
        self.assertEqual(cmd.target_epoch, 7)
        self.assertEqual(cmd.retracted_sample_ids, ("A", "B"))

    def test_supplemental_material_alias_and_unit_normalization(self) -> None:
        mat = SupplementalMaterial.from_raw(
            {
                "piece_id": "M-1",
                "原号": "CORE-X-1",
                "勘误单": "ERR-X",
                "钻孔": "zk-x",
                "顶深": "10.5 m",
                "底深": "20米",
                "岩性": "石英岩",
                "矿物": "石英,长石",
            }
        )
        self.assertEqual(mat.material_id, "M-1")
        self.assertEqual(mat.original_sample_id, "CORE-X-1")
        self.assertEqual(mat.errata_id, "ERR-X")
        self.assertEqual(mat.borehole_id, "ZK-X")
        self.assertAlmostEqual(mat.top_m, 10.5)
        self.assertAlmostEqual(mat.bottom_m, 20.0)
        self.assertEqual(mat.minerals, ("石英", "长石"))
        self.assertEqual(mat.catalog_sample_id, "M-1")

    def test_compatibility_alias_packages_share_implementation(self) -> None:
        from core_sample_index.errata_entry import ErrataEntryService

        self.assertIs(ErrataEntryController, ErrataEntryService)
        self.assertIs(ErrataRerecordController, ErrataEntryService)
        self.assertIs(SupplementaryRetestService, ErrataEntryService)

    def test_adjudication_contract_digest_stable(self) -> None:
        a = ErrataAdjudication(
            errata_id="E1", decision=DECISION_RERECORD,
            basis_material_ids=("M2", "M1"), original_sample_id="O1",
        )
        b = ErrataAdjudication(
            errata_id="E1", decision=DECISION_RERECORD,
            basis_material_ids=("M1", "M2"), original_sample_id="O1",
        )
        # 依据顺序不影响幂等摘要
        self.assertEqual(a.digest(), b.digest())


if __name__ == "__main__":
    unittest.main()
