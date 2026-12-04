"""地质岩芯样品编目索引端到端工作流、HTTP 诊断服务与 CLI 集成测试。"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from core_sample_index.catalog_orchestrator import CoreCatalogOrchestrator
from core_sample_index.console_app import run_entrypoint
from core_sample_index.depth_interval_search import DepthIntervalQuery
from core_sample_index.errata_revert_ctl import ErrataRevertCommand
from core_sample_index.http_service import CoreIndexHTTPServer

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIR = PROJECT_ROOT / "sample_data"
CONFIG_DIR = PROJECT_ROOT / "configs"


class TestE2EWorkflow(unittest.TestCase):
    """覆盖全链路编排、配置热失效、HTTP API 与 CLI 正常/脏数据执行。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "e2e_core.sqlite3"
        self.archive_dir = Path(self._tmp.name) / "lineage_snaps"
        self.orchestrator = CoreCatalogOrchestrator(
            db_file=self.db_path,
            archive_dir=self.archive_dir,
            stratigraphy_cfg_path=CONFIG_DIR / "stratigraphy_rules.json",
            rerank_cfg_path=CONFIG_DIR / "rerank_profile.json",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_e2e_baseline_delta_dirty_search_and_errata_revert_pipeline(self) -> None:
        base = self.orchestrator.ingest_tsv(SAMPLE_DIR / "zk204_core_baseline.tsv", summary_note="baseline")
        self.assertEqual(base["epoch"]["epoch_id"], 1)
        self.assertEqual(base["cleaning"]["cleaned_count"], 6)

        delta = self.orchestrator.ingest_tsv(SAMPLE_DIR / "zk204_delta_batch.tsv", summary_note="delta")
        self.assertEqual(delta["epoch"]["epoch_id"], 2)
        self.assertEqual(delta["epoch"]["live_sample_count"], 9)

        dirty = self.orchestrator.ingest_tsv(SAMPLE_DIR / "zk_dirty_errata_samples.tsv", summary_note="dirty")
        self.assertEqual(dirty["cleaning"]["cleaned_count"], 2)
        self.assertEqual(dirty["cleaning"]["quarantined_count"], 2)

        before = self.orchestrator.search_single(
            DepthIntervalQuery("Q1", "斑铜矿 黄铜矿 石英脉", borehole_id="ZK-204", top_m=120.0, bottom_m=590.0)
        )
        before_ids = [item["sample_id"] for item in before["reranked"]["items"]]
        self.assertIn("CORE-ZK204-006", before_ids)

        notice = json.loads((SAMPLE_DIR / "errata_revert_notice.json").read_text(encoding="utf-8"))
        reverted = self.orchestrator.revert_errata(
            ErrataRevertCommand(
                errata_id=notice["errata_id"],
                engineer=notice["engineer"],
                reason=notice["reason"],
                retracted_sample_ids=tuple(notice["retracted_sample_ids"]),
                target_epoch=int(notice["target_epoch"]),
            )
        )
        self.assertTrue(reverted["monotonic_epochs_ok"])
        self.assertGreater(reverted["receipt"]["log"]["after_epoch"], reverted["receipt"]["log"]["before_epoch"])

        after = self.orchestrator.search_single(
            DepthIntervalQuery("Q2", "斑铜矿 黄铜矿 石英脉", borehole_id="ZK-204", top_m=120.0, bottom_m=590.0)
        )
        after_ids = [item["sample_id"] for item in after["reranked"]["items"]]
        self.assertNotIn("CORE-ZK204-006", after_ids)

        ledger = self.orchestrator.lineage.build_lineage_ledger()
        self.assertEqual(ledger.corrupted_snapshots, 0)
        self.assertEqual(ledger.verified_snapshots, ledger.total_events)

    def test_e2e_profile_change_forces_index_rebuild_in_orchestrator(self) -> None:
        self.orchestrator.ingest_tsv(SAMPLE_DIR / "zk204_core_baseline.tsv")
        first = self.orchestrator.search_single(DepthIntervalQuery("Q-CFG-1", "黄铜矿"))
        self.assertTrue(first["index_summary"]["from_cache"])

        updated = self.orchestrator.update_rerank_profile({"enable_bigram_terms": False, "mineral_weight": 4.2})
        second = self.orchestrator.search_single(DepthIntervalQuery("Q-CFG-2", "黄铜矿"))
        self.assertFalse(second["index_summary"]["from_cache"])
        self.assertTrue(second["index_summary"]["cache_token"].endswith(updated["config_digest"]))
        self.assertNotEqual(first["index_summary"]["cache_token"], second["index_summary"]["cache_token"])

    def test_e2e_http_server_healthz_routes_ingest_search_revert_lineage(self) -> None:
        server = CoreIndexHTTPServer(("127.0.0.1", 0), self.orchestrator)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base_url = f"http://127.0.0.1:{port}"
            with urllib.request.urlopen(f"{base_url}/healthz", timeout=3) as resp:
                health = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(health["status"], "ok")
            self.assertEqual(health["journal_mode"], "wal")

            with urllib.request.urlopen(f"{base_url}/routes", timeout=3) as resp:
                routes = json.loads(resp.read().decode("utf-8"))
            paths = {item["path"] for item in routes["routes"]}
            self.assertIn("/api/search", paths)
            self.assertIn("/api/revert", paths)

            ingest_body = json.dumps(
                {
                    "summary_note": "http_ep1",
                    "records": [
                        {
                            "sample_id": "CORE-HTTP-01",
                            "borehole_id": "ZK-204",
                            "top_m": "10.0 m",
                            "bottom_m": "60.0 m",
                            "lithology": "硅化花岗闪长岩",
                            "minerals": "黄铜矿,石英",
                            "bulk_density": "2.75 g/cm³",
                            "recovery_pct": "96.0%",
                            "description": "HTTP 写入验证样品",
                            "batch_code": "B-HTTP",
                        }
                    ],
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                f"{base_url}/api/ingest",
                data=ingest_body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                ingest_out = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(ingest_out["epoch"]["epoch_id"], 1)

            search_req = urllib.request.Request(
                f"{base_url}/api/search",
                data=json.dumps({"query": "黄铜矿", "borehole_id": "ZK-204", "top_m": 0.0, "bottom_m": 80.0}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(search_req, timeout=3) as resp:
                search_out = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(search_out["reranked"]["items"][0]["sample_id"], "CORE-HTTP-01")

            with urllib.request.urlopen(f"{base_url}/api/lineage", timeout=3) as resp:
                lineage_out = json.loads(resp.read().decode("utf-8"))
            self.assertGreaterEqual(lineage_out["ledger"]["verified_snapshots"], 2)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_e2e_cli_ingest_search_revert_and_demo_commands(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            exit_code = run_entrypoint(
                [
                    "--db",
                    str(self.db_path),
                    "--archive-dir",
                    str(self.archive_dir),
                    "--stratigraphy-cfg",
                    str(CONFIG_DIR / "stratigraphy_rules.json"),
                    "--rerank-cfg",
                    str(CONFIG_DIR / "rerank_profile.json"),
                    "demo",
                    "--data-dir",
                    str(SAMPLE_DIR),
                ]
            )
        self.assertEqual(exit_code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["dirty_cleaning_summary"]["quarantined_count"], 2)
        self.assertIn("CORE-ZK204-006", payload["search_before_revert_ids"])
        self.assertNotIn("CORE-ZK204-006", payload["search_after_revert_ids"])
        self.assertEqual(payload["lineage_ledger"]["corrupted_snapshots"], 0)

    def test_e2e_batch_search_with_evaluation_and_snapshot_audit(self) -> None:
        self.orchestrator.ingest_tsv(SAMPLE_DIR / "zk204_core_baseline.tsv")
        self.orchestrator.ingest_tsv(SAMPLE_DIR / "zk204_delta_batch.tsv")
        queries = [
            DepthIntervalQuery("EQ1", "黄铜矿 辉钼矿", borehole_id="ZK-204", top_m=100.0, bottom_m=250.0),
            DepthIntervalQuery("EQ2", "磁铁矿 石榴子石", borehole_id="ZK-204", top_m=300.0, bottom_m=500.0),
            DepthIntervalQuery("EQ3", "无标注空正样本查询", borehole_id="ZK-309", top_m=0.0, bottom_m=100.0),
        ]
        out = self.orchestrator.search_batch(
            queries=queries,
            relevance_map={"EQ1": ["CORE-ZK204-003"], "EQ2": ["CORE-ZK204-005"], "EQ3": []},
            cutoff_k=5,
        )
        self.assertEqual(out["evaluation"]["status"], "PARTIAL_EMPTY_POSITIVES")
        self.assertEqual(out["evaluation"]["empty_positive_queries"], 1)
        self.assertGreater(out["evaluation"]["macro_ndcg"], 0.9)
        self.assertTrue(self.orchestrator.lineage.verify_snapshot_integrity(out["lineage_event_id"]).ok)


if __name__ == "__main__":
    unittest.main()
