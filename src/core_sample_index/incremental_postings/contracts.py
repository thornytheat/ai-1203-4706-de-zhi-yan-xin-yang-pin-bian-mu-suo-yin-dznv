"""M3 岩芯倒排增量分段索引的数据契约。"""

from __future__ import annotations

from typing import Any, NamedTuple


class InvertedSegment(NamedTuple):
    """单个不可变倒排分段，记录所辖样品 ID 与词项频次倒排表。"""

    segment_id: str
    sample_ids: tuple[str, ...]
    term_postings: dict[str, tuple[tuple[str, int], ...]]

    def as_summary(self) -> dict[str, Any]:
        return {
            "segment_id": self.segment_id,
            "sample_count": len(self.sample_ids),
            "vocab_count": len(self.term_postings),
        }


class CoreEpochRecord(NamedTuple):
    """持久化在 SQLite 中的岩芯倒排世代元数据。"""

    epoch_id: int
    parent_epoch: int | None
    config_digest: str
    segment_count: int
    sample_ids: tuple[str, ...]
    tombstones: tuple[str, ...]
    is_live: bool
    summary_note: str
    created_at: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "epoch_id": self.epoch_id,
            "parent_epoch": self.parent_epoch,
            "config_digest": self.config_digest,
            "segment_count": self.segment_count,
            "sample_count": len(self.sample_ids),
            "sample_ids": list(self.sample_ids),
            "tombstones": list(self.tombstones),
            "is_live": self.is_live,
            "summary_note": self.summary_note,
            "created_at": self.created_at,
        }


class MaterializedCoreIndex(NamedTuple):
    """绑定世代号与配置摘要的内存倒排分段索引视图。"""

    epoch: CoreEpochRecord
    cache_token: str
    segments: tuple[InvertedSegment, ...]
    samples_by_id: dict[str, dict[str, Any]]
    term_doc_freq: dict[str, int]
    from_cache: bool

    def as_summary(self) -> dict[str, Any]:
        return {
            "epoch_id": self.epoch.epoch_id,
            "parent_epoch": self.epoch.parent_epoch,
            "config_digest": self.epoch.config_digest,
            "cache_token": self.cache_token,
            "segment_count": len(self.segments),
            "live_sample_count": len(self.samples_by_id),
            "tombstone_count": len(self.epoch.tombstones),
            "vocab_size": len(self.term_doc_freq),
            "from_cache": self.from_cache,
        }
