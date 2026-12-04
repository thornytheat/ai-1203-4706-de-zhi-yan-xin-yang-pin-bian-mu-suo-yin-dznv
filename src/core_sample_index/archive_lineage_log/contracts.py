"""M7 岩芯编目与勘误谱系日志的数据契约定义。"""

from __future__ import annotations

from typing import Any, NamedTuple


class LineageEventEntry(NamedTuple):
    """持久化在 SQLite 与原子 JSON 快照中的单条谱系审计事件。"""

    event_id: str
    event_kind: str
    epoch_id: int
    revert_seq: int
    config_digest: str
    query_summary: str
    hit_count: int
    snapshot_file: str
    payload_sha256: str
    payload: dict[str, Any]
    recorded_at: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "event_kind": self.event_kind,
            "epoch_id": self.epoch_id,
            "revert_seq": self.revert_seq,
            "config_digest": self.config_digest,
            "query_summary": self.query_summary,
            "hit_count": self.hit_count,
            "snapshot_file": self.snapshot_file,
            "payload_sha256": self.payload_sha256,
            "payload": self.payload,
            "recorded_at": self.recorded_at,
        }


class SnapshotIntegrityReport(NamedTuple):
    """核验磁盘原子 JSON 快照与数据库谱系记录一致性的诊断报告。"""

    event_id: str
    snapshot_file: str
    exists: bool
    valid_json: bool
    digest_matches: bool
    epoch_matches: bool
    expected_sha256: str
    actual_sha256: str
    detail: str

    @property
    def ok(self) -> bool:
        return self.exists and self.valid_json and self.digest_matches and self.epoch_matches

    def as_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "snapshot_file": self.snapshot_file,
            "ok": self.ok,
            "exists": self.exists,
            "valid_json": self.valid_json,
            "digest_matches": self.digest_matches,
            "epoch_matches": self.epoch_matches,
            "expected_sha256": self.expected_sha256,
            "actual_sha256": self.actual_sha256,
            "detail": self.detail,
        }


class LineageLedgerSummary(NamedTuple):
    """岩芯目录谱系账本统计总览。"""

    total_events: int
    search_events: int
    revert_events: int
    publish_events: int
    latest_epoch_id: int
    latest_revert_seq: int
    verified_snapshots: int
    corrupted_snapshots: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "total_events": self.total_events,
            "search_events": self.search_events,
            "revert_events": self.revert_events,
            "publish_events": self.publish_events,
            "latest_epoch_id": self.latest_epoch_id,
            "latest_revert_seq": self.latest_revert_seq,
            "verified_snapshots": self.verified_snapshots,
            "corrupted_snapshots": self.corrupted_snapshots,
        }
