"""M1 岩芯编目清洗的数据契约定义（采用不可变 NamedTuple）。"""

from __future__ import annotations

from typing import Any, NamedTuple


class NumericParseOutcome(NamedTuple):
    """数值与单位后缀归一化结果。"""

    ok: bool
    value: float | None
    unit_detected: str
    raw_input: str
    error_reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "value": self.value,
            "unit_detected": self.unit_detected,
            "raw_input": self.raw_input,
            "error_reason": self.error_reason,
        }


class LexicalAnchor(NamedTuple):
    """绑定原始编录文本精确字符跨度 [offset_begin, offset_end) 的地质词元。"""

    norm_term: str
    surface_form: str
    offset_begin: int
    offset_end: int
    source_column: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "norm_term": self.norm_term,
            "surface_form": self.surface_form,
            "offset_begin": self.offset_begin,
            "offset_end": self.offset_end,
            "source_column": self.source_column,
        }


class CleanedCoreSample(NamedTuple):
    """通过清洗与合法性校验的标准钻孔岩芯样品记录。"""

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
    anchors: tuple[LexicalAnchor, ...]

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
            "anchors": [anchor.as_dict() for anchor in self.anchors],
        }


class QuarantinedCoreRow(NamedTuple):
    """清洗阶段被隔离的脏编目记录及诊断原因。"""

    line_number: int
    sample_id: str
    error_code: str
    explanation: str
    raw_fields: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "line_number": self.line_number,
            "sample_id": self.sample_id,
            "error_code": self.error_code,
            "explanation": self.explanation,
            "raw_fields": self.raw_fields,
        }


class CleaningSummary(NamedTuple):
    """单批次岩芯记录清洗汇总结果。"""

    cleaned: tuple[CleanedCoreSample, ...]
    quarantined: tuple[QuarantinedCoreRow, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "cleaned_count": len(self.cleaned),
            "quarantined_count": len(self.quarantined),
            "cleaned": [item.as_dict() for item in self.cleaned],
            "quarantined": [item.as_dict() for item in self.quarantined],
        }
