"""M8 勘误复录模块（``errata_entry`` 的复录主题命名兼容门面）。"""

from core_sample_index.errata_entry import (
    DECISION_RERECORD,
    DECISION_UPHOLD_WITHDRAWAL,
    AdjudicationCommand,
    ErrataAdjudication,
    ErrataRerecordController,
    ErrataRerecordService,
    RerecordAdjudication,
    RerecordCommand,
    SupplementaryRetestMaterial,
)
from core_sample_index.errata_entry.contracts import (
    ErrataAdjudication as RerecordDecision,
)
from core_sample_index.errata_entry.service import ErrataEntryService

__all__ = [
    "ErrataEntryService",
    "ErrataRerecordService",
    "ErrataRerecordController",
    "RerecordCommand",
    "RerecordDecision",
    "RerecordAdjudication",
    "AdjudicationCommand",
    "ErrataAdjudication",
    "SupplementaryRetestMaterial",
    "DECISION_RERECORD",
    "DECISION_UPHOLD_WITHDRAWAL",
]
