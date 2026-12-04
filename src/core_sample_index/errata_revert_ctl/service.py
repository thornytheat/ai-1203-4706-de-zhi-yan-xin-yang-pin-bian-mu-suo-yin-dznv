"""M4 勘误撤回与世代原子回滚控制服务：保证回滚后世代号严格单调递增并触发缓存失效。"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable

from core_sample_index.core_repository import CoreCatalogStore, now_utc_stamp
from core_sample_index.errata_revert_ctl.contracts import (
    ErrataRevertCommand,
    ErrataRevertLog,
    ErrataRevertReceipt,
)
from core_sample_index.incremental_postings import IncrementalPostingsBuilder
from core_sample_index.lithology_manifest import LithologyManifestService


def digest_errata_command(command: ErrataRevertCommand) -> str:
    """对勘误指令的规范化内容生成摘要，用于超时重试识别同一勘误单。"""
    canonical = {
        "errata_id": command.errata_id.strip(),
        "engineer": command.engineer.strip(),
        "reason": command.reason.strip(),
        "retracted_sample_ids": sorted(str(sid) for sid in command.retracted_sample_ids),
        "target_epoch": int(command.target_epoch),
    }
    encoded = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def receipt_to_json(receipt: ErrataRevertReceipt) -> str:
    """将首次撤回回执序列化为可原样重放的 JSON。"""
    return json.dumps(receipt.as_dict(), ensure_ascii=False, sort_keys=True)


def receipt_from_json(raw: str) -> ErrataRevertReceipt:
    """从幂等台账中的首次回执 JSON 还原等价回执对象。"""
    data = json.loads(raw)
    log_data = data["log"]
    log = ErrataRevertLog(
        revert_seq=int(log_data["revert_seq"]),
        errata_id=str(log_data["errata_id"]),
        engineer=str(log_data["engineer"]),
        reason=str(log_data["reason"]),
        retracted_sample_ids=tuple(str(sid) for sid in log_data["retracted_sample_ids"]),
        before_epoch=int(log_data["before_epoch"]),
        target_epoch=int(log_data["target_epoch"]),
        after_epoch=int(log_data["after_epoch"]),
        created_at=str(log_data["created_at"]),
    )
    return ErrataRevertReceipt(
        log=log,
        restored_sample_ids=tuple(str(sid) for sid in data.get("restored_sample_ids", ())),
        evicted_cache_count=int(data.get("evicted_cache_count", 0)),
        retracted_row_count=int(data.get("retracted_row_count", 0)),
    )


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

    def validate_command(self, command: ErrataRevertCommand) -> None:
        """校验勘误指令字段与目标世代合法性；供勘误入口在联合提交前预检。"""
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

    def lookup_idempotent(self, command: ErrataRevertCommand) -> dict[str, Any] | None:
        """查询同一勘误单的首次执行结果；内容不一致时抛出幂等冲突。"""
        errata_id = command.errata_id.strip()
        row = self.store.query_single(
            "SELECT request_digest, receipt_json, lineage_event_id "
            "FROM errata_revert_idempotency WHERE errata_id = ?",
            (errata_id,),
        )
        if row is None:
            return None
        request_digest = digest_errata_command(command)
        if str(row["request_digest"]) != request_digest:
            raise ValueError(f"ERRATA_IDEMPOTENCY_CONFLICT:{errata_id}")
        return {
            "receipt": receipt_from_json(str(row["receipt_json"])),
            "lineage_event_id": str(row["lineage_event_id"] or "") or None,
        }

    def attach_lineage_event(self, errata_id: str, lineage_event_id: str) -> None:
        """把首次执行对应的谱系事件 ID 回填到幂等台账，供超时重试原样返回。"""
        with self.store.write_session() as conn:
            conn.execute(
                "UPDATE errata_revert_idempotency SET lineage_event_id = ? WHERE errata_id = ?",
                (lineage_event_id, errata_id.strip()),
            )

    def execute_revert(
        self,
        command: ErrataRevertCommand,
        profile: dict[str, Any],
        extra_live_ids: Iterable[str] = (),
    ) -> ErrataRevertReceipt:
        """执行勘误撤回、恢复目标安全世代样品并签发严格递增的新世代号。

        同一 ``errata_id`` 的超时重试直接返回首次回执：不新增 errata_reverts
        撤回记录，也不签发新世代。``extra_live_ids`` 用于勘误入口把同批联合
        提交的增量入库样品并入本次唯一生效世代。
        """
        self.validate_command(command)

        prior = self.lookup_idempotent(command)
        if prior is not None:
            return prior["receipt"]

        errata_id = command.errata_id.strip()
        request_digest = digest_errata_command(command)
        live_epoch = self.postings.get_live_epoch()
        assert live_epoch is not None  # validate_command 已确保
        target_epoch_rec = self.postings.get_epoch(command.target_epoch)
        assert target_epoch_rec is not None

        tombstones = set(live_epoch.tombstones) | set(command.retracted_sample_ids)
        retracted_count = self.manifest.mark_sample_states(command.retracted_sample_ids, "retracted")

        # 从目标安全世代恢复未被撤回的岩芯记录，并按目标世代冻结快照还原岩性/孔深，
        # 保证回退后呈现的就是当时的编目记录。
        restored_ids = [sid for sid in target_epoch_rec.sample_ids if sid not in tombstones]
        target_snapshot_rows = [
            row
            for row in self.postings.get_epoch_snapshot_rows(target_epoch_rec.epoch_id)
            if row.sample_id in set(restored_ids)
        ]
        if target_snapshot_rows:
            self.manifest.restore_sample_records(target_snapshot_rows)
        if restored_ids:
            self.manifest.mark_sample_states(restored_ids, "active")

        # 联合提交的增量样品并入本次世代；已进入 Tombstone 的 ID 不得复活。
        combined_ids = tuple(
            dict.fromkeys([*restored_ids, *[str(sid) for sid in extra_live_ids]])
        )
        publish_ids = tuple(sid for sid in combined_ids if sid not in tombstones)

        evicted = self.postings.drop_cache()

        note = (
            f"errata={errata_id} revert_to={target_epoch_rec.epoch_id} "
            f"reason={command.reason.strip()}"
        )
        new_index = self.postings.build_and_publish_epoch(
            profile=profile,
            summary_note=note,
            explicit_sample_ids=publish_ids,
            tombstones=sorted(tombstones),
            parent_epoch=live_epoch.epoch_id,
        )
        after_epoch = new_index.epoch.epoch_id
        if after_epoch <= live_epoch.epoch_id:
            raise RuntimeError("EPOCH_MONOTONICITY_BREACH")

        stamp = now_utc_stamp()
        log = ErrataRevertLog(
            revert_seq=0,
            errata_id=errata_id,
            engineer=command.engineer.strip() or "geology_engineer",
            reason=command.reason.strip(),
            retracted_sample_ids=tuple(sorted(command.retracted_sample_ids)),
            before_epoch=live_epoch.epoch_id,
            target_epoch=target_epoch_rec.epoch_id,
            after_epoch=after_epoch,
            created_at=stamp,
        )
        receipt = ErrataRevertReceipt(
            log=log,
            restored_sample_ids=new_index.epoch.sample_ids,
            evicted_cache_count=evicted,
            retracted_row_count=retracted_count,
        )

        with self.store.write_session() as conn:
            cur = conn.execute(
                """
                INSERT INTO errata_reverts
                (errata_id, engineer, reason, retracted_ids_json,
                 before_epoch, target_epoch, after_epoch, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    errata_id,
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
            final_log = ErrataRevertLog(
                revert_seq=seq_no,
                errata_id=log.errata_id,
                engineer=log.engineer,
                reason=log.reason,
                retracted_sample_ids=log.retracted_sample_ids,
                before_epoch=log.before_epoch,
                target_epoch=log.target_epoch,
                after_epoch=log.after_epoch,
                created_at=log.created_at,
            )
            final_receipt = ErrataRevertReceipt(
                log=final_log,
                restored_sample_ids=receipt.restored_sample_ids,
                evicted_cache_count=receipt.evicted_cache_count,
                retracted_row_count=receipt.retracted_row_count,
            )
            conn.execute(
                """
                INSERT INTO errata_revert_idempotency
                (errata_id, request_digest, receipt_json, lineage_event_id, created_at)
                VALUES (?, ?, ?, '', ?)
                """,
                (errata_id, request_digest, receipt_to_json(final_receipt), stamp),
            )

        return final_receipt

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
