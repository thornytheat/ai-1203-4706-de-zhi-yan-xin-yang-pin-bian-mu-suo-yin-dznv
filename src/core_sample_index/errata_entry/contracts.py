"""M8 勘误入口（撤回受理 / 同号补测 / 复录裁定 / 原号绑定）的数据契约。

领域术语：
- 勘误单（errata order）：一次撤回指令，``errata_id`` 为幂等键。
- 原号（original_sample_id）：被撤回的原始岩芯样品编号，业务编号保持不变。
- 同号补测件（supplemental material）：沿原号到库的复检来件，是新证据而非旧样。
- 复录（rerecord）：勘误入口依据补测材料裁定后，生成新的可用编目记录，
  并把原号绑定到该记录（``sample_number_bindings``）。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping, NamedTuple

from core_sample_index.errata_revert_ctl import ErrataRevertCommand

DECISION_RERECORD = "RERECORD"
DECISION_UPHOLD_WITHDRAWAL = "UPHOLD_WITHDRAWAL"

DECISION_ALIASES: dict[str, str] = {
    "RERECORD": DECISION_RERECORD,
    "RE_RECORD": DECISION_RERECORD,
    "RECORD": DECISION_RERECORD,
    "REENTRY": DECISION_RERECORD,
    "RE-ENTRY": DECISION_RERECORD,
    "复录": DECISION_RERECORD,
    "准予复录": DECISION_RERECORD,
    "同意复录": DECISION_RERECORD,
    "依据补测复录": DECISION_RERECORD,
    "UPHOLD_WITHDRAWAL": DECISION_UPHOLD_WITHDRAWAL,
    "UPHOLD": DECISION_UPHOLD_WITHDRAWAL,
    "REJECT": DECISION_UPHOLD_WITHDRAWAL,
    "REJECT_RERECORD": DECISION_UPHOLD_WITHDRAWAL,
    "KEEP_WITHDRAWN": DECISION_UPHOLD_WITHDRAWAL,
    "维持撤回": DECISION_UPHOLD_WITHDRAWAL,
    "驳回复录": DECISION_UPHOLD_WITHDRAWAL,
    "不予复录": DECISION_UPHOLD_WITHDRAWAL,
}

# 补测件原始字段别名 → 标准字段
MATERIAL_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "material_id": ("material_id", "piece_id", "supplement_id", "retest_id", "arrival_id", "evidence_id", "来件号", "补测件号"),
    "original_sample_id": (
        "original_sample_id",
        "origin_sample_id",
        "source_sample_id",
        "original_no",
        "original_sample_no",
        "same_number",
        "source_sample",
        "原号",
        "原样品号",
        "原始样品编号",
    ),
    "errata_id": ("errata_id", "errata_order_id", "case_id", "勘误单号", "勘误单"),
    "borehole_id": ("borehole_id", "borehole", "bh", "钻孔编号", "钻孔"),
    "top_m": ("top_m", "top", "top_depth_m", "top_depth", "顶深", "孔顶"),
    "bottom_m": ("bottom_m", "bottom", "bottom_depth_m", "bottom_depth", "底深", "孔底"),
    "lithology": ("lithology", "lithology_name", "rock_name", "岩性", "岩性命名"),
    "minerals": ("minerals", "mineral_list", "矿物", "伴生矿物"),
    "assay_summary": ("assay_summary", "retest_conclusion", "reinspection_result", "assay_result", "conclusion", "复检结论", "检测结论", "复检结果"),
    "test_report_no": ("test_report_no", "report_no", "lab_report_no", "assay_report_no", "检测报告号", "报告编号"),
    "batch_code": ("batch_code", "batch", "material_batch", "来件批次", "批次号"),
    "catalog_sample_id": ("catalog_sample_id", "index_sample_id", "evidence_sample_id", "record_id", "sample_id", "入检索编号"),
    "bulk_density": ("bulk_density", "density", "容重"),
    "recovery_pct": ("recovery_pct", "recovery", "采取率"),
}


def normalize_decision(raw: str) -> str:
    """把中英文裁定取值归一为 RERECORD / UPHOLD_WITHDRAWAL。"""
    key = str(raw or "").strip()
    if key in DECISION_ALIASES:
        return DECISION_ALIASES[key]
    upper = key.upper().replace("-", "_").replace(" ", "_")
    if upper in DECISION_ALIASES:
        return DECISION_ALIASES[upper]
    if "复录" in key or key.upper() in {"RERECORD", "RECORD"}:
        return DECISION_RERECORD
    if "撤回" in key or "驳回" in key or "不予" in key:
        return DECISION_UPHOLD_WITHDRAWAL
    raise ValueError(f"UNKNOWN_ADJUDICATION_DECISION:{raw}")


def _first_present(raw: Mapping[str, Any], aliases: tuple[str, ...]) -> Any:
    for key in aliases:
        if key in raw and raw[key] is not None and str(raw[key]).strip() != "":
            return raw[key]
    return None


def canonical_digest(payload: Mapping[str, Any]) -> str:
    """对提交内容生成稳定摘要，支撑超时重试幂等判定。"""
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class ErrataEntrySubmission(NamedTuple):
    """勘误入口联合提交：一张勘误单 + 同批增量入库记录，一次入口调用同时生效。"""

    errata_id: str
    engineer: str
    reason: str
    retracted_sample_ids: tuple[str, ...]
    target_epoch: int | None = None
    records: tuple[dict[str, Any], ...] = ()
    expected_versions: dict[str, int] | None = None
    summary_note: str = ""
    idempotency_key: str = ""

    @classmethod
    def from_dict(cls, body: Mapping[str, Any]) -> "ErrataEntrySubmission":
        # 兼容 {"errata": {...}, "records": [...]} / {"errata_order": {...}} 嵌套形态
        nested = body.get("errata") or body.get("errata_order") or body.get("order")
        if isinstance(nested, Mapping):
            merged: dict[str, Any] = dict(nested)
            for key in ("records", "incremental_records", "expected_versions", "summary_note", "note"):
                if key in body and key not in merged:
                    merged[key] = body[key]
            body = merged
        retracted_raw = body.get("retracted_sample_ids") or body.get("retracted_ids") or ()
        if isinstance(retracted_raw, str):
            retracted = tuple(part.strip() for part in retracted_raw.replace("，", ",").split(",") if part.strip())
        else:
            retracted = tuple(str(sid).strip() for sid in retracted_raw if str(sid).strip())
        target_raw = body.get("target_epoch", body.get("safe_target_epoch"))
        target_epoch = int(target_raw) if target_raw is not None and str(target_raw).strip() != "" else None
        records_raw = body.get("records", body.get("incremental_records", ()))
        if isinstance(records_raw, Mapping):
            records = (dict(records_raw),)
        elif isinstance(records_raw, (list, tuple)):
            records = tuple(dict(item) for item in records_raw if isinstance(item, Mapping))
        else:
            records = ()
        expected_raw = body.get("expected_versions")
        expected_versions = (
            {str(k): int(v) for k, v in expected_raw.items()}
            if isinstance(expected_raw, Mapping)
            else None
        )
        return cls(
            errata_id=str(body.get("errata_id") or body.get("errata_order_id") or "").strip(),
            engineer=str(body.get("engineer") or body.get("operator") or "geology_engineer").strip(),
            reason=str(body.get("reason") or body.get("errata_reason") or "").strip(),
            retracted_sample_ids=retracted,
            target_epoch=target_epoch,
            records=records,
            expected_versions=expected_versions,
            summary_note=str(body.get("summary_note") or body.get("note") or "").strip(),
            idempotency_key=str(body.get("idempotency_key") or "").strip(),
        )

    def to_revert_command(self, live_epoch_id: int | None = None) -> ErrataRevertCommand:
        """转换为 M4 撤回指令；未显式指定目标世代时回退到当前生效世代。"""
        target = int(self.target_epoch) if self.target_epoch is not None else int(live_epoch_id or 0)
        return ErrataRevertCommand(
            errata_id=self.errata_id,
            engineer=self.engineer,
            reason=self.reason,
            retracted_sample_ids=tuple(self.retracted_sample_ids),
            target_epoch=target,
        )

    def digest(self) -> str:
        return canonical_digest(
            {
                "errata_id": self.errata_id,
                "engineer": self.engineer,
                "reason": self.reason,
                "retracted_sample_ids": sorted(self.retracted_sample_ids),
                "target_epoch": self.target_epoch,
                "records": list(self.records),
                "expected_versions": self.expected_versions or {},
                "idempotency_key": self.idempotency_key or self.errata_id,
            }
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "errata_id": self.errata_id,
            "engineer": self.engineer,
            "reason": self.reason,
            "retracted_sample_ids": list(self.retracted_sample_ids),
            "target_epoch": self.target_epoch,
            "record_count": len(self.records),
            "expected_versions": dict(self.expected_versions or {}),
            "summary_note": self.summary_note,
            "idempotency_key": self.idempotency_key or self.errata_id,
        }


class SupplementalMaterial(NamedTuple):
    """同号补测件（复检来件）：携带原号链接与复检依据，自身作为新证据进入检索。"""

    material_id: str
    original_sample_id: str
    errata_id: str
    borehole_id: str
    top_m: float | None
    bottom_m: float | None
    lithology: str
    minerals: tuple[str, ...]
    assay_summary: str = ""
    test_report_no: str = ""
    batch_code: str = "B-SUPP"
    evidence_kind: str = "same_number_retest"
    catalog_sample_id: str = ""
    bulk_density: str = ""
    recovery_pct: str = ""
    arrived_at: str = ""
    payload: dict[str, Any] = {}

    @classmethod
    def from_raw(cls, raw: Mapping[str, Any]) -> "SupplementalMaterial":
        """从 JSON/TSV 原始行按多别名归一化补测件字段。"""
        def val(name: str) -> Any:
            return _first_present(raw, MATERIAL_FIELD_ALIASES[name])

        minerals_raw = val("minerals")
        if isinstance(minerals_raw, (list, tuple)):
            minerals = tuple(dict.fromkeys(str(m).strip() for m in minerals_raw if str(m).strip()))
        elif minerals_raw is None:
            minerals = ()
        else:
            minerals = tuple(
                dict.fromkeys(
                    part.strip()
                    for part in str(minerals_raw).replace("，", ",").replace(";", ",").split(",")
                    if part.strip()
                )
            )

        def as_float(value: Any) -> float | None:
            if value is None or value == "":
                return None
            if isinstance(value, (int, float)):
                return float(value)
            text = str(value).strip()
            try:
                return float(text.replace(",", ""))
            except ValueError:
                from core_sample_index.borehole_record_clean import parse_numeric_with_unit

                outcome = parse_numeric_with_unit(text)
                return outcome.value if outcome.ok else None

        material_id = str(val("material_id") or "").strip()
        original_id = str(val("original_sample_id") or "").strip()
        catalog_id = str(val("catalog_sample_id") or "").strip()
        return cls(
            material_id=material_id,
            original_sample_id=original_id,
            errata_id=str(val("errata_id") or "").strip(),
            borehole_id=str(val("borehole_id") or "").strip().upper(),
            top_m=as_float(val("top_m")),
            bottom_m=as_float(val("bottom_m")),
            lithology=str(val("lithology") or "").strip(),
            minerals=minerals,
            assay_summary=str(val("assay_summary") or "").strip(),
            test_report_no=str(val("test_report_no") or "").strip(),
            batch_code=str(val("batch_code") or "B-SUPP").strip(),
            evidence_kind=str(raw.get("evidence_kind") or "same_number_retest").strip(),
            catalog_sample_id=catalog_id or material_id,
            bulk_density=str(val("bulk_density") or "").strip(),
            recovery_pct=str(val("recovery_pct") or "").strip(),
            arrived_at=str(raw.get("arrived_at") or "").strip(),
            payload=dict(raw),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "material_id": self.material_id,
            "original_sample_id": self.original_sample_id,
            "errata_id": self.errata_id,
            "catalog_sample_id": self.catalog_sample_id,
            "borehole_id": self.borehole_id,
            "top_m": self.top_m,
            "bottom_m": self.bottom_m,
            "lithology": self.lithology,
            "minerals": list(self.minerals),
            "assay_summary": self.assay_summary,
            "test_report_no": self.test_report_no,
            "batch_code": self.batch_code,
            "evidence_kind": self.evidence_kind,
            "bulk_density": self.bulk_density,
            "recovery_pct": self.recovery_pct,
            "arrived_at": self.arrived_at,
        }


class ErrataAdjudication(NamedTuple):
    """勘误入口裁定：依据补测材料决定复录（RERECORD）或维持撤回（UPHOLD_WITHDRAWAL）。"""

    errata_id: str
    decision: str
    adjudicator: str = "errata_reviewer"
    reason: str = ""
    original_sample_id: str = ""
    basis_material_ids: tuple[str, ...] = ()
    rerecord_sample_id: str = ""
    rerecord_record: dict[str, Any] | None = None
    idempotency_key: str = ""

    @classmethod
    def from_dict(cls, body: Mapping[str, Any]) -> "ErrataAdjudication":
        nested = body.get("adjudication") or body.get("decision_request") or body.get("ruling")
        if isinstance(nested, Mapping):
            merged = dict(nested)
            for key in ("basis_material_ids", "basis_materials", "rerecord_record"):
                if key in body and key not in merged:
                    merged[key] = body[key]
            body = merged
        basis_raw = body.get("basis_material_ids") or body.get("basis_materials") or ()
        if isinstance(basis_raw, str):
            basis = tuple(p.strip() for p in basis_raw.replace("，", ",").split(",") if p.strip())
        else:
            basis = tuple(str(item).strip() for item in basis_raw if str(item).strip())
        rerecord_record = body.get("rerecord_record")
        if isinstance(rerecord_record, Mapping):
            rerecord_record = dict(rerecord_record)
        elif rerecord_record is not None:
            rerecord_record = None
        return cls(
            errata_id=str(body.get("errata_id") or "").strip(),
            decision=normalize_decision(str(body.get("decision") or body.get("verdict") or "")),
            adjudicator=str(body.get("adjudicator") or body.get("reviewer") or "errata_reviewer").strip(),
            reason=str(body.get("reason") or body.get("decision_reason") or "").strip(),
            original_sample_id=str(
                body.get("original_sample_id")
                or body.get("original_no")
                or body.get("target_sample_id")
                or ""
            ).strip(),
            basis_material_ids=basis,
            rerecord_sample_id=str(body.get("rerecord_sample_id") or body.get("new_sample_id") or "").strip(),
            rerecord_record=rerecord_record,
            idempotency_key=str(body.get("idempotency_key") or "").strip(),
        )

    def digest(self) -> str:
        return canonical_digest(
            {
                "errata_id": self.errata_id,
                "decision": self.decision,
                "adjudicator": self.adjudicator,
                "reason": self.reason,
                "original_sample_id": self.original_sample_id,
                "basis_material_ids": sorted(self.basis_material_ids),
                "rerecord_sample_id": self.rerecord_sample_id,
                "rerecord_record": self.rerecord_record or {},
                "idempotency_key": self.idempotency_key or f"{self.errata_id}:{self.original_sample_id}",
            }
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "errata_id": self.errata_id,
            "decision": self.decision,
            "adjudicator": self.adjudicator,
            "reason": self.reason,
            "original_sample_id": self.original_sample_id,
            "basis_material_ids": list(self.basis_material_ids),
            "rerecord_sample_id": self.rerecord_sample_id,
            "rerecord_record": self.rerecord_record,
            "idempotency_key": self.idempotency_key or f"{self.errata_id}:{self.original_sample_id}",
        }
