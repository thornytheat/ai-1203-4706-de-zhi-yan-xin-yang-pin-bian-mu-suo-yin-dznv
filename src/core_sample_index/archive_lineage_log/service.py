"""M7 岩芯谱系账本与原子 JSON 快照持久化服务。"""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path
from typing import Any

from core_sample_index.archive_lineage_log.contracts import (
    LineageEventEntry,
    LineageLedgerSummary,
    SnapshotIntegrityReport,
)
from core_sample_index.core_repository import (
    CoreCatalogStore,
    now_utc_stamp,
    write_json_atomically,
)
from core_sample_index.errata_revert_ctl import ErrataRevertReceipt
from core_sample_index.mineral_rerank_eval import RerankedCoreBatch, RerankedCoreResult


def compute_payload_sha256(payload: dict[str, Any]) -> str:
    """对谱系载荷生成确定性 SHA-256 摘要用于核验快照未被截断或篡改。"""
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ArchiveLineageService:
    """负责记录检索、世代发布与勘误回滚谱系并同步落盘原子 JSON 快照。"""

    def __init__(self, store: CoreCatalogStore, archive_dir: str | Path) -> None:
        self.store = store
        self.archive_dir = Path(archive_dir)
        self.archive_dir.mkdir(parents=True, exist_ok=True)

    def _generate_event_id(self, prefix: str) -> str:
        short_uid = uuid.uuid4().hex[:12]
        return f"{prefix}-{short_uid}"

    def _persist_event(
        self,
        event_kind: str,
        epoch_id: int,
        revert_seq: int,
        config_digest: str,
        query_summary: str,
        hit_count: int,
        payload: dict[str, Any],
    ) -> LineageEventEntry:
        event_id = self._generate_event_id(event_kind.lower())
        recorded_at = now_utc_stamp()
        digest = compute_payload_sha256(payload)
        stored_envelope = {
            "event_id": event_id,
            "event_kind": event_kind,
            "epoch_id": int(epoch_id),
            "revert_seq": int(revert_seq),
            "config_digest": str(config_digest),
            "query_summary": query_summary,
            "hit_count": int(hit_count),
            "payload_sha256": digest,
            "recorded_at": recorded_at,
            "payload": payload,
        }
        snap_path = self.archive_dir / f"epoch_{int(epoch_id):04d}_{event_id}.json"
        written_path = write_json_atomically(snap_path, stored_envelope)

        db_payload = {
            "payload_sha256": digest,
            "body": payload,
        }
        with self.store.write_session() as conn:
            conn.execute(
                """
                INSERT INTO lineage_events
                (event_id, event_kind, epoch_id, revert_seq, config_digest,
                 query_summary, hit_count, snapshot_file, payload_json, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    event_kind,
                    int(epoch_id),
                    int(revert_seq),
                    str(config_digest),
                    query_summary,
                    int(hit_count),
                    str(written_path),
                    json.dumps(db_payload, ensure_ascii=False),
                    recorded_at,
                ),
            )

        return LineageEventEntry(
            event_id=event_id,
            event_kind=event_kind,
            epoch_id=int(epoch_id),
            revert_seq=int(revert_seq),
            config_digest=str(config_digest),
            query_summary=query_summary,
            hit_count=int(hit_count),
            snapshot_file=str(written_path),
            payload_sha256=digest,
            payload=payload,
            recorded_at=recorded_at,
        )

    def record_search_event(
        self,
        reranked: RerankedCoreResult,
        revert_seq: int,
        query_summary: str,
    ) -> LineageEventEntry:
        """记录单条岩芯检索重排的谱系事件与原子快照。"""
        payload = {
            "query_summary": query_summary,
            "result": reranked.as_dict(),
        }
        return self._persist_event(
            event_kind="SEARCH",
            epoch_id=reranked.epoch_id,
            revert_seq=revert_seq,
            config_digest=reranked.config_digest,
            query_summary=query_summary,
            hit_count=len(reranked.items),
            payload=payload,
        )

    def record_batch_search_event(
        self,
        reranked_batch: RerankedCoreBatch,
        revert_seq: int,
        batch_label: str,
    ) -> LineageEventEntry:
        """记录批量岩芯检索重排的谱系事件与原子快照。"""
        total_hits = sum(len(item.items) for item in reranked_batch.results)
        payload = {
            "batch_label": batch_label,
            "batch": reranked_batch.as_dict(),
        }
        return self._persist_event(
            event_kind="SEARCH_BATCH",
            epoch_id=reranked_batch.epoch_id,
            revert_seq=revert_seq,
            config_digest=reranked_batch.config_digest,
            query_summary=f"batch:{batch_label} size={reranked_batch.batch_size}",
            hit_count=total_hits,
            payload=payload,
        )

    def record_revert_event(
        self,
        receipt: ErrataRevertReceipt,
        config_digest: str,
    ) -> LineageEventEntry:
        """记录勘误撤回与世代原子回滚谱系事件，固化撤回前后世代链。"""
        log = receipt.log
        summary = (
            f"errata:{log.errata_id} before={log.before_epoch} "
            f"target={log.target_epoch} after={log.after_epoch}"
        )
        return self._persist_event(
            event_kind="REVERT",
            epoch_id=log.after_epoch,
            revert_seq=log.revert_seq,
            config_digest=config_digest,
            query_summary=summary,
            hit_count=len(receipt.restored_sample_ids),
            payload=receipt.as_dict(),
        )

    def record_epoch_publish_event(
        self,
        epoch_id: int,
        revert_seq: int,
        config_digest: str,
        summary_note: str,
        live_sample_count: int,
        details: dict[str, Any],
    ) -> LineageEventEntry:
        """记录增量编目世代发布事件与原子快照。"""
        return self._persist_event(
            event_kind="PUBLISH",
            epoch_id=epoch_id,
            revert_seq=revert_seq,
            config_digest=config_digest,
            query_summary=summary_note or f"publish_epoch:{epoch_id}",
            hit_count=live_sample_count,
            payload=details,
        )

    def record_custom_event(
        self,
        event_kind: str,
        epoch_id: int,
        revert_seq: int,
        config_digest: str,
        query_summary: str,
        payload: dict[str, Any],
        hit_count: int = 0,
    ) -> LineageEventEntry:
        """记录 M8 勘误入口事件（补测件到库、复录裁定等）并同步原子快照。"""
        return self._persist_event(
            event_kind=event_kind,
            epoch_id=int(epoch_id),
            revert_seq=int(revert_seq),
            config_digest=str(config_digest),
            query_summary=query_summary,
            hit_count=int(hit_count),
            payload=payload,
        )

    def find_latest_revert_event_by_errata(self, errata_id: str) -> LineageEventEntry | None:
        """按勘误单号找回首次 REVERT 谱系事件（幂等重试时回传首次快照指针）。"""
        for entry in self.list_events(event_kind="REVERT", limit=200):
            log = (entry.payload or {}).get("log") if isinstance(entry.payload, dict) else None
            if isinstance(log, dict) and str(log.get("errata_id", "")) == errata_id:
                return entry
        return None

    def _row_to_entry(self, row: dict[str, Any]) -> LineageEventEntry:
        stored = json.loads(str(row["payload_json"]))
        if isinstance(stored, dict) and "payload_sha256" in stored and "body" in stored:
            digest = str(stored["payload_sha256"])
            body = dict(stored["body"])
        else:
            body = dict(stored) if isinstance(stored, dict) else {"raw": stored}
            digest = compute_payload_sha256(body)
        return LineageEventEntry(
            event_id=str(row["event_id"]),
            event_kind=str(row["event_kind"]),
            epoch_id=int(row["epoch_id"]),
            revert_seq=int(row["revert_seq"]),
            config_digest=str(row["config_digest"]),
            query_summary=str(row["query_summary"]),
            hit_count=int(row["hit_count"]),
            snapshot_file=str(row["snapshot_file"]),
            payload_sha256=digest,
            payload=body,
            recorded_at=str(row["recorded_at"]),
        )

    def fetch_event(self, event_id: str) -> LineageEventEntry | None:
        """按事件 ID 查询单条谱系记录。"""
        row = self.store.query_single(
            "SELECT * FROM lineage_events WHERE event_id = ?",
            (event_id,),
        )
        return self._row_to_entry(row) if row is not None else None

    def list_events(
        self,
        event_kind: str | None = None,
        epoch_id: int | None = None,
        limit: int = 50,
    ) -> list[LineageEventEntry]:
        """按类型与世代筛选谱系事件，按写入时间倒序返回。"""
        clauses: list[str] = []
        params: list[Any] = []
        if event_kind:
            clauses.append("event_kind = ?")
            params.append(event_kind.strip().upper())
        if epoch_id is not None:
            clauses.append("epoch_id = ?")
            params.append(int(epoch_id))
        sql = "SELECT * FROM lineage_events"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY rowid DESC LIMIT ?"
        params.append(max(1, int(limit)))
        return [self._row_to_entry(item) for item in self.store.query_rows(sql, tuple(params))]

    def verify_snapshot_integrity(self, event_id: str) -> SnapshotIntegrityReport:
        """核验磁盘原子 JSON 快照文件与数据库记录的摘要及世代一致性。"""
        entry = self.fetch_event(event_id)
        if entry is None:
            return SnapshotIntegrityReport(
                event_id=event_id,
                snapshot_file="",
                exists=False,
                valid_json=False,
                digest_matches=False,
                epoch_matches=False,
                expected_sha256="",
                actual_sha256="",
                detail="EVENT_NOT_FOUND_IN_DB",
            )

        snap_path = Path(entry.snapshot_file)
        if not snap_path.is_file():
            return SnapshotIntegrityReport(
                event_id=event_id,
                snapshot_file=entry.snapshot_file,
                exists=False,
                valid_json=False,
                digest_matches=False,
                epoch_matches=False,
                expected_sha256=entry.payload_sha256,
                actual_sha256="",
                detail="SNAPSHOT_FILE_MISSING",
            )

        try:
            doc = json.loads(snap_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return SnapshotIntegrityReport(
                event_id=event_id,
                snapshot_file=entry.snapshot_file,
                exists=True,
                valid_json=False,
                digest_matches=False,
                epoch_matches=False,
                expected_sha256=entry.payload_sha256,
                actual_sha256="",
                detail=f"SNAPSHOT_JSON_CORRUPT:{exc}",
            )

        snap_payload = doc.get("payload") if isinstance(doc, dict) else None
        if not isinstance(snap_payload, dict):
            return SnapshotIntegrityReport(
                event_id=event_id,
                snapshot_file=entry.snapshot_file,
                exists=True,
                valid_json=True,
                digest_matches=False,
                epoch_matches=False,
                expected_sha256=entry.payload_sha256,
                actual_sha256="",
                detail="SNAPSHOT_PAYLOAD_MISSING",
            )

        actual_sha = compute_payload_sha256(snap_payload)
        digest_ok = actual_sha == entry.payload_sha256 and doc.get("payload_sha256") == entry.payload_sha256
        epoch_ok = int(doc.get("epoch_id", -1)) == entry.epoch_id and str(doc.get("config_digest", "")) == entry.config_digest
        detail = "OK" if (digest_ok and epoch_ok) else "SNAPSHOT_DIGEST_OR_EPOCH_MISMATCH"
        return SnapshotIntegrityReport(
            event_id=event_id,
            snapshot_file=entry.snapshot_file,
            exists=True,
            valid_json=True,
            digest_matches=digest_ok,
            epoch_matches=epoch_ok,
            expected_sha256=entry.payload_sha256,
            actual_sha256=actual_sha,
            detail=detail,
        )

    def build_lineage_ledger(self) -> LineageLedgerSummary:
        """生成全库谱系事件分类统计与磁盘快照核验摘要。"""
        events = self.list_events(limit=1000)
        search_cnt = sum(1 for item in events if item.event_kind in {"SEARCH", "SEARCH_BATCH"})
        revert_cnt = sum(1 for item in events if item.event_kind == "REVERT")
        publish_cnt = sum(1 for item in events if item.event_kind == "PUBLISH")
        latest_epoch = max((item.epoch_id for item in events), default=0)
        latest_revert = max((item.revert_seq for item in events), default=0)

        verified = 0
        corrupted = 0
        for item in events:
            report = self.verify_snapshot_integrity(item.event_id)
            if report.ok:
                verified += 1
            else:
                corrupted += 1

        return LineageLedgerSummary(
            total_events=len(events),
            search_events=search_cnt,
            revert_events=revert_cnt,
            publish_events=publish_cnt,
            latest_epoch_id=latest_epoch,
            latest_revert_seq=latest_revert,
            verified_snapshots=verified,
            corrupted_snapshots=corrupted,
        )
