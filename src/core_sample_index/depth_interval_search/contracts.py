"""M5 钻孔半开孔深区间检索的数据契约定义。"""

from __future__ import annotations

from typing import Any, NamedTuple


class DepthIntervalQuery(NamedTuple):
    """单条孔深区间与岩性/矿物检索请求，区间采用半开语义 [top_m, bottom_m)。"""

    query_id: str
    query_text: str
    borehole_id: str | None = None
    top_m: float | None = None
    bottom_m: float | None = None
    required_minerals: tuple[str, ...] = ()
    top_k: int = 10

    def as_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "query_text": self.query_text,
            "borehole_id": self.borehole_id,
            "top_m": self.top_m,
            "bottom_m": self.bottom_m,
            "required_minerals": list(self.required_minerals),
            "top_k": self.top_k,
        }


class DepthSearchCandidate(NamedTuple):
    """通过孔深半开区间过滤与倒排召回的岩芯候选条目。"""

    sample_id: str
    borehole_id: str
    top_m: float
    bottom_m: float
    lithology: str
    minerals: tuple[str, ...]
    bulk_density: float
    recovery_pct: float
    description: str
    batch_code: str
    overlap_m: float
    overlap_ratio: float
    lexical_score: float
    mineral_hits: tuple[str, ...]
    matched_terms: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "borehole_id": self.borehole_id,
            "top_m": self.top_m,
            "bottom_m": self.bottom_m,
            "lithology": self.lithology,
            "minerals": list(self.minerals),
            "bulk_density": self.bulk_density,
            "recovery_pct": self.recovery_pct,
            "description": self.description,
            "batch_code": self.batch_code,
            "overlap_m": round(self.overlap_m, 6),
            "overlap_ratio": round(self.overlap_ratio, 6),
            "lexical_score": round(self.lexical_score, 6),
            "mineral_hits": list(self.mineral_hits),
            "matched_terms": list(self.matched_terms),
        }


class DepthSearchResult(NamedTuple):
    """单条孔深区间检索的完整结果，含世代绑定与空结果状态码。"""

    query_id: str
    epoch_id: int
    config_digest: str
    status: str
    empty_reason: str
    query_tokens: tuple[str, ...]
    candidates: tuple[DepthSearchCandidate, ...]
    total_scanned: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "epoch_id": self.epoch_id,
            "config_digest": self.config_digest,
            "status": self.status,
            "empty_reason": self.empty_reason,
            "query_tokens": list(self.query_tokens),
            "hit_count": len(self.candidates),
            "total_scanned": self.total_scanned,
            "candidates": [cand.as_dict() for cand in self.candidates],
        }


class DepthSearchBatchResult(NamedTuple):
    """批量混合查询检索结果，保持与逐条独立检索完全一致。"""

    epoch_id: int
    config_digest: str
    batch_size: int
    padded_token_width: int
    results: tuple[DepthSearchResult, ...]
    empty_query_count: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "epoch_id": self.epoch_id,
            "config_digest": self.config_digest,
            "batch_size": self.batch_size,
            "padded_token_width": self.padded_token_width,
            "empty_query_count": self.empty_query_count,
            "results": [item.as_dict() for item in self.results],
        }


class DepthCoverageReport(NamedTuple):
    """相邻半开孔深分桶的覆盖率守恒校验报告。"""

    borehole_id: str
    total_covered_m: float
    bucket_overlaps: tuple[tuple[float, float, float], ...]
    assigned_sample_ids: tuple[tuple[str, ...], ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "borehole_id": self.borehole_id,
            "total_covered_m": round(self.total_covered_m, 6),
            "bucket_overlaps": [
                {"top_m": low, "bottom_m": high, "overlap_m": round(length, 6)}
                for low, high, length in self.bucket_overlaps
            ],
            "assigned_sample_ids": [list(group) for group in self.assigned_sample_ids],
        }
