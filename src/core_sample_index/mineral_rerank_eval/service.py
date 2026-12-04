"""M6 数值稳定岩性重排与多指标评估服务：防御指数上溢/下溢、空正样本除零与批漂移。"""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from core_sample_index.depth_interval_search import (
    DepthSearchBatchResult,
    DepthSearchCandidate,
    DepthSearchResult,
)
from core_sample_index.mineral_rerank_eval.contracts import (
    BatchRankingEvaluation,
    QueryEvaluationMetric,
    RerankedCoreBatch,
    RerankedCoreItem,
    RerankedCoreResult,
)


def stable_logsumexp(logits: Sequence[float], temperature: float = 1.0) -> float:
    """通过减去局部极值计算数值稳定的 LogSumExp，避免 ±500 极端 Logits 溢出为 Inf/NaN。"""
    if not logits:
        raise ValueError("LOGSUMEXP_EMPTY_INPUT")
    temp = float(temperature)
    if not math.isfinite(temp) or temp <= 0.0:
        raise ValueError("TEMPERATURE_MUST_BE_POSITIVE_FINITE")
    scaled: list[float] = []
    for val in logits:
        num = float(val)
        if not math.isfinite(num):
            raise ValueError("NON_FINITE_LOGIT_FORBIDDEN")
        scaled.append(num / temp)
    peak = max(scaled)
    shifted_sum = sum(math.exp(entry - peak) for entry in scaled)
    return peak + math.log(shifted_sum)


def stable_softmax(
    logits: Sequence[float],
    temperature: float = 1.0,
    valid_mask: Sequence[int] | None = None,
) -> tuple[list[float], float]:
    """带可选有效掩码的数值稳定 Softmax，返回概率分布与对应的 LogSumExp 常量。"""
    if not logits:
        return [], 0.0
    temp = float(temperature)
    if not math.isfinite(temp) or temp <= 0.0:
        raise ValueError("TEMPERATURE_MUST_BE_POSITIVE_FINITE")
    if valid_mask is not None and len(valid_mask) != len(logits):
        raise ValueError("MASK_LENGTH_MISMATCH")

    mask_flags = [1] * len(logits) if valid_mask is None else [1 if flag else 0 for flag in valid_mask]
    active_indices = [idx for idx, flag in enumerate(mask_flags) if flag == 1]
    if not active_indices:
        return [0.0] * len(logits), 0.0

    active_scaled: list[float] = []
    for idx in active_indices:
        val = float(logits[idx])
        if not math.isfinite(val):
            raise ValueError("NON_FINITE_LOGIT_FORBIDDEN")
        active_scaled.append(val / temp)

    peak = max(active_scaled)
    exp_terms = [math.exp(entry - peak) for entry in active_scaled]
    denom = sum(exp_terms)
    lse = peak + math.log(denom)

    probs = [0.0] * len(logits)
    for idx, exp_val in zip(active_indices, exp_terms):
        probs[idx] = exp_val / denom
    return probs, lse


class MineralRerankEvaluator:
    """结合岩性/矿物匹配、孔深重合率与岩芯采取率执行数值稳定重排。"""

    def __init__(self, profile: Mapping[str, Any] | None = None) -> None:
        cfg = dict(profile or {})
        self.temperature = max(1e-3, float(cfg.get("temperature", 1.25)))
        self.lithology_weight = float(cfg.get("lithology_weight", 2.4))
        self.mineral_weight = float(cfg.get("mineral_weight", 3.1))
        self.depth_overlap_bonus = float(cfg.get("depth_overlap_bonus", 1.8))
        self.recovery_rate_weight = float(cfg.get("recovery_rate_weight", 0.9))
        self.top_n = max(1, int(cfg.get("top_n", 6)))

    def compute_candidate_logit(
        self,
        candidate: DepthSearchCandidate,
        logit_scale: float = 1.0,
    ) -> float:
        """为单条岩芯候选计算可解释的融合 Logit，严格仅依赖该候选自身特征。"""
        recovery_norm = max(0.0, min(1.0, candidate.recovery_pct / 100.0))
        mineral_term = math.log1p(len(candidate.mineral_hits))
        raw_val = (
            self.lithology_weight * candidate.lexical_score
            + self.mineral_weight * mineral_term
            + self.depth_overlap_bonus * candidate.overlap_ratio
            + self.recovery_rate_weight * recovery_norm
        )
        return float(raw_val) * float(logit_scale)

    def _rerank_with_padded_slots(
        self,
        search_result: DepthSearchResult,
        padded_candidates: Sequence[DepthSearchCandidate | None],
        valid_mask: Sequence[int],
        logit_scale: float = 1.0,
    ) -> RerankedCoreResult:
        """在显式有效掩码控制下独立完成单条查询的 Logit 融合与 Softmax 重排。"""
        if search_result.status != "OK" or not search_result.candidates:
            return RerankedCoreResult(
                query_id=search_result.query_id,
                epoch_id=search_result.epoch_id,
                config_digest=search_result.config_digest,
                status="EMPTY_RESULT",
                empty_reason=search_result.empty_reason or "NO_CANDIDATES_TO_RERANK",
                log_normalizer=None,
                items=(),
            )

        raw_logits: list[float] = []
        for cand, flag in zip(padded_candidates, valid_mask):
            if flag == 1 and cand is not None:
                raw_logits.append(self.compute_candidate_logit(cand, logit_scale=logit_scale))
            else:
                raw_logits.append(0.0)

        probs, lse = stable_softmax(raw_logits, temperature=self.temperature, valid_mask=valid_mask)

        scored_rows: list[tuple[DepthSearchCandidate, float, float]] = []
        for cand, flag, logit_val, prob_val in zip(padded_candidates, valid_mask, raw_logits, probs):
            if flag == 1 and cand is not None:
                scored_rows.append((cand, logit_val, prob_val))

        scored_rows.sort(
            key=lambda entry: (-entry[2], -entry[1], entry[0].borehole_id, entry[0].top_m, entry[0].sample_id)
        )
        capped = scored_rows[: self.top_n]

        items = tuple(
            RerankedCoreItem(
                rank=rank_idx,
                sample_id=cand.sample_id,
                borehole_id=cand.borehole_id,
                top_m=cand.top_m,
                bottom_m=cand.bottom_m,
                lithology=cand.lithology,
                minerals=cand.minerals,
                bulk_density=cand.bulk_density,
                recovery_pct=cand.recovery_pct,
                overlap_m=cand.overlap_m,
                overlap_ratio=cand.overlap_ratio,
                raw_logit=logit_val,
                confidence=prob_val,
                mineral_hits=cand.mineral_hits,
                matched_terms=cand.matched_terms,
            )
            for rank_idx, (cand, logit_val, prob_val) in enumerate(capped, start=1)
        )

        return RerankedCoreResult(
            query_id=search_result.query_id,
            epoch_id=search_result.epoch_id,
            config_digest=search_result.config_digest,
            status="OK",
            empty_reason="",
            log_normalizer=lse,
            items=items,
        )

    def rerank_single(
        self,
        search_result: DepthSearchResult,
        logit_scale: float = 1.0,
    ) -> RerankedCoreResult:
        """对单条检索结果执行数值稳定重排（batch=1）。"""
        cands = list(search_result.candidates)
        mask = [1] * len(cands)
        return self._rerank_with_padded_slots(search_result, cands, mask, logit_scale=logit_scale)

    def rerank_batch(
        self,
        search_batch: DepthSearchBatchResult,
        logit_scale: float = 1.0,
    ) -> RerankedCoreBatch:
        """对动态长度候选批执行掩码隔离重排，确保与 batch=1 逐条输出误差严格为零漂移。"""
        if not search_batch.results:
            return RerankedCoreBatch(
                epoch_id=search_batch.epoch_id,
                config_digest=search_batch.config_digest,
                batch_size=0,
                padded_candidate_width=0,
                empty_query_count=0,
                results=(),
            )

        max_cands = max((len(res.candidates) for res in search_batch.results), default=0)
        reranked_list: list[RerankedCoreResult] = []
        empty_count = 0

        for res in search_batch.results:
            pad_len = max_cands - len(res.candidates)
            padded_slots: list[DepthSearchCandidate | None] = list(res.candidates) + [None] * pad_len
            mask = [1] * len(res.candidates) + [0] * pad_len
            item_res = self._rerank_with_padded_slots(res, padded_slots, mask, logit_scale=logit_scale)
            if item_res.status != "OK":
                empty_count += 1
            reranked_list.append(item_res)

        return RerankedCoreBatch(
            epoch_id=search_batch.epoch_id,
            config_digest=search_batch.config_digest,
            batch_size=len(search_batch.results),
            padded_candidate_width=max_cands,
            empty_query_count=empty_count,
            results=tuple(reranked_list),
        )


def _compute_pr_auc(ranked_ids: Sequence[str], positive_set: set[str]) -> float:
    """按精确率-召回率阶梯积分计算单条查询的 PR-AUC（调用前保证 positive_set 非空）。"""
    total_pos = len(positive_set)
    if total_pos == 0 or not ranked_ids:
        return 0.0
    true_pos = 0
    prev_recall = 0.0
    area = 0.0
    for rank_idx, sample_id in enumerate(ranked_ids, start=1):
        if sample_id in positive_set:
            true_pos += 1
            precision = true_pos / float(rank_idx)
            recall = true_pos / float(total_pos)
            area += precision * (recall - prev_recall)
            prev_recall = recall
    return area


def evaluate_ranking_batch(
    reranked_results: Sequence[RerankedCoreResult],
    relevance_map: Mapping[str, Sequence[str]],
    cutoff_k: int = 5,
) -> BatchRankingEvaluation:
    """计算多查询 NDCG@k、mAP@k、MRR、PR-AUC 与微平均 F1，显式安全处理空正样本与空预测。"""
    k_limit = max(1, int(cutoff_k))
    per_query_metrics: list[QueryEvaluationMetric] = []
    valid_ndcgs: list[float] = []
    valid_aps: list[float] = []
    valid_mrrs: list[float] = []
    valid_pr_aucs: list[float] = []

    empty_pos_count = 0
    empty_hit_count = 0
    micro_tp = 0
    micro_pred = 0
    micro_pos = 0

    for result in reranked_results:
        pos_set = {sid.strip() for sid in relevance_map.get(result.query_id, ()) if sid.strip()}
        ranked_ids = [item.sample_id for item in result.items[:k_limit]]
        predicted_count = len(ranked_ids)
        hit_count = sum(1 for sid in ranked_ids if sid in pos_set)

        if not pos_set:
            empty_pos_count += 1
            if predicted_count == 0:
                empty_hit_count += 1
            per_query_metrics.append(
                QueryEvaluationMetric(
                    query_id=result.query_id,
                    status="NO_POSITIVE_LABELS",
                    positive_count=0,
                    predicted_count=predicted_count,
                    hit_count=0,
                    ndcg_at_k=None,
                    ap_at_k=None,
                    mrr=None,
                    pr_auc=None,
                )
            )
            continue

        micro_pos += len(pos_set)
        micro_pred += predicted_count
        micro_tp += hit_count

        if predicted_count == 0:
            empty_hit_count += 1
            per_query_metrics.append(
                QueryEvaluationMetric(
                    query_id=result.query_id,
                    status="EMPTY_PREDICTION",
                    positive_count=len(pos_set),
                    predicted_count=0,
                    hit_count=0,
                    ndcg_at_k=0.0,
                    ap_at_k=0.0,
                    mrr=0.0,
                    pr_auc=0.0,
                )
            )
            valid_ndcgs.append(0.0)
            valid_aps.append(0.0)
            valid_mrrs.append(0.0)
            valid_pr_aucs.append(0.0)
            continue

        dcg = 0.0
        ap_sum = 0.0
        hits_so_far = 0
        first_hit_rank = 0
        for rank_idx, sid in enumerate(ranked_ids, start=1):
            if sid in pos_set:
                hits_so_far += 1
                if first_hit_rank == 0:
                    first_hit_rank = rank_idx
                dcg += 1.0 / math.log2(rank_idx + 1.0)
                ap_sum += hits_so_far / float(rank_idx)

        ideal_hits = min(len(pos_set), k_limit)
        idcg = sum(1.0 / math.log2(rank_idx + 1.0) for rank_idx in range(1, ideal_hits + 1))
        ndcg = dcg / idcg if idcg > 0.0 else 0.0
        ap_val = ap_sum / float(len(pos_set))
        mrr_val = 1.0 / float(first_hit_rank) if first_hit_rank > 0 else 0.0
        pr_auc_val = _compute_pr_auc(ranked_ids, pos_set)

        valid_ndcgs.append(ndcg)
        valid_aps.append(ap_val)
        valid_mrrs.append(mrr_val)
        valid_pr_aucs.append(pr_auc_val)

        per_query_metrics.append(
            QueryEvaluationMetric(
                query_id=result.query_id,
                status="EVALUATED",
                positive_count=len(pos_set),
                predicted_count=predicted_count,
                hit_count=hit_count,
                ndcg_at_k=ndcg,
                ap_at_k=ap_val,
                mrr=mrr_val,
                pr_auc=pr_auc_val,
            )
        )

    eval_count = len(valid_ndcgs)
    macro_ndcg = sum(valid_ndcgs) / float(eval_count) if eval_count > 0 else 0.0
    macro_map = sum(valid_aps) / float(eval_count) if eval_count > 0 else 0.0
    macro_mrr = sum(valid_mrrs) / float(eval_count) if eval_count > 0 else 0.0
    macro_pr_auc = sum(valid_pr_aucs) / float(eval_count) if eval_count > 0 else 0.0

    micro_precision = micro_tp / float(micro_pred) if micro_pred > 0 else 0.0
    micro_recall = micro_tp / float(micro_pos) if micro_pos > 0 else 0.0
    denom_f1 = micro_precision + micro_recall
    micro_f1 = (2.0 * micro_precision * micro_recall / denom_f1) if denom_f1 > 0.0 else 0.0

    if not reranked_results:
        overall_status = "EMPTY_BATCH"
    elif eval_count == 0:
        overall_status = "ALL_EMPTY_POSITIVES"
    elif empty_pos_count > 0:
        overall_status = "PARTIAL_EMPTY_POSITIVES"
    else:
        overall_status = "OK"

    return BatchRankingEvaluation(
        cutoff_k=k_limit,
        total_queries=len(reranked_results),
        evaluated_queries=eval_count,
        empty_positive_queries=empty_pos_count,
        empty_hit_queries=empty_hit_count,
        macro_ndcg=macro_ndcg,
        macro_map=macro_map,
        macro_mrr=macro_mrr,
        macro_pr_auc=macro_pr_auc,
        micro_precision=micro_precision,
        micro_recall=micro_recall,
        micro_f1=micro_f1,
        status=overall_status,
        per_query=tuple(per_query_metrics),
    )
