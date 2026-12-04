"""M8 勘误入口服务：联合提交、同号补测到库、原号谱系追踪与复录裁定绑定。

设计要点：
- 勘误单以 ``errata_id`` 为幂等键：联合提交重试原样返回首次结果，不新增世代/撤回记录；
- 同号补测件既登记证据台账（沿原号可追），也作为带 lineage 标签的新证据记录进入检索；
- 裁定 ``RERECORD`` 时生成复录记录并写入 ``sample_number_bindings``，明确原号关联到哪份记录；
- 所有跨表状态落 SQLite，关键裁定与到库事件写入 M7 谱系原子快照。
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

from core_sample_index.borehole_record_clean import BoreholeRecordCleaner, CleanedCoreSample
from core_sample_index.core_repository import CoreCatalogStore, now_utc_stamp
from core_sample_index.errata_entry.contracts import (
    DECISION_RERECORD,
    DECISION_UPHOLD_WITHDRAWAL,
    ErrataAdjudication,
    ErrataEntrySubmission,
    SupplementalMaterial,
    canonical_digest,
)
from core_sample_index.errata_revert_ctl import ErrataRevertController
from core_sample_index.incremental_postings import IncrementalPostingsBuilder, digest_rerank_profile
from core_sample_index.lithology_manifest import LithologyManifestService


class ErrataEntryService:
    """勘误入口编排：把 M4 撤回控制、M2 清单、M3 世代与 M7 谱系串成补测-复录闭环。"""

    def __init__(
        self,
        store: CoreCatalogStore,
        manifest: LithologyManifestService,
        postings: IncrementalPostingsBuilder,
        revert_ctl: ErrataRevertController | None = None,
        cleaner: BoreholeRecordCleaner | None = None,
        lineage: Any | None = None,
    ) -> None:
        self.store = store
        self.manifest = manifest
        self.postings = postings
        self.revert_ctl = revert_ctl or ErrataRevertController(store, manifest, postings)
        self.cleaner = cleaner or BoreholeRecordCleaner()
        self.lineage = lineage

    # ------------------------------------------------------------------
    # 勘误入口联合提交（增量入库 + 勘误撤回，一次调用、一个新生效世代）
    # ------------------------------------------------------------------

    def submit(self, submission: ErrataEntrySubmission, profile: Mapping[str, Any]) -> dict[str, Any]:
        """受理勘误单：清洗并入库同批增量记录，执行撤回，登记案件与首次结果。"""
        if not submission.errata_id.strip():
            raise ValueError("ERRATA_ID_EMPTY")
        digest = submission.digest()

        existing = self.store.query_single(
            "SELECT request_digest, first_result_json FROM errata_cases WHERE errata_id = ?",
            (submission.errata_id.strip(),),
        )
        if existing is not None:
            if str(existing["request_digest"]) != digest:
                raise ValueError(
                    f"ERRATA_SUBMISSION_IDEMPOTENCY_CONFLICT:{submission.errata_id.strip()}"
                )
            first = json.loads(str(existing["first_result_json"]))
            first["idempotent_replay"] = True
            return first

        live_epoch = self.postings.get_live_epoch()
        command = submission.to_revert_command(live_epoch_id=live_epoch.epoch_id if live_epoch else None)
        # 预检勘误指令（字段/世代合法性），失败时在任何入库写入之前抛出
        self.revert_ctl.validate_command(command)

        cleaning = self.cleaner.clean_batch(submission.records)
        commit_report = self.manifest.commit_samples(
            cleaning.cleaned,
            expected_versions=submission.expected_versions,
        )

        extra_ids = tuple(commit_report.inserted_ids) + tuple(commit_report.updated_ids)
        receipt = self.revert_ctl.execute_revert(command, profile=dict(profile), extra_live_ids=extra_ids)

        cfg_digest = digest_rerank_profile(dict(profile))
        lineage_event_id: str | None = None
        snapshot_file = ""
        if self.lineage is not None:
            event_entry = self.lineage.record_revert_event(receipt=receipt, config_digest=cfg_digest)
            lineage_event_id = event_entry.event_id
            snapshot_file = event_entry.snapshot_file
            self.revert_ctl.attach_lineage_event(submission.errata_id.strip(), lineage_event_id)

        after_epoch = self.postings.get_epoch(receipt.log.after_epoch)
        result: dict[str, Any] = {
            "idempotent_replay": False,
            "submission": submission.as_dict(),
            "cleaning": cleaning.as_dict(),
            "commit": commit_report.as_dict(),
            "receipt": receipt.as_dict(),
            "epoch": after_epoch.as_dict() if after_epoch is not None else None,
            "lineage_event_id": lineage_event_id,
            "snapshot_file": snapshot_file,
            "case": None,
        }
        stamp = now_utc_stamp()
        with self.store.write_session() as conn:
            conn.execute(
                """
                INSERT INTO errata_cases
                (errata_id, idempotency_key, engineer, reason, retracted_ids_json,
                 target_epoch, status, request_digest, revert_seq, before_epoch,
                 after_epoch, first_result_json, decision, decision_reason, adjudicator,
                 decided_at, basis_material_ids_json, rerecorded_sample_id,
                 created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 'SUBMITTED', ?, ?, ?, ?, ?, NULL, '', '', '', '[]', NULL, ?, ?)
                """,
                (
                    submission.errata_id.strip(),
                    submission.idempotency_key.strip() or submission.errata_id.strip(),
                    submission.engineer,
                    submission.reason,
                    json.dumps(list(command.retracted_sample_ids), ensure_ascii=False),
                    command.target_epoch,
                    digest,
                    receipt.log.revert_seq,
                    receipt.log.before_epoch,
                    receipt.log.after_epoch,
                    json.dumps(result, ensure_ascii=False),
                    stamp,
                    stamp,
                ),
            )
        # 案件行落库后补全聚合视图，并把完整首次结果回写幂等快照，保证重试原样返回
        result["case"] = self.get_case(submission.errata_id.strip())
        with self.store.write_session() as conn:
            conn.execute(
                "UPDATE errata_cases SET first_result_json = ? WHERE errata_id = ?",
                (json.dumps(result, ensure_ascii=False), submission.errata_id.strip()),
            )
        return result

    def submit_dict(self, body: Mapping[str, Any], profile: Mapping[str, Any]) -> dict[str, Any]:
        return self.submit(ErrataEntrySubmission.from_dict(body), profile)

    # ------------------------------------------------------------------
    # 同号补测件到库：证据登记 + 新证据记录入检索
    # ------------------------------------------------------------------

    def receive_materials(self, raw_materials: Sequence[Mapping[str, Any]], profile: Mapping[str, Any]) -> dict[str, Any]:
        """登记一批同号补测件，清洗后作为证据型样品入库并发布新世代。"""
        materials = [SupplementalMaterial.from_raw(raw) for raw in raw_materials if isinstance(raw, Mapping)]
        if not materials:
            raise ValueError("SUPPLEMENTAL_MATERIALS_EMPTY")

        existing_ids = {
            str(row["material_id"])
            for row in self.store.query_rows("SELECT material_id FROM supplemental_materials")
        }
        new_materials = [mat for mat in materials if mat.material_id and mat.material_id not in existing_ids]
        replayed_ids = [mat.material_id for mat in materials if mat.material_id in existing_ids]

        if not new_materials:
            return {
                "idempotent_replay": True,
                "received": [self.get_material(mat.material_id) for mat in materials],
                "replayed_material_ids": replayed_ids,
                "cleaning": {"cleaned_count": 0, "quarantined_count": 0, "cleaned": [], "quarantined": []},
                "commit": None,
                "epoch": None,
                "lineage_event_id": None,
                "snapshot_file": None,
            }

        catalog_raw_records: list[dict[str, Any]] = []
        for mat in new_materials:
            if not mat.material_id:
                raise ValueError("SUPPLEMENTAL_MATERIAL_ID_REQUIRED")
            if not mat.original_sample_id:
                raise ValueError(f"ORIGINAL_SAMPLE_ID_REQUIRED:{mat.material_id}")
            catalog_raw_records.append(
                {
                    "sample_id": mat.catalog_sample_id or mat.material_id,
                    "borehole_id": mat.borehole_id,
                    "top_m": mat.top_m if mat.top_m is not None else "",
                    "bottom_m": mat.bottom_m if mat.bottom_m is not None else "",
                    "lithology": mat.lithology,
                    "minerals": list(mat.minerals),
                    "bulk_density": mat.bulk_density or 2.65,
                    "recovery_pct": mat.recovery_pct or 95.0,
                    "description": mat.assay_summary or mat.lithology,
                    "batch_code": mat.batch_code,
                }
            )

        cleaning = self.cleaner.clean_batch(catalog_raw_records)
        cleaned_by_catalog_id = {item.sample_id: item for item in cleaning.cleaned}
        commit_report = self.manifest.commit_samples(cleaning.cleaned)

        stamp = now_utc_stamp()
        received_dicts: list[dict[str, Any]] = []
        with self.store.write_session() as conn:
            for mat in new_materials:
                cleaned = cleaned_by_catalog_id.get(mat.catalog_sample_id or mat.material_id)
                top = cleaned.top_m if cleaned is not None else mat.top_m
                bottom = cleaned.bottom_m if cleaned is not None else mat.bottom_m
                lithology = cleaned.lithology if cleaned is not None else mat.lithology
                minerals = list(cleaned.minerals) if cleaned is not None else list(mat.minerals)
                arrived_at = mat.arrived_at or stamp
                conn.execute(
                    """
                    INSERT INTO supplemental_materials
                    (material_id, original_sample_id, errata_id, catalog_sample_id,
                     borehole_id, top_m, bottom_m, lithology, minerals_json,
                     assay_summary, test_report_no, batch_code, evidence_kind,
                     arrived_at, payload_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        mat.material_id,
                        mat.original_sample_id,
                        mat.errata_id,
                        mat.catalog_sample_id or mat.material_id,
                        mat.borehole_id or (cleaned.borehole_id if cleaned is not None else ""),
                        top if top is not None else 0.0,
                        bottom if bottom is not None else 0.0,
                        lithology,
                        json.dumps(minerals, ensure_ascii=False),
                        mat.assay_summary,
                        mat.test_report_no,
                        mat.batch_code,
                        mat.evidence_kind,
                        arrived_at,
                        json.dumps(mat.payload, ensure_ascii=False, default=str),
                    ),
                )
                received_dicts.append(
                    {
                        **mat.as_dict(),
                        "top_m": top,
                        "bottom_m": bottom,
                        "lithology": lithology,
                        "minerals": minerals,
                        "arrived_at": arrived_at,
                        "catalog_indexed": cleaned is not None,
                    }
                )

        published = None
        lineage_event_id: str | None = None
        snapshot_file = ""
        if commit_report.inserted_ids or commit_report.updated_ids or self.postings.get_live_epoch() is None:
            published = self.postings.build_and_publish_epoch(
                profile=dict(profile),
                summary_note=f"supplement_arrival:{len(received_dicts)}_pieces",
            )
            if self.lineage is not None:
                event = self.lineage.record_custom_event(
                    event_kind="SUPPLEMENT_ARRIVAL",
                    epoch_id=published.epoch.epoch_id,
                    revert_seq=self.revert_ctl.current_revert_seq(),
                    config_digest=published.epoch.config_digest,
                    query_summary=(
                        f"supplement_arrival pieces={len(received_dicts)} "
                        f"originals={sorted({m.original_sample_id for m in new_materials})}"
                    ),
                    payload={
                        "materials": received_dicts,
                        "commit": commit_report.as_dict(),
                        "cleaning": cleaning.as_dict(),
                    },
                    hit_count=len(received_dicts),
                )
                lineage_event_id = event.event_id
                snapshot_file = event.snapshot_file

        return {
            "idempotent_replay": False,
            "received": received_dicts,
            "replayed_material_ids": replayed_ids,
            "cleaning": cleaning.as_dict(),
            "commit": commit_report.as_dict(),
            "epoch": published.as_summary() if published is not None else None,
            "lineage_event_id": lineage_event_id,
            "snapshot_file": snapshot_file,
        }

    def list_materials(
        self,
        original_sample_id: str | None = None,
        errata_id: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if original_sample_id:
            clauses.append("original_sample_id = ?")
            params.append(original_sample_id.strip())
        if errata_id:
            clauses.append("errata_id = ?")
            params.append(errata_id.strip())
        sql = "SELECT * FROM supplemental_materials"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY arrived_at ASC, rowid ASC"
        return [self._material_row_to_dict(row) for row in self.store.query_rows(sql, tuple(params))]

    def get_material(self, material_id: str) -> dict[str, Any] | None:
        row = self.store.query_single(
            "SELECT * FROM supplemental_materials WHERE material_id = ?",
            (material_id.strip(),),
        )
        return self._material_row_to_dict(row) if row is not None else None

    @staticmethod
    def _material_row_to_dict(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "material_id": str(row["material_id"]),
            "original_sample_id": str(row["original_sample_id"]),
            "errata_id": str(row["errata_id"]),
            "catalog_sample_id": str(row["catalog_sample_id"]),
            "borehole_id": str(row["borehole_id"]),
            "top_m": float(row["top_m"]),
            "bottom_m": float(row["bottom_m"]),
            "lithology": str(row["lithology"]),
            "minerals": list(json.loads(str(row["minerals_json"]))),
            "assay_summary": str(row["assay_summary"]),
            "test_report_no": str(row["test_report_no"]),
            "batch_code": str(row["batch_code"]),
            "evidence_kind": str(row["evidence_kind"]),
            "arrived_at": str(row["arrived_at"]),
        }

    # ------------------------------------------------------------------
    # 沿原号追溯：旧样 / 撤回记录 / 补测来件 / 裁定 / 绑定 的完整链条
    # ------------------------------------------------------------------

    def trace_original_number(self, original_sample_id: str) -> dict[str, Any]:
        """沿原号聚合旧样品、世代快照、勘误撤回、补测件、裁定与原号绑定。"""
        original_id = original_sample_id.strip()
        if not original_id:
            raise ValueError("ORIGINAL_SAMPLE_ID_REQUIRED")

        original_row = self.manifest.fetch_sample(original_id)

        snapshot_rows = self.store.query_rows(
            "SELECT epoch_id, record_json, frozen_at FROM sample_epoch_snapshots "
            "WHERE sample_id = ? ORDER BY epoch_id ASC",
            (original_id,),
        )
        epoch_history: list[dict[str, Any]] = []
        for item in snapshot_rows:
            record = self.manifest.row_from_dict(json.loads(str(item["record_json"])))
            epoch_rec = self.postings.get_epoch(int(item["epoch_id"]))
            epoch_history.append(
                {
                    "epoch_id": int(item["epoch_id"]),
                    "frozen_at": str(item["frozen_at"]),
                    "is_live": bool(epoch_rec.is_live) if epoch_rec else False,
                    "summary_note": epoch_rec.summary_note if epoch_rec else "",
                    "in_tombstones": bool(epoch_rec and original_id in epoch_rec.tombstones),
                    "record_at_epoch": record.as_dict(),
                }
            )

        revert_records = [
            log.as_dict()
            for log in self.revert_ctl.list_revert_logs()
            if original_id in log.retracted_sample_ids
        ]

        cases = [
            self.get_case(row["errata_id"])
            for row in self.store.query_rows(
                "SELECT errata_id FROM errata_cases ORDER BY rowid ASC"
            )
            if self._case_retracts(row["errata_id"], original_id)
        ]
        cases = [case for case in cases if case is not None]

        materials = self.list_materials(original_sample_id=original_id)
        decisions = [
            self._decision_row_to_dict(row)
            for row in self.store.query_rows(
                "SELECT * FROM errata_decisions WHERE original_sample_id = ? ORDER BY decision_id ASC",
                (original_id,),
            )
        ]
        bindings = [
            self._binding_row_to_dict(row)
            for row in self.store.query_rows(
                "SELECT * FROM sample_number_bindings WHERE original_sample_id = ? ORDER BY binding_id ASC",
                (original_id,),
            )
        ]
        current_binding = next((binding for binding in bindings if binding["is_current"]), None)

        chain: list[dict[str, Any]] = []
        if original_row is not None:
            chain.append(
                {
                    "stage": "ORIGINAL_CATALOG_RECORD",
                    "at": original_row.updated_at,
                    "sample_id": original_id,
                    "state": original_row.state,
                    "row_version": original_row.row_version,
                    "detail": f"原号当前清单状态={original_row.state}，版本={original_row.row_version}",
                }
            )
        for item in epoch_history:
            chain.append(
                {
                    "stage": "EPOCH_FROZEN_RECORD",
                    "at": item["frozen_at"],
                    "epoch_id": item["epoch_id"],
                    "sample_id": original_id,
                    "lithology": item["record_at_epoch"]["lithology"],
                    "top_m": item["record_at_epoch"]["top_m"],
                    "bottom_m": item["record_at_epoch"]["bottom_m"],
                    "detail": f"世代 {item['epoch_id']} 冻结记录：岩性/孔深按当时呈现",
                }
            )
        for rev in revert_records:
            chain.append(
                {
                    "stage": "ERRATA_WITHDRAWAL",
                    "at": rev["created_at"],
                    "errata_id": rev["errata_id"],
                    "revert_seq": rev["revert_seq"],
                    "before_epoch": rev["before_epoch"],
                    "after_epoch": rev["after_epoch"],
                    "detail": f"勘误单 {rev['errata_id']} 撤回该原号，世代 {rev['before_epoch']}→{rev['after_epoch']}",
                }
            )
        for case in cases:
            chain.append(
                {
                    "stage": "ERRATA_CASE_SUBMITTED",
                    "at": case["created_at"],
                    "errata_id": case["errata_id"],
                    "status": case["status"],
                    "detail": f"勘误入口受理 {case['errata_id']}（{case['status']}）",
                }
            )
        for mat in materials:
            chain.append(
                {
                    "stage": "SUPPLEMENTAL_MATERIAL_ARRIVAL",
                    "at": mat["arrived_at"],
                    "material_id": mat["material_id"],
                    "catalog_sample_id": mat["catalog_sample_id"],
                    "test_report_no": mat["test_report_no"],
                    "detail": f"同号补测件 {mat['material_id']} 到库，复检报告 {mat['test_report_no'] or '未登记'}",
                }
            )
        for decision in decisions:
            chain.append(
                {
                    "stage": "ERRATA_ADJUDICATION",
                    "at": decision["created_at"],
                    "errata_id": decision["errata_id"],
                    "decision": decision["decision"],
                    "rerecorded_sample_id": decision["rerecorded_sample_id"],
                    "basis_material_ids": decision["basis_material_ids"],
                    "detail": f"裁定 {decision['decision']}，复录记录={decision['rerecorded_sample_id'] or '无'}",
                }
            )
        for binding in bindings:
            chain.append(
                {
                    "stage": "ORIGINAL_NUMBER_BINDING",
                    "at": binding["created_at"],
                    "original_sample_id": original_id,
                    "record_sample_id": binding["record_sample_id"],
                    "is_current": binding["is_current"],
                    "errata_id": binding["errata_id"],
                    "detail": (
                        f"原号 {original_id} 关联到记录 {binding['record_sample_id']}"
                        + ("（当前生效）" if binding["is_current"] else "（历史绑定）")
                    ),
                }
            )

        return {
            "original_sample_id": original_id,
            "original_record": original_row.as_dict() if original_row is not None else None,
            "exists_in_manifest": original_row is not None,
            "epoch_history": epoch_history,
            "revert_records": revert_records,
            "errata_cases": cases,
            "supplemental_materials": materials,
            "decisions": decisions,
            "bindings": bindings,
            "current_binding": current_binding,
            "chain": chain,
            "trace_ok": original_row is not None or bool(materials or revert_records),
        }

    def _case_retracts(self, errata_id: str, original_sample_id: str) -> bool:
        row = self.store.query_single(
            "SELECT retracted_ids_json FROM errata_cases WHERE errata_id = ?",
            (errata_id,),
        )
        if row is None:
            return False
        return original_sample_id in json.loads(str(row["retracted_ids_json"]))

    # ------------------------------------------------------------------
    # 勘误裁定：依据补测材料决定是否复录，并绑定原号到复录记录
    # ------------------------------------------------------------------

    def adjudicate(self, decision: ErrataAdjudication, profile: Mapping[str, Any]) -> dict[str, Any]:
        """对一张勘误单下的某个原号作出复录/维持撤回裁定，重试返回首次裁定结果。"""
        if not decision.errata_id.strip():
            raise ValueError("ERRATA_ID_EMPTY")
        if decision.decision not in {DECISION_RERECORD, DECISION_UPHOLD_WITHDRAWAL}:
            raise ValueError(f"UNKNOWN_ADJUDICATION_DECISION:{decision.decision}")

        case_row = self._ensure_case_for_errata(decision.errata_id.strip())
        original_id = decision.original_sample_id.strip() or self._first_retracted_id(case_row)
        if not original_id:
            raise ValueError("ORIGINAL_SAMPLE_ID_REQUIRED")

        request_digest = decision.digest()
        prior = self.store.query_single(
            "SELECT result_json, request_digest FROM errata_decisions "
            "WHERE errata_id = ? AND original_sample_id = ?",
            (decision.errata_id.strip(), original_id),
        )
        if prior is not None:
            if str(prior["request_digest"]) != request_digest:
                raise ValueError(
                    f"ERRATA_DECISION_IDEMPOTENCY_CONFLICT:{decision.errata_id}:{original_id}"
                )
            stored = json.loads(str(prior["result_json"]))
            stored["idempotent_replay"] = True
            return stored

        basis_materials = self._resolve_basis_materials(
            decision.errata_id.strip(), original_id, decision.basis_material_ids
        )

        if decision.decision == DECISION_RERECORD and not basis_materials and decision.rerecord_record is None:
            raise ValueError("RERECORD_REQUIRES_SUPPLEMENTAL_BASIS")

        stamp = now_utc_stamp()
        cfg_digest = digest_rerank_profile(dict(profile))
        live_epoch = self.postings.get_live_epoch()
        epoch_id = live_epoch.epoch_id if live_epoch is not None else 0
        revert_seq = self.revert_ctl.current_revert_seq()

        if decision.decision == DECISION_UPHOLD_WITHDRAWAL:
            result = self._finalize_uphold(
                decision=decision,
                original_id=original_id,
                basis_materials=basis_materials,
                case_row=case_row,
                stamp=stamp,
                epoch_id=epoch_id,
                revert_seq=revert_seq,
                cfg_digest=cfg_digest,
            )
        else:
            result = self._finalize_rerecord(
                decision=decision,
                original_id=original_id,
                basis_materials=basis_materials,
                case_row=case_row,
                stamp=stamp,
                profile=dict(profile),
                epoch_id=epoch_id,
                revert_seq=revert_seq,
                cfg_digest=cfg_digest,
            )

        with self.store.write_session() as conn:
            conn.execute(
                """
                INSERT INTO errata_decisions
                (errata_id, original_sample_id, decision, adjudicator, reason,
                 basis_material_ids_json, rerecorded_sample_id, request_digest,
                 result_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    decision.errata_id.strip(),
                    original_id,
                    decision.decision,
                    decision.adjudicator,
                    decision.reason,
                    json.dumps([m["material_id"] for m in basis_materials], ensure_ascii=False),
                    result.get("rerecorded_sample_id"),
                    request_digest,
                    json.dumps(result, ensure_ascii=False),
                    stamp,
                ),
            )
        return result

    def adjudicate_dict(self, body: Mapping[str, Any], profile: Mapping[str, Any]) -> dict[str, Any]:
        return self.adjudicate(ErrataAdjudication.from_dict(body), profile)

    def _resolve_basis_materials(
        self,
        errata_id: str,
        original_id: str,
        requested_ids: Sequence[str],
    ) -> list[dict[str, Any]]:
        if requested_ids:
            materials: list[dict[str, Any]] = []
            for material_id in requested_ids:
                mat = self.get_material(str(material_id))
                if mat is None:
                    raise ValueError(f"BASIS_MATERIAL_NOT_FOUND:{material_id}")
                if mat["original_sample_id"] != original_id:
                    raise ValueError(
                        f"BASIS_MATERIAL_ORIGINAL_MISMATCH:{material_id}:{mat['original_sample_id']}!={original_id}"
                    )
                if mat["errata_id"] and mat["errata_id"] != errata_id:
                    raise ValueError(f"BASIS_MATERIAL_ERRATA_MISMATCH:{material_id}")
                materials.append(mat)
            return materials
        return self.list_materials(original_sample_id=original_id, errata_id=errata_id) or self.list_materials(
            original_sample_id=original_id
        )

    def _ensure_case_for_errata(self, errata_id: str) -> dict[str, Any]:
        row = self.store.query_single("SELECT * FROM errata_cases WHERE errata_id = ?", (errata_id,))
        if row is not None:
            return dict(row)
        revert_row = self.store.query_single(
            "SELECT * FROM errata_reverts WHERE errata_id = ? ORDER BY revert_seq DESC LIMIT 1",
            (errata_id,),
        )
        if revert_row is None:
            raise ValueError(f"ERRATA_CASE_NOT_FOUND:{errata_id}")
        stamp = now_utc_stamp()
        retracted_ids = json.loads(str(revert_row["retracted_ids_json"]))
        seed_result = {
            "source": "errata_reverts",
            "receipt_log": {
                "revert_seq": int(revert_row["revert_seq"]),
                "errata_id": errata_id,
                "before_epoch": int(revert_row["before_epoch"]),
                "target_epoch": int(revert_row["target_epoch"]),
                "after_epoch": int(revert_row["after_epoch"]),
            },
        }
        digest = canonical_digest(
            {
                "errata_id": errata_id,
                "engineer": revert_row["engineer"],
                "reason": revert_row["reason"],
                "retracted_sample_ids": sorted(retracted_ids),
                "target_epoch": int(revert_row["target_epoch"]),
            }
        )
        with self.store.write_session() as conn:
            conn.execute(
                """
                INSERT INTO errata_cases
                (errata_id, idempotency_key, engineer, reason, retracted_ids_json,
                 target_epoch, status, request_digest, revert_seq, before_epoch,
                 after_epoch, first_result_json, decision, decision_reason, adjudicator,
                 decided_at, basis_material_ids_json, rerecorded_sample_id,
                 created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 'SUBMITTED', ?, ?, ?, ?, ?, NULL, '', '', '', '[]', NULL, ?, ?)
                """,
                (
                    errata_id,
                    errata_id,
                    str(revert_row["engineer"]),
                    str(revert_row["reason"]),
                    json.dumps(retracted_ids, ensure_ascii=False),
                    int(revert_row["target_epoch"]),
                    digest,
                    int(revert_row["revert_seq"]),
                    int(revert_row["before_epoch"]),
                    int(revert_row["after_epoch"]),
                    json.dumps(seed_result, ensure_ascii=False),
                    stamp,
                    stamp,
                ),
            )
        return self.store.query_single("SELECT * FROM errata_cases WHERE errata_id = ?", (errata_id,)) or {}

    @staticmethod
    def _first_retracted_id(case_row: Mapping[str, Any]) -> str:
        raw = case_row.get("retracted_ids_json")
        if not raw:
            return ""
        ids = json.loads(str(raw))
        return str(ids[0]) if ids else ""

    def _update_case_decision(
        self,
        errata_id: str,
        decision: str,
        adjudicator: str,
        reason: str,
        stamp: str,
        basis_ids: Sequence[str],
        rerecorded_id: str | None,
        status: str,
    ) -> None:
        with self.store.write_session() as conn:
            conn.execute(
                """
                UPDATE errata_cases
                SET status = ?, decision = ?, decision_reason = ?, adjudicator = ?,
                    decided_at = ?, basis_material_ids_json = ?, rerecorded_sample_id = ?,
                    updated_at = ?
                WHERE errata_id = ?
                """,
                (
                    status,
                    decision,
                    reason,
                    adjudicator,
                    stamp,
                    json.dumps(list(basis_ids), ensure_ascii=False),
                    rerecorded_id,
                    stamp,
                    errata_id,
                ),
            )

    def _record_decision_lineage(
        self,
        *,
        decision_kind: str,
        errata_id: str,
        original_id: str,
        decision: str,
        basis_materials: list[dict[str, Any]],
        result_payload: dict[str, Any],
        epoch_id: int,
        revert_seq: int,
        cfg_digest: str,
    ) -> tuple[str | None, str]:
        if self.lineage is None:
            return None, ""
        event = self.lineage.record_custom_event(
            event_kind="ERRATA_ADJUDICATION",
            epoch_id=epoch_id,
            revert_seq=revert_seq,
            config_digest=cfg_digest,
            query_summary=(
                f"errata:{errata_id} original={original_id} decision={decision} "
                f"basis={[m['material_id'] for m in basis_materials]}"
            ),
            payload={"decision_kind": decision_kind, **result_payload},
            hit_count=len(basis_materials),
        )
        return event.event_id, event.snapshot_file

    def _finalize_uphold(
        self,
        *,
        decision: ErrataAdjudication,
        original_id: str,
        basis_materials: list[dict[str, Any]],
        case_row: Mapping[str, Any],
        stamp: str,
        epoch_id: int,
        revert_seq: int,
        cfg_digest: str,
    ) -> dict[str, Any]:
        self._update_case_decision(
            decision.errata_id.strip(),
            DECISION_UPHOLD_WITHDRAWAL,
            decision.adjudicator,
            decision.reason,
            stamp,
            [m["material_id"] for m in basis_materials],
            None,
            status="UPHELD_WITHDRAWAL",
        )
        result: dict[str, Any] = {
            "idempotent_replay": False,
            "errata_id": decision.errata_id.strip(),
            "original_sample_id": original_id,
            "decision": DECISION_UPHOLD_WITHDRAWAL,
            "adjudicator": decision.adjudicator,
            "reason": decision.reason,
            "basis_material_ids": [m["material_id"] for m in basis_materials],
            "rerecorded_sample_id": None,
            "binding": None,
            "case": self.get_case(decision.errata_id.strip()),
        }
        event_id, snapshot_file = self._record_decision_lineage(
            decision_kind="UPHOLD_WITHDRAWAL",
            errata_id=decision.errata_id.strip(),
            original_id=original_id,
            decision=DECISION_UPHOLD_WITHDRAWAL,
            basis_materials=basis_materials,
            result_payload=result,
            epoch_id=epoch_id,
            revert_seq=revert_seq,
            cfg_digest=cfg_digest,
        )
        result["lineage_event_id"] = event_id
        result["snapshot_file"] = snapshot_file
        return result

    def _build_rerecord_sample(
        self,
        decision: ErrataAdjudication,
        original_id: str,
        basis_materials: list[dict[str, Any]],
    ) -> tuple[CleanedCoreSample, str]:
        """依据裁定显式记录或首份补测材料构造复录样品，返回（清洗样品, 复录记录号）。"""
        existing_bindings = self.store.query_single(
            "SELECT COUNT(*) AS cnt FROM sample_number_bindings WHERE original_sample_id = ?",
            (original_id,),
        )
        seq = int(existing_bindings["cnt"]) + 1 if existing_bindings else 1
        derived_id = f"{original_id}-R{seq}"
        effective_id = decision.rerecord_sample_id.strip() or derived_id

        if decision.rerecord_record is not None:
            raw_record = dict(decision.rerecord_record)
            raw_record["sample_id"] = effective_id or str(raw_record.get("sample_id") or "")
            cleaning = self.cleaner.clean_batch([raw_record])
            if cleaning.quarantined:
                q = cleaning.quarantined[0]
                raise ValueError(f"RERECORD_RECORD_INVALID:{q.error_code}:{q.explanation}")
            if not cleaning.cleaned:
                raise ValueError("RERECORD_RECORD_EMPTY")
            sample = cleaning.cleaned[0]
            if sample.sample_id != effective_id:
                sample = sample._replace(sample_id=effective_id)
            return sample, effective_id

        if not basis_materials:
            raise ValueError("RERECORD_REQUIRES_SUPPLEMENTAL_BASIS")
        primary = basis_materials[0]
        sample = CleanedCoreSample(
            sample_id=effective_id,
            borehole_id=primary["borehole_id"] or "ZK-204",
            top_m=float(primary["top_m"]),
            bottom_m=float(primary["bottom_m"]),
            lithology=str(primary["lithology"]),
            minerals=tuple(primary["minerals"]),
            bulk_density=2.75,
            recovery_pct=95.0,
            description=(
                f"【复录依据 {primary['material_id']} / 报告 {primary['test_report_no'] or '未登记'}】"
                f"{primary['assay_summary'] or primary['lithology']}"
            ),
            batch_code=primary["batch_code"] or "B-RERECORD",
            anchors=(),
        )
        return sample, effective_id

    def _finalize_rerecord(
        self,
        *,
        decision: ErrataAdjudication,
        original_id: str,
        basis_materials: list[dict[str, Any]],
        case_row: Mapping[str, Any],
        stamp: str,
        profile: dict[str, Any],
        epoch_id: int,
        revert_seq: int,
        cfg_digest: str,
    ) -> dict[str, Any]:
        sample, record_id = self._build_rerecord_sample(decision, original_id, basis_materials)
        commit_report = self.manifest.commit_samples([sample])
        if record_id not in commit_report.inserted_ids and record_id not in commit_report.updated_ids:
            conflicts = [c.as_dict() for c in commit_report.lock_conflicts]
            raise ValueError(f"RERECORD_COMMIT_FAILED:{json.dumps(conflicts, ensure_ascii=False)}")

        basis_ids = [m["material_id"] for m in basis_materials]
        with self.store.write_session() as conn:
            conn.execute(
                "UPDATE sample_number_bindings SET is_current = 0 WHERE original_sample_id = ? AND is_current = 1",
                (original_id,),
            )
            cur = conn.execute(
                """
                INSERT INTO sample_number_bindings
                (original_sample_id, record_sample_id, errata_id, relation, is_current,
                 basis_material_ids_json, created_at)
                VALUES (?, ?, ?, 'RERECORD', 1, ?, ?)
                """,
                (
                    original_id,
                    record_id,
                    decision.errata_id.strip(),
                    json.dumps(basis_ids, ensure_ascii=False),
                    stamp,
                ),
            )
            binding_id = int(cur.lastrowid)

        self._update_case_decision(
            decision.errata_id.strip(),
            DECISION_RERECORD,
            decision.adjudicator,
            decision.reason,
            stamp,
            basis_ids,
            record_id,
            status="RERECORDED",
        )

        published = self.postings.build_and_publish_epoch(
            profile=profile,
            summary_note=f"rerecord:{decision.errata_id.strip()}:{original_id}->{record_id}",
        )
        binding = {
            "binding_id": binding_id,
            "original_sample_id": original_id,
            "record_sample_id": record_id,
            "errata_id": decision.errata_id.strip(),
            "relation": "RERECORD",
            "is_current": True,
            "basis_material_ids": basis_ids,
            "created_at": stamp,
        }
        result: dict[str, Any] = {
            "idempotent_replay": False,
            "errata_id": decision.errata_id.strip(),
            "original_sample_id": original_id,
            "decision": DECISION_RERECORD,
            "adjudicator": decision.adjudicator,
            "reason": decision.reason,
            "basis_material_ids": basis_ids,
            "rerecorded_sample_id": record_id,
            "rerecorded_record": self.manifest.fetch_sample(record_id).as_dict()
            if self.manifest.fetch_sample(record_id) is not None
            else sample.as_dict(),
            "binding": binding,
            "commit": commit_report.as_dict(),
            "epoch": published.as_summary(),
            "case": self.get_case(decision.errata_id.strip()),
        }
        event_id, snapshot_file = self._record_decision_lineage(
            decision_kind="RERECORD",
            errata_id=decision.errata_id.strip(),
            original_id=original_id,
            decision=DECISION_RERECORD,
            basis_materials=basis_materials,
            result_payload={
                "binding": binding,
                "rerecorded_sample_id": record_id,
                "rerecorded_record": result["rerecorded_record"],
                "epoch_id": published.epoch.epoch_id,
            },
            epoch_id=published.epoch.epoch_id,
            revert_seq=self.revert_ctl.current_revert_seq(),
            cfg_digest=published.epoch.config_digest,
        )
        result["lineage_event_id"] = event_id
        result["snapshot_file"] = snapshot_file
        return result

    # ------------------------------------------------------------------
    # 案件查询与检索标签
    # ------------------------------------------------------------------

    def get_case(self, errata_id: str) -> dict[str, Any] | None:
        row = self.store.query_single("SELECT * FROM errata_cases WHERE errata_id = ?", (errata_id.strip(),))
        if row is None:
            return None
        return self._case_row_to_dict(row)

    def list_cases(self) -> list[dict[str, Any]]:
        rows = self.store.query_rows("SELECT * FROM errata_cases ORDER BY rowid ASC")
        return [view for row in rows if (view := self._case_row_to_dict(row)) is not None]

    def _case_row_to_dict(self, row: Mapping[str, Any]) -> dict[str, Any]:
        errata_id = str(row["errata_id"])
        retracted = list(json.loads(str(row["retracted_ids_json"])))
        basis = list(json.loads(str(row.get("basis_material_ids_json") or "[]")))
        supplements = self.list_materials(errata_id=errata_id)
        decisions = [
            self._decision_row_to_dict(item)
            for item in self.store.query_rows(
                "SELECT * FROM errata_decisions WHERE errata_id = ? ORDER BY decision_id ASC",
                (errata_id,),
            )
        ]
        bindings = [
            self._binding_row_to_dict(item)
            for item in self.store.query_rows(
                "SELECT * FROM sample_number_bindings WHERE errata_id = ? ORDER BY binding_id ASC",
                (errata_id,),
            )
        ]
        return {
            "errata_id": errata_id,
            "idempotency_key": str(row["idempotency_key"]),
            "engineer": str(row["engineer"]),
            "reason": str(row["reason"]),
            "retracted_sample_ids": retracted,
            "target_epoch": int(row["target_epoch"]),
            "status": str(row["status"]),
            "revert_seq": int(row["revert_seq"]) if row["revert_seq"] is not None else None,
            "before_epoch": int(row["before_epoch"]) if row["before_epoch"] is not None else None,
            "after_epoch": int(row["after_epoch"]) if row["after_epoch"] is not None else None,
            "decision": str(row["decision"]) if row["decision"] else None,
            "decision_reason": str(row["decision_reason"]),
            "adjudicator": str(row["adjudicator"]),
            "decided_at": str(row["decided_at"]),
            "basis_material_ids": basis,
            "rerecorded_sample_id": str(row["rerecorded_sample_id"]) if row["rerecorded_sample_id"] else None,
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "supplemental_materials": supplements,
            "decisions": decisions,
            "bindings": bindings,
        }

    @staticmethod
    def _decision_row_to_dict(row: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "decision_id": int(row["decision_id"]),
            "errata_id": str(row["errata_id"]),
            "original_sample_id": str(row["original_sample_id"]),
            "decision": str(row["decision"]),
            "adjudicator": str(row["adjudicator"]),
            "reason": str(row["reason"]),
            "basis_material_ids": list(json.loads(str(row["basis_material_ids_json"]))),
            "rerecorded_sample_id": str(row["rerecorded_sample_id"])
            if row["rerecorded_sample_id"] is not None
            else None,
            "created_at": str(row["created_at"]),
        }

    @staticmethod
    def _binding_row_to_dict(row: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "binding_id": int(row["binding_id"]),
            "original_sample_id": str(row["original_sample_id"]),
            "record_sample_id": str(row["record_sample_id"]),
            "errata_id": str(row["errata_id"]),
            "relation": str(row["relation"]),
            "is_current": bool(int(row["is_current"])),
            "basis_material_ids": list(json.loads(str(row["basis_material_ids_json"]))),
            "created_at": str(row["created_at"]),
        }

    def lineage_tag_map(self) -> dict[str, dict[str, Any]]:
        """返回 catalog_sample_id → 谱系标签，供当前检索结果区分旧样/新证据/复录记录。"""
        tags: dict[str, dict[str, Any]] = {}
        for row in self.store.query_rows("SELECT * FROM supplemental_materials"):
            tags[str(row["catalog_sample_id"])] = {
                "record_role": "supplementary_evidence",
                "material_id": str(row["material_id"]),
                "original_sample_id": str(row["original_sample_id"]),
                "errata_id": str(row["errata_id"]),
                "test_report_no": str(row["test_report_no"]),
                "evidence_kind": str(row["evidence_kind"]),
            }
        for row in self.store.query_rows("SELECT * FROM sample_number_bindings"):
            record_id = str(row["record_sample_id"])
            current = bool(int(row["is_current"]))
            existing = tags.setdefault(record_id, {})
            existing.update(
                {
                    "record_role": "rerecorded" if current else "rerecorded_history",
                    "original_sample_id": str(row["original_sample_id"]),
                    "errata_id": str(row["errata_id"]),
                    "binding_id": int(row["binding_id"]),
                    "binding_current": current,
                }
            )
        for row in self.store.query_rows(
            "SELECT sample_id, state FROM core_samples WHERE state = 'retracted'"
        ):
            tags.setdefault(
                str(row["sample_id"]),
                {"record_role": "original_withdrawn", "state": "retracted"},
            )
        return tags

    def register_material(
        self,
        material: Mapping[str, Any],
        profile: Mapping[str, Any],
    ) -> dict[str, Any]:
        """登记单件同号补测件的便捷入口（批量接口的单条包装）。"""
        return self.receive_materials([material], profile)

    def register_supplement(
        self,
        materials: Sequence[Mapping[str, Any]],
        profile: Mapping[str, Any],
    ) -> dict[str, Any]:
        return self.receive_materials(materials, profile)


# 服务方法别名：覆盖按业务动词命名的调用习惯
ErrataEntryService.submit_errata = ErrataEntryService.submit  # type: ignore[attr-defined]
ErrataEntryService.submit_order = ErrataEntryService.submit  # type: ignore[attr-defined]
ErrataEntryService.handle_submission = ErrataEntryService.submit  # type: ignore[attr-defined]
ErrataEntryService.trace_by_original_sample_id = ErrataEntryService.trace_original_number  # type: ignore[attr-defined]
ErrataEntryService.trace_by_original_id = ErrataEntryService.trace_original_number  # type: ignore[attr-defined]
ErrataEntryService.trace_original_no = ErrataEntryService.trace_original_number  # type: ignore[attr-defined]
ErrataEntryService.trace_lineage = ErrataEntryService.trace_original_number  # type: ignore[attr-defined]
ErrataEntryService.ingest_supplements = ErrataEntryService.receive_materials  # type: ignore[attr-defined]
ErrataEntryService.add_supplemental_material = ErrataEntryService.register_material  # type: ignore[attr-defined]
ErrataEntryService.adjudicate_rerecord = ErrataEntryService.adjudicate  # type: ignore[attr-defined]
ErrataEntryService.decide = ErrataEntryService.adjudicate  # type: ignore[attr-defined]
