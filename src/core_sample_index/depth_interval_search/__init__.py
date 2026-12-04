"""M5 半开孔深区间检索、批不变打分与空集安全返回模块。"""

from core_sample_index.depth_interval_search.contracts import (
    DepthCoverageReport,
    DepthIntervalQuery,
    DepthSearchBatchResult,
    DepthSearchCandidate,
    DepthSearchResult,
)
from core_sample_index.depth_interval_search.service import (
    DepthIntervalSearcher,
    compute_half_open_overlap,
    depth_point_in_interval,
    partition_depth_coverage,
)

__all__ = [
    "DepthCoverageReport",
    "DepthIntervalQuery",
    "DepthIntervalSearcher",
    "DepthSearchBatchResult",
    "DepthSearchCandidate",
    "DepthSearchResult",
    "compute_half_open_overlap",
    "depth_point_in_interval",
    "partition_depth_coverage",
]
