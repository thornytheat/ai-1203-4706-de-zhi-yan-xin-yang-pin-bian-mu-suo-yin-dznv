"""M6 数值稳定岩性重排与多指标评估单元测试（覆盖 TRAP-31、TRAP-43、TRAP-53）。"""

from __future__ import annotations

import decimal
import math
import unittest

from core_sample_index.depth_interval_search import (
    DepthSearchBatchResult,
    DepthSearchCandidate,
    DepthSearchResult,
)
from core_sample_index.mineral_rerank_eval import (
    MineralRerankEvaluator,
    RerankedCoreItem,
    RerankedCoreResult,
    evaluate_ranking_batch,
    stable_logsumexp,
    stable_softmax,
)


def _candidate(sample_id: str, lexical: float, overlap_ratio: float, recovery: float, mineral_hits: tuple[str, ...]):
    return DepthSearchCandidate(
        sample_id=sample_id,
        borehole_id="ZK-204",
        top_m=100.0,
        bottom_m=200.0,
        lithology="硅化花岗闪长岩",
        minerals=("黄铜矿", "石英"),
        bulk_density=2.78,
        recovery_pct=recovery,
        description="测试候选岩芯",
        batch_code="B-2026-01",
        overlap_m=100.0 * overlap_ratio,
        overlap_ratio=overlap_ratio,
        lexical_score=lexical,
        mineral_hits=mineral_hits,
        matched_terms=("黄铜", "石英"),
    )


class TestMineralRerankEval(unittest.TestCase):
    """验证极端 Logits 数值稳定、空正样本安全评估以及批不变重排。"""

    def test_trap31_extreme_logits_plus_minus_500_no_overflow_or_nan(self) -> None:
        # TRAP-31: 含 ±500 甚至 ±800 极端 Logits 绝不出现 NaN/Inf，且概率和严格为 1.0
        extreme_logits = [800.0, 799.2, -500.0, -800.0, 500.0]
        probs, lse = stable_softmax(extreme_logits, temperature=1.0)
        self.assertTrue(math.isfinite(lse))
        for prob in probs:
            self.assertTrue(math.isfinite(prob))
            self.assertGreaterEqual(prob, 0.0)
            self.assertLessEqual(prob, 1.0)
        self.assertAlmostEqual(sum(probs), 1.0, places=9)
        self.assertGreater(probs[0], probs[1])
        self.assertEqual(probs[3], 0.0)

        neg_logits = [-500.0, -501.0, -502.5]
        neg_probs, neg_lse = stable_softmax(neg_logits, temperature=1.0)
        self.assertTrue(math.isfinite(neg_lse))
        self.assertAlmostEqual(sum(neg_probs), 1.0, places=9)

    def test_trap31_stable_logsumexp_matches_high_precision_decimal(self) -> None:
        # TRAP-31: 与 Decimal 高精度参考计算对照误差 <1e-6
        logits = [500.0, 498.5, 497.0, -500.0]
        temperature = 1.25
        lse_val = stable_logsumexp(logits, temperature=temperature)
        probs, _ = stable_softmax(logits, temperature=temperature)

        with decimal.localcontext() as ctx:
            ctx.prec = 80
            temp_d = decimal.Decimal(str(temperature))
            scaled_d = [decimal.Decimal(str(val)) / temp_d for val in logits]
            peak_d = max(scaled_d)
            exp_d = [(val - peak_d).exp() for val in scaled_d]
            sum_d = sum(exp_d)
            ref_lse = float(peak_d + sum_d.ln())
            ref_probs = [float(val / sum_d) for val in exp_d]

        self.assertLess(abs(lse_val - ref_lse), 1e-6)
        for prob_val, ref_prob in zip(probs, ref_probs):
            self.assertLess(abs(prob_val - ref_prob), 1e-6)

    def test_trap43_empty_positive_and_zero_hit_evaluation_no_zero_division(self) -> None:
        # TRAP-43: 混合有效查询、空正样本查询与空命中查询时绝不除零崩溃，准确报告计数与状态
        item_a = RerankedCoreItem(
            1, "CORE-A", "ZK-204", 0.0, 50.0, "花岗岩", ("石英",), 2.7, 96.0, 50.0, 1.0, 5.2, 0.7, ("石英",), ("石英",)
        )
        item_b = RerankedCoreItem(
            2, "CORE-B", "ZK-204", 50.0, 100.0, "板岩", ("黄铁矿",), 2.7, 92.0, 50.0, 1.0, 3.1, 0.3, (), ("板岩",)
        )
        results = [
            RerankedCoreResult("Q-VALID", 1, "cfg1", "OK", "", 5.5, (item_a, item_b)),
            RerankedCoreResult("Q-NOPOS", 1, "cfg1", "OK", "", 5.5, (item_a,)),
            RerankedCoreResult("Q-NOHIT", 1, "cfg1", "EMPTY_RESULT", "NO_DEPTH_OR_TERM_MATCH", None, ()),
        ]
        relevance = {
            "Q-VALID": ["CORE-A"],
            "Q-NOPOS": [],
            "Q-NOHIT": ["CORE-Z"],
        }
        report = evaluate_ranking_batch(results, relevance, cutoff_k=5)
        self.assertEqual(report.status, "PARTIAL_EMPTY_POSITIVES")
        self.assertEqual(report.total_queries, 3)
        self.assertEqual(report.evaluated_queries, 2)
        self.assertEqual(report.empty_positive_queries, 1)
        self.assertEqual(report.empty_hit_queries, 1)
        self.assertAlmostEqual(report.macro_ndcg, 0.5, places=6)
        self.assertAlmostEqual(report.macro_pr_auc, 0.5, places=6)
        status_by_id = {m.query_id: m.status for m in report.per_query}
        self.assertEqual(status_by_id["Q-NOPOS"], "NO_POSITIVE_LABELS")
        self.assertEqual(status_by_id["Q-NOHIT"], "EMPTY_PREDICTION")

    def test_trap43_all_empty_positives_bucket_status_no_fake_high_score(self) -> None:
        # TRAP-43: 全负样本桶下禁止返回虚假高分，显式返回 ALL_EMPTY_POSITIVES 且指标归零
        empty_res = [
            RerankedCoreResult("Q-NEG-1", 1, "cfg1", "EMPTY_RESULT", "NO_DEPTH_OR_TERM_MATCH", None, ()),
            RerankedCoreResult("Q-NEG-2", 1, "cfg1", "EMPTY_RESULT", "NO_DEPTH_OR_TERM_MATCH", None, ()),
        ]
        report = evaluate_ranking_batch(empty_res, {"Q-NEG-1": [], "Q-NEG-2": []}, cutoff_k=5)
        self.assertEqual(report.status, "ALL_EMPTY_POSITIVES")
        self.assertEqual(report.evaluated_queries, 0)
        self.assertEqual(report.empty_positive_queries, 2)
        self.assertEqual(report.macro_ndcg, 0.0)
        self.assertEqual(report.micro_f1, 0.0)

    def test_trap53_rerank_batch_invariance_matches_single_queries(self) -> None:
        # TRAP-53: 变长候选拼批重排与单条重排的 confidence 与 log_normalizer 误差 <1e-6
        reranker = MineralRerankEvaluator({"temperature": 1.2, "top_n": 6})
        r1 = DepthSearchResult(
            "R1", 1, "cfg", "OK", "", ("黄铜",), (_candidate("S1", 2.5, 0.8, 95.0, ("黄铜矿",)),), 1
        )
        r2 = DepthSearchResult(
            "R2",
            1,
            "cfg",
            "OK",
            "",
            ("石英", "黄铜"),
            (
                _candidate("S1", 2.1, 1.0, 98.0, ("黄铜矿", "石英")),
                _candidate("S2", 1.8, 0.5, 92.0, ("石英",)),
                _candidate("S3", 0.9, 0.3, 88.0, ()),
            ),
            3,
        )
        r3 = DepthSearchResult("R3", 1, "cfg", "EMPTY_RESULT", "NO_DEPTH_OR_TERM_MATCH", (), (), 0)

        singles = [reranker.rerank_single(res) for res in (r1, r2, r3)]
        batch_input = DepthSearchBatchResult(1, "cfg", 3, 2, (r1, r2, r3), 1)
        batched = reranker.rerank_batch(batch_input)

        self.assertEqual(batched.padded_candidate_width, 3)
        for s_res, b_res in zip(singles, batched.results):
            self.assertEqual(s_res.status, b_res.status)
            if s_res.log_normalizer is not None and b_res.log_normalizer is not None:
                self.assertLess(abs(s_res.log_normalizer - b_res.log_normalizer), 1e-6)
            for s_item, b_item in zip(s_res.items, b_res.items):
                self.assertEqual(s_item.sample_id, b_item.sample_id)
                self.assertLess(abs(s_item.confidence - b_item.confidence), 1e-6)

    def test_rerank_temperature_and_mineral_weights_adjust_confidence(self) -> None:
        c1 = _candidate("S-HIGH", 3.0, 1.0, 98.0, ("黄铜矿", "辉钼矿"))
        c2 = _candidate("S-LOW", 1.0, 0.4, 90.0, ())
        search_res = DepthSearchResult("Q1", 1, "cfg", "OK", "", ("黄铜",), (c1, c2), 2)

        sharp = MineralRerankEvaluator({"temperature": 0.5, "top_n": 5}).rerank_single(search_res)
        smooth = MineralRerankEvaluator({"temperature": 4.0, "top_n": 5}).rerank_single(search_res)
        self.assertEqual(sharp.items[0].sample_id, "S-HIGH")
        self.assertGreater(sharp.items[0].confidence, smooth.items[0].confidence)

    def test_non_finite_logit_or_invalid_temperature_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            stable_logsumexp([1.0, float("nan")])
        with self.assertRaises(ValueError):
            stable_softmax([1.0, 2.0], temperature=0.0)


if __name__ == "__main__":
    unittest.main()
