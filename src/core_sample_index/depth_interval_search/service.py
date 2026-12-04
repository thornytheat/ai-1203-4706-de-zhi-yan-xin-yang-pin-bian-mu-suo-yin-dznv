"""M5 半开孔深区间检索服务：严格半开端点归属、批不变掩码打分与空集安全返回。"""

from __future__ import annotations

import math
from typing import Sequence

from core_sample_index.borehole_record_clean import extract_geology_anchors
from core_sample_index.depth_interval_search.contracts import (
    DepthCoverageReport,
    DepthIntervalQuery,
    DepthSearchBatchResult,
    DepthSearchCandidate,
    DepthSearchResult,
)
from core_sample_index.incremental_postings import MaterializedCoreIndex

BM25_K1 = 1.4
BM25_B = 0.65
PAD_TOKEN_SENTINEL = "<PAD_TERM>"


def compute_half_open_overlap(
    left_top: float,
    left_bottom: float,
    right_top: float,
    right_bottom: float,
) -> float:
    """计算两个半开区间 [left_top, left_bottom) 与 [right_top, right_bottom) 的重合长度。"""
    if left_bottom <= left_top or right_bottom <= right_top:
        return 0.0
    overlap_start = max(left_top, right_top)
    overlap_end = min(left_bottom, right_bottom)
    if overlap_end <= overlap_start:
        return 0.0
    return overlap_end - overlap_start


def depth_point_in_interval(depth_m: float, top_m: float, bottom_m: float) -> bool:
    """判断单个测深点是否归属半开区间 [top_m, bottom_m)，左闭右开杜绝端点重算。"""
    return top_m <= depth_m < bottom_m


def partition_depth_coverage(
    index: MaterializedCoreIndex,
    borehole_id: str,
    boundaries_m: Sequence[float],
) -> DepthCoverageReport:
    """按连续递增边界切分半开孔深分桶，统计各桶不重不漏的样品归属与重合总米数。"""
    if len(boundaries_m) < 2:
        raise ValueError("BOUNDARIES_REQUIRE_AT_LEAST_TWO_POINTS")
    for idx in range(len(boundaries_m) - 1):
        if boundaries_m[idx + 1] <= boundaries_m[idx]:
            raise ValueError("BOUNDARIES_MUST_BE_STRICTLY_INCREASING")

    target_bh = borehole_id.strip().upper()
    borehole_samples = [
        sample
        for sample in index.samples_by_id.values()
        if str(sample["borehole_id"]).upper() == target_bh
    ]
    borehole_samples.sort(key=lambda rec: (float(rec["top_m"]), str(rec["sample_id"])))

    bucket_overlaps: list[tuple[float, float, float]] = []
    assigned_ids: list[tuple[str, ...]] = []
    grand_total = 0.0

    for idx in range(len(boundaries_m) - 1):
        win_top = float(boundaries_m[idx])
        win_bottom = float(boundaries_m[idx + 1])
        bucket_sum = 0.0
        matched_ids: list[str] = []
        for sample in borehole_samples:
            sample_top = float(sample["top_m"])
            sample_bottom = float(sample["bottom_m"])
            overlap = compute_half_open_overlap(sample_top, sample_bottom, win_top, win_bottom)
            if overlap > 0.0:
                bucket_sum += overlap
                matched_ids.append(str(sample["sample_id"]))
        bucket_overlaps.append((win_top, win_bottom, bucket_sum))
        assigned_ids.append(tuple(matched_ids))
        grand_total += bucket_sum

    return DepthCoverageReport(
        borehole_id=target_bh,
        total_covered_m=grand_total,
        bucket_overlaps=tuple(bucket_overlaps),
        assigned_sample_ids=tuple(assigned_ids),
    )


class DepthIntervalSearcher:
    """面向已物化世代倒排索引的半开孔深区间与岩性检索器。"""

    def __init__(self, bm25_k1: float = BM25_K1, bm25_b: float = BM25_B) -> None:
        self.bm25_k1 = float(bm25_k1)
        self.bm25_b = float(bm25_b)

    def _tokenize_query(self, query_text: str) -> tuple[str, ...]:
        cleaned = query_text.strip()
        if not cleaned:
            return ()
        anchors = extract_geology_anchors(cleaned, "query")
        ordered_terms = list(dict.fromkeys(anchor.norm_term for anchor in anchors))
        return tuple(ordered_terms)

    def _validate_window(self, query: DepthIntervalQuery) -> tuple[bool, str]:
        if query.top_m is not None and query.bottom_m is not None:
            if query.bottom_m <= query.top_m:
                return False, "INVALID_HALF_OPEN_WINDOW"
        if query.top_m is not None and query.top_m < 0.0:
            return False, "NEGATIVE_TOP_DEPTH"
        if query.bottom_m is not None and query.bottom_m <= 0.0:
            return False, "NON_POSITIVE_BOTTOM_DEPTH"
        return True, ""

    def _avg_doc_length(self, index: MaterializedCoreIndex) -> float:
        total_docs = len(index.samples_by_id)
        if total_docs == 0:
            return 1.0
        total_tokens = sum(int(rec.get("doc_token_total", 0)) for rec in index.samples_by_id.values())
        return max(1.0, total_tokens / float(total_docs))

    def _score_single_row_with_mask(
        self,
        index: MaterializedCoreIndex,
        query: DepthIntervalQuery,
        padded_tokens: Sequence[str],
        valid_mask: Sequence[int],
        avg_doc_len: float,
    ) -> DepthSearchResult:
        """在显式有效掩码控制下独立执行单条查询评分，完全屏蔽 Padding 位与邻近样本干扰。"""
        epoch_id = index.epoch.epoch_id
        cfg_digest = index.epoch.config_digest

        window_ok, window_err = self._validate_window(query)
        active_tokens = tuple(
            tok for tok, flag in zip(padded_tokens, valid_mask) if flag == 1 and tok != PAD_TOKEN_SENTINEL
        )

        if not window_ok:
            return DepthSearchResult(
                query_id=query.query_id,
                epoch_id=epoch_id,
                config_digest=cfg_digest,
                status="EMPTY_RESULT",
                empty_reason=window_err,
                query_tokens=active_tokens,
                candidates=(),
                total_scanned=0,
            )

        total_docs = len(index.samples_by_id)
        if total_docs == 0:
            return DepthSearchResult(
                query_id=query.query_id,
                epoch_id=epoch_id,
                config_digest=cfg_digest,
                status="EMPTY_RESULT",
                empty_reason="EMPTY_INDEX_EPOCH",
                query_tokens=active_tokens,
                candidates=(),
                total_scanned=0,
            )

        required_minerals = tuple(
            mineral.strip() for mineral in query.required_minerals if mineral.strip()
        )
        has_depth_filter = query.top_m is not None or query.bottom_m is not None
        if not active_tokens and not required_minerals and not has_depth_filter and not query.borehole_id:
            return DepthSearchResult(
                query_id=query.query_id,
                epoch_id=epoch_id,
                config_digest=cfg_digest,
                status="EMPTY_RESULT",
                empty_reason="EMPTY_QUERY_CRITERIA",
                query_tokens=(),
                candidates=(),
                total_scanned=0,
            )

        candidate_term_hits: dict[str, dict[str, int]] = {}
        for tok, flag in zip(padded_tokens, valid_mask):
            if flag != 1 or tok == PAD_TOKEN_SENTINEL:
                continue
            for segment in index.segments:
                postings_list = segment.term_postings.get(tok)
                if not postings_list:
                    continue
                for sample_id, term_freq in postings_list:
                    slot = candidate_term_hits.setdefault(sample_id, {})
                    slot[tok] = slot.get(tok, 0) + int(term_freq)

        if active_tokens:
            candidate_ids = sorted(candidate_term_hits.keys())
        else:
            candidate_ids = sorted(index.samples_by_id.keys())

        target_bh = query.borehole_id.strip().upper() if query.borehole_id else None
        q_top = float(query.top_m) if query.top_m is not None else 0.0
        q_bottom = float(query.bottom_m) if query.bottom_m is not None else float("inf")
        scanned = 0
        matched_candidates: list[DepthSearchCandidate] = []

        for sample_id in candidate_ids:
            sample = index.samples_by_id.get(sample_id)
            if sample is None:
                continue
            scanned += 1
            sample_bh = str(sample["borehole_id"]).upper()
            if target_bh is not None and sample_bh != target_bh:
                continue

            sample_top = float(sample["top_m"])
            sample_bottom = float(sample["bottom_m"])
            sample_span = max(1e-9, sample_bottom - sample_top)

            if has_depth_filter:
                eff_bottom = q_bottom if math.isfinite(q_bottom) else max(sample_bottom, q_top + 1.0)
                overlap_m = compute_half_open_overlap(sample_top, sample_bottom, q_top, eff_bottom)
                if overlap_m <= 0.0:
                    continue
                if math.isfinite(q_bottom):
                    query_span = max(1e-9, q_bottom - q_top)
                    overlap_ratio = min(1.0, overlap_m / min(sample_span, query_span))
                else:
                    overlap_ratio = min(1.0, overlap_m / sample_span)
            else:
                overlap_m = sample_span
                overlap_ratio = 1.0

            sample_minerals = tuple(str(item) for item in sample.get("minerals", ()))
            if required_minerals:
                mineral_set = set(sample_minerals)
                if not all(req in mineral_set for req in required_minerals):
                    continue
                mineral_hits = required_minerals
            else:
                mineral_hits = tuple(
                    mineral for mineral in sample_minerals if mineral in query.query_text
                )

            term_map = candidate_term_hits.get(sample_id, {})
            doc_len = max(1.0, float(sample.get("doc_token_total", 1)))
            lexical_score = 0.0
            matched_terms: list[str] = []

            for tok, flag in zip(padded_tokens, valid_mask):
                if flag != 1 or tok == PAD_TOKEN_SENTINEL:
                    continue
                tf_val = term_map.get(tok, 0)
                if tf_val <= 0:
                    continue
                matched_terms.append(tok)
                doc_freq = index.term_doc_freq.get(tok, 0)
                idf = math.log(1.0 + (total_docs - doc_freq + 0.5) / (doc_freq + 0.5))
                denom = tf_val + self.bm25_k1 * (1.0 - self.bm25_b + self.bm25_b * (doc_len / avg_doc_len))
                lexical_score += idf * (tf_val * (self.bm25_k1 + 1.0)) / denom

            if mineral_hits:
                lexical_score += 0.65 * len(mineral_hits)

            matched_candidates.append(
                DepthSearchCandidate(
                    sample_id=sample_id,
                    borehole_id=sample_bh,
                    top_m=sample_top,
                    bottom_m=sample_bottom,
                    lithology=str(sample["lithology"]),
                    minerals=sample_minerals,
                    bulk_density=float(sample["bulk_density"]),
                    recovery_pct=float(sample["recovery_pct"]),
                    description=str(sample["description"]),
                    batch_code=str(sample["batch_code"]),
                    overlap_m=overlap_m,
                    overlap_ratio=overlap_ratio,
                    lexical_score=lexical_score,
                    mineral_hits=mineral_hits,
                    matched_terms=tuple(matched_terms),
                )
            )

        matched_candidates.sort(
            key=lambda cand: (-cand.lexical_score, -cand.overlap_ratio, cand.borehole_id, cand.top_m, cand.sample_id)
        )
        limited = tuple(matched_candidates[: max(1, int(query.top_k))])

        if not limited:
            return DepthSearchResult(
                query_id=query.query_id,
                epoch_id=epoch_id,
                config_digest=cfg_digest,
                status="EMPTY_RESULT",
                empty_reason="NO_DEPTH_OR_TERM_MATCH",
                query_tokens=active_tokens,
                candidates=(),
                total_scanned=scanned,
            )

        return DepthSearchResult(
            query_id=query.query_id,
            epoch_id=epoch_id,
            config_digest=cfg_digest,
            status="OK",
            empty_reason="",
            query_tokens=active_tokens,
            candidates=limited,
            total_scanned=scanned,
        )

    def search_single(
        self,
        index: MaterializedCoreIndex,
        query: DepthIntervalQuery,
    ) -> DepthSearchResult:
        """执行单条孔深与岩性检索（batch=1）。"""
        tokens = self._tokenize_query(query.query_text)
        valid_mask = [1] * len(tokens)
        avg_doc_len = self._avg_doc_length(index)
        return self._score_single_row_with_mask(index, query, tokens, valid_mask, avg_doc_len)

    def search_batch(
        self,
        index: MaterializedCoreIndex,
        queries: Sequence[DepthIntervalQuery],
    ) -> DepthSearchBatchResult:
        """执行动态 Padding 批检索并严格保持单条掩码隔离，确保 batch=1 与拼批结果完全一致。"""
        if not queries:
            return DepthSearchBatchResult(
                epoch_id=index.epoch.epoch_id,
                config_digest=index.epoch.config_digest,
                batch_size=0,
                padded_token_width=0,
                results=(),
                empty_query_count=0,
            )

        tokenized_rows = [self._tokenize_query(query.query_text) for query in queries]
        max_width = max((len(row) for row in tokenized_rows), default=0)
        avg_doc_len = self._avg_doc_length(index)

        batch_results: list[DepthSearchResult] = []
        empty_count = 0

        for query, raw_tokens in zip(queries, tokenized_rows):
            pad_len = max_width - len(raw_tokens)
            padded_tokens = list(raw_tokens) + [PAD_TOKEN_SENTINEL] * pad_len
            valid_mask = [1] * len(raw_tokens) + [0] * pad_len
            single_res = self._score_single_row_with_mask(
                index=index,
                query=query,
                padded_tokens=padded_tokens,
                valid_mask=valid_mask,
                avg_doc_len=avg_doc_len,
            )
            if single_res.status != "OK":
                empty_count += 1
            batch_results.append(single_res)

        return DepthSearchBatchResult(
            epoch_id=index.epoch.epoch_id,
            config_digest=index.epoch.config_digest,
            batch_size=len(queries),
            padded_token_width=max_width,
            results=tuple(batch_results),
            empty_query_count=empty_count,
        )
