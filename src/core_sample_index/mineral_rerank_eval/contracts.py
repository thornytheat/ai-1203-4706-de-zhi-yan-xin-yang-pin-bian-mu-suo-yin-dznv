"""M6 岩性重排与多指标评估的数据契约定义。"""

from __future__ import annotations

from typing import Any, NamedTuple


class RerankedCoreItem(NamedTuple):
    """完成特征融合与数值稳定 Softmax 归一化后的岩芯候选条目。"""

    rank: int
    sample_id: str
    borehole_id: str
    top_m: float
    bottom_m: float
    lithology: str
    minerals: tuple[str, ...]
    bulk_density: float
    recovery_pct: float
    overlap_m: float
    overlap_ratio: float
    raw_logit: float
    confidence: float
    mineral_hits: tuple[str, ...]
    matched_terms: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "sample_id": self.sample_id,
            "borehole_id": self.borehole_id,
            "top_m": self.top_m,
            "bottom_m": self.bottom_m,
            "lithology": self.lithology,
            "minerals": list(self.minerals),
            "bulk_density": self.bulk_density,
            "recovery_pct": self.recovery_pct,
            "overlap_m": round(self.overlap_m, 6),
            "overlap_ratio": round(self.overlap_ratio, 6),
            "raw_logit": round(self.raw_logit, 6),
            "confidence": round(self.confidence, 6),
            "mineral_hits": list(self.mineral_hits),
            "matched_terms": list(self.matched_terms),
        }


class RerankedCoreResult(NamedTuple):
    """单条查询的岩芯重排输出，绑定世代、配置哈希与 LogSumExp 归一化常量。"""

    query_id: str
    epoch_id: int
    config_digest: str
    status: str
    empty_reason: str
    log_normalizer: float | None
    items: tuple[RerankedCoreItem, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "epoch_id": self.epoch_id,
            "config_digest": self.config_digest,
            "status": self.status,
            "empty_reason": self.empty_reason,
            "log_normalizer": None if self.log_normalizer is None else round(self.log_normalizer, 6),
            "hit_count": len(self.items),
            "items": [item.as_dict() for item in self.items],
        }


class RerankedCoreBatch(NamedTuple):
    """批重排输出集合，记录动态 Padding 宽度与空查询计数。"""

    epoch_id: int
    config_digest: str
    batch_size: int
    padded_candidate_width: int
    empty_query_count: int
    results: tuple[RerankedCoreResult, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "epoch_id": self.epoch_id,
            "config_digest": self.config_digest,
            "batch_size": self.batch_size,
            "padded_candidate_width": self.padded_candidate_width,
            "empty_query_count": self.empty_query_count,
            "results": [res.as_dict() for res in self.results],
        }


class QueryEvaluationMetric(NamedTuple):
    """单条查询在标注集下的稳定排序评估明细。"""

    query_id: str
    status: str
    positive_count: int
    predicted_count: int
    hit_count: int
    ndcg_at_k: float | None
    ap_at_k: float | None
    mrr: float | None
    pr_auc: float | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "status": self.status,
            "positive_count": self.positive_count,
            "predicted_count": self.predicted_count,
            "hit_count": self.hit_count,
            "ndcg_at_k": None if self.ndcg_at_k is None else round(self.ndcg_at_k, 6),
            "ap_at_k": None if self.ap_at_k is None else round(self.ap_at_k, 6),
            "mrr": None if self.mrr is None else round(self.mrr, 6),
            "pr_auc": None if self.pr_auc is None else round(self.pr_auc, 6),
        }


class BatchRankingEvaluation(NamedTuple):
    """多查询批评估报告：区分有效查询、无正样本查询与空命中查询，避免除零崩溃。"""

    cutoff_k: int
    total_queries: int
    evaluated_queries: int
    empty_positive_queries: int
    empty_hit_queries: int
    macro_ndcg: float
    macro_map: float
    macro_mrr: float
    macro_pr_auc: float
    micro_precision: float
    micro_recall: float
    micro_f1: float
    status: str
    per_query: tuple[QueryEvaluationMetric, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "cutoff_k": self.cutoff_k,
            "total_queries": self.total_queries,
            "evaluated_queries": self.evaluated_queries,
            "empty_positive_queries": self.empty_positive_queries,
            "empty_hit_queries": self.empty_hit_queries,
            "macro_ndcg": round(self.macro_ndcg, 6),
            "macro_map": round(self.macro_map, 6),
            "macro_mrr": round(self.macro_mrr, 6),
            "macro_pr_auc": round(self.macro_pr_auc, 6),
            "micro_precision": round(self.micro_precision, 6),
            "micro_recall": round(self.micro_recall, 6),
            "micro_f1": round(self.micro_f1, 6),
            "status": self.status,
            "per_query": [metric.as_dict() for metric in self.per_query],
        }
