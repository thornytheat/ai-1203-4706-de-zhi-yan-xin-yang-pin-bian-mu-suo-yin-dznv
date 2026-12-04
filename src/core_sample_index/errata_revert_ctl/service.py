"""M4 勘误撤回与世代原子回滚控制服务：保证回滚后世代号严格单调递增并触发缓存失效。"""

from __future__ import annotations

import json
from typing import Any

from core_sample_index.core_repository import CoreCatalogStore, now_utc_stamp
from core_sample_index.errata_revert_ctl.contracts import (
    ErrataRevertCommand,
    ErrataRevertLog,
    ErrataRevertReceipt,
)
from core_sample_index.incremental_postings import IncrementalPostingsBuilder
from core_sample_index.lithology_manifest import LithologyManifestService


class ErrataRevertController:
    """负责勘误撤回错编岩芯并原子回退至目标安全世代，同时保证世代编号递增。"""

    def __init__(
        self,
        store: CoreCatalogStore,
        manifest: LithologyManifestService,
        postings: IncrementalPostingsBuilder,
    ) -> None:
        self.store = store
        self.manifest = manifest
        self.postings = postings

    def _to_log(self, row: dict[str, Any]) -> ErrataRevertLog:
        return ErrataRevertLog(
            revert_seq=int(row["revert_seq"]),
            errata_id=str(row["errata_id"]),
            engineer=str(row["engineer"]),
            reason=str(row["reason"]),
            retracted_sample_ids=tuple(json.loads(str(row["retracted_ids_json"]))),
            before_epoch=int(row["before_epoch"]),
            target_epoch=int(row["target_epoch"]),
            after_epoch=int(row["after_epoch"]),
            created_at=str(row["created_at"]),
        )

    def execute_revert(
        self,
        command: ErrataRevertCommand,
        profile: dict[str, Any],
    ) -> ErrataRevertReceipt:
        """执行勘误撤回、恢复目标安全世代样品并签发严格递增的新世代号。"""
        if not command.errata_id.strip():
            raise ValueError("ERRATA_ID_EMPTY")
        if not command.reason.strip():
            raise ValueError("ERRATA_REASON_REQUIRED")
        if not command.retracted_sample_ids:
            raise ValueError("RETRACTED_SAMPLE_IDS_EMPTY")

        live_epoch = self.postings.get_live_epoch()
        if live_epoch is None:
            raise ValueError("NO_LIVE_EPOCH_TO_REVERT")

        target_epoch_rec = self.postings.get_epoch(command.target_epoch)
        if target_epoch_rec is None:
            raise ValueError(f"TARGET_EPOCH_NOT_FOUND:{command.target_epoch}")
        if target_epoch_rec.epoch_id > live_epoch.epoch_id:
            raise ValueError("TARGET_EPOCH_AHEAD_OF_LIVE_EPOCH")

        tombstones = set(live_epoch.tombstones) | set(command.retracted_sample_ids)
        retracted_count = self.manifest.mark_sample_states(command.retracted_sample_ids, "retracted")

        # 从目标安全世代恢复未被撤回的岩芯记录
        restored_ids = [sid for sid in target_epoch_rec.sample_ids if sid not in tombstones]
        if restored_ids:
            self.manifest.mark_sample_states(restored_ids, "active")

        evicted = self.postings.drop_cache()

        note = (
            f"errata={command.errata_id.strip()} revert_to={target_epoch_rec.epoch_id} "
            f"reason={command.reason.strip()}"
        )
        new_index = self.postings.build_and_publish_epoch(
            profile=profile,
            summary_note=note,
            explicit_sample_ids=restored_ids,
            tombstones=sorted(tombstones),
            parent_epoch=live_epoch.epoch_id,
        )
        after_epoch = new_index.epoch.epoch_id
        if after_epoch <= live_epoch.epoch_id:
            raise RuntimeError("EPOCH_MONOTONICITY_BREACH")

        stamp = now_utc_stamp()
        with self.store.write_session() as conn:
            cur = conn.execute(
                """
                INSERT INTO errata_reverts
                (errata_id, engineer, reason, retracted_ids_json,
                 before_epoch, target_epoch, after_epoch, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    command.errata_id.strip(),
                    command.engineer.strip() or "geology_engineer",
                    command.reason.strip(),
                    json.dumps(sorted(command.retracted_sample_ids), ensure_ascii=False),
                    live_epoch.epoch_id,
                    target_epoch_rec.epoch_id,
                    after_epoch,
                    stamp,
                ),
            )
            seq_no = int(cur.lastrowid)

        log = ErrataRevertLog(
            revert_seq=seq_no,
            errata_id=command.errata_id.strip(),
            engineer=command.engineer.strip() or "geology_engineer",
            reason=command.reason.strip(),
            retracted_sample_ids=tuple(sorted(command.retracted_sample_ids)),
            before_epoch=live_epoch.epoch_id,
            target_epoch=target_epoch_rec.epoch_id,
            after_epoch=after_epoch,
            created_at=stamp,
        )
        return ErrataRevertReceipt(
            log=log,
            restored_sample_ids=new_index.epoch.sample_ids,
            evicted_cache_count=evicted,
            retracted_row_count=retracted_count,
        )

    def current_revert_seq(self) -> int:
        """返回当前最新勘误撤回序号（尚无撤回时返回 0）。"""
        row = self.store.query_single("SELECT MAX(revert_seq) AS seq FROM errata_reverts")
        if not row or row["seq"] is None:
            return 0
        return int(row["seq"])

    def list_revert_logs(self) -> list[ErrataRevertLog]:
        """按发生顺序返回全部勘误撤回记录。"""
        return [
            self._to_log(r)
            for r in self.store.query_rows("SELECT * FROM errata_reverts ORDER BY revert_seq ASC")
        ]

    def audit_epoch_monotonicity(self) -> bool:
        """核验全部历史勘误回滚后世代号严格单调递增。"""
        return all(log.after_epoch > log.before_epoch for log in self.list_revert_logs())
