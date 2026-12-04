"""M2 岩芯清单持久化的数据契约定义。"""

from __future__ import annotations

from typing import Any, NamedTuple


class ManifestSampleRow(NamedTuple):
    """落库后的岩芯清单记录，包含乐观锁版本号 row_version。"""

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
    state: str
    row_version: int
    updated_at: str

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
            "state": self.state,
            "row_version": self.row_version,
            "updated_at": self.updated_at,
        }


class OptimisticLockConflict(NamedTuple):
    """陈旧提交被乐观锁拒绝时的冲突诊断信息。"""

    sample_id: str
    expected_version: int
    actual_version: int
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "expected_version": self.expected_version,
            "actual_version": self.actual_version,
            "reason": self.reason,
        }


class ManifestCommitReport(NamedTuple):
    """批量写入或版本受控更新岩芯清单的回执。"""

    inserted_ids: tuple[str, ...]
    updated_ids: tuple[str, ...]
    lock_conflicts: tuple[OptimisticLockConflict, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "inserted_count": len(self.inserted_ids),
            "updated_count": len(self.updated_ids),
            "conflict_count": len(self.lock_conflicts),
            "inserted_ids": list(self.inserted_ids),
            "updated_ids": list(self.updated_ids),
            "lock_conflicts": [c.as_dict() for c in self.lock_conflicts],
        }
