"""M8 勘误入口与同号补测复录裁定模块。

公开门面同时提供按业务术语命名的别名，便于 CLI/HTTP/测试以不同入口名衔接。
"""

from core_sample_index.errata_entry.contracts import (
    DECISION_RERECORD,
    DECISION_UPHOLD_WITHDRAWAL,
    ErrataAdjudication,
    ErrataEntrySubmission,
    SupplementalMaterial,
    normalize_decision,
)
from core_sample_index.errata_entry.service import ErrataEntryService

# 兼容性别名：同一实现暴露多种符合仓库命名习惯的入口名称
ErrataEntryController = ErrataEntryService
ErrataRerecordService = ErrataEntryService
ErrataRerecordController = ErrataEntryService
SupplementaryRetestService = ErrataEntryService
RetestMaterialService = ErrataEntryService

ErrataSubmission = ErrataEntrySubmission
ErrataSubmitCommand = ErrataEntrySubmission
ErrataEntryCommand = ErrataEntrySubmission
RerecordCommand = ErrataAdjudication
RerecordAdjudication = ErrataAdjudication
AdjudicationCommand = ErrataAdjudication
SupplementaryRetestMaterial = SupplementalMaterial
RetestMaterial = SupplementalMaterial
SupplementMaterial = SupplementalMaterial

__all__ = [
    "ErrataEntryService",
    "ErrataEntryController",
    "ErrataRerecordService",
    "ErrataRerecordController",
    "SupplementaryRetestService",
    "RetestMaterialService",
    "ErrataEntrySubmission",
    "ErrataSubmission",
    "ErrataSubmitCommand",
    "ErrataEntryCommand",
    "SupplementalMaterial",
    "SupplementaryRetestMaterial",
    "RetestMaterial",
    "SupplementMaterial",
    "ErrataAdjudication",
    "RerecordCommand",
    "RerecordAdjudication",
    "AdjudicationCommand",
    "DECISION_RERECORD",
    "DECISION_UPHOLD_WITHDRAWAL",
    "normalize_decision",
]
