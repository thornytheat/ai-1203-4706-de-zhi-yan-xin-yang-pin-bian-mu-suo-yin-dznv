"""M4 勘误撤回与世代回滚的数据契约。"""

from __future__ import annotations

from typing import Any, NamedTuple


class ErrataRevertCommand(NamedTuple):
    """勘误撤回指令：指定勘误单号、撤回样品列表与目标安全世代。"""

    errata_id: str
    engineer: str
    reason: str
    retracted_sample_ids: tuple[str, ...]
    target_epoch: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "errata_id": self.errata_id,
            "engineer": self.engineer,
            "reason": self.reason,
            "retracted_sample_ids": list(self.retracted_sample_ids),
            "target_epoch": self.target_epoch,
        }


class ErrataRevertLog(NamedTuple):
    """持久化在 SQLite 中的勘误撤回历史记录。"""

    revert_seq: int
    errata_id: str
    engineer: str
    reason: str
    retracted_sample_ids: tuple[str, ...]
    before_epoch: int
    target_epoch: int
    after_epoch: int
    created_at: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "revert_seq": self.revert_seq,
            "errata_id": self.errata_id,
            "engineer": self.engineer,
            "reason": self.reason,
            "retracted_sample_ids": list(self.retracted_sample_ids),
            "before_epoch": self.before_epoch,
            "target_epoch": self.target_epoch,
            "after_epoch": self.after_epoch,
            "created_at": self.created_at,
        }


class ErrataRevertReceipt(NamedTuple):
    """勘误撤回回滚执行回执。"""

    log: ErrataRevertLog
    restored_sample_ids: tuple[str, ...]
    evicted_cache_count: int
    retracted_row_count: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "log": self.log.as_dict(),
            "restored_sample_count": len(self.restored_sample_ids),
            "restored_sample_ids": list(self.restored_sample_ids),
            "evicted_cache_count": self.evicted_cache_count,
            "retracted_row_count": self.retracted_row_count,
        }
