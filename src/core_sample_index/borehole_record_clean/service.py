"""M1 岩芯编目记录清洗服务：全角/千分位/单位归一、字符 Offset 对齐与脏行隔离。"""

from __future__ import annotations

import csv
import math
import re
import unicodedata
from pathlib import Path
from typing import Any, Iterable

from core_sample_index.borehole_record_clean.contracts import (
    CleanedCoreSample,
    CleaningSummary,
    LexicalAnchor,
    NumericParseOutcome,
    QuarantinedCoreRow,
)

FULLWIDTH_DIGIT_TRANS = str.maketrans(
    {
        "０": "0",
        "１": "1",
        "２": "2",
        "３": "3",
        "４": "4",
        "５": "5",
        "６": "6",
        "７": "7",
        "８": "8",
        "９": "9",
        "，": ",",
        "．": ".",
        "＋": "+",
        "－": "-",
        "％": "%",
        "　": " ",
    }
)

NUMERIC_WITH_UNIT_RE = re.compile(
    r"^([+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*([a-zA-Z%/³²\u4e00-\u9fff]*)$"
)

DEFAULT_LENGTH_SCALE: dict[str, float] = {
    "": 1.0,
    "m": 1.0,
    "米": 1.0,
    "cm": 0.01,
    "厘米": 0.01,
    "mm": 0.001,
    "毫米": 0.001,
}

DEFAULT_DENSITY_SCALE: dict[str, float] = {
    "": 1.0,
    "g/cm³": 1.0,
    "g/cm3": 1.0,
    "t/m³": 1.0,
    "kg/m³": 0.001,
}

DEFAULT_PERCENT_SCALE: dict[str, float] = {
    "": 1.0,
    "%": 1.0,
    "pct": 1.0,
}


def parse_numeric_with_unit(
    raw_value: Any,
    unit_factors: dict[str, float] | None = None,
    min_val: float | None = None,
    max_val: float | None = None,
) -> NumericParseOutcome:
    """安全归一化含全角数字、千分位逗号与单位后缀的地质测量数值。"""
    raw_str = "" if raw_value is None else str(raw_value).strip()
    if not raw_str:
        return NumericParseOutcome(False, None, "", raw_str, "EMPTY_NUMERIC_VALUE")

    translated = raw_str.translate(FULLWIDTH_DIGIT_TRANS).strip()
    # 允许内部空格位于数字与单位之间，但禁止数字内部非法字母
    match = NUMERIC_WITH_UNIT_RE.fullmatch(translated)
    if not match:
        return NumericParseOutcome(False, None, "", raw_str, f"MALFORMED_NUMBER:{raw_str}")

    num_part, unit_part = match.group(1), match.group(2).strip()
    unit_key = unit_part.lower() if unit_part.isascii() else unit_part
    factors = unit_factors if unit_factors is not None else DEFAULT_LENGTH_SCALE
    # 支持直接匹配原大小写或小写单位键
    scale = factors.get(unit_part)
    if scale is None:
        scale = factors.get(unit_key)
    if scale is None:
        return NumericParseOutcome(False, None, unit_part, raw_str, f"UNSUPPORTED_UNIT:{unit_part}")

    compact_digits = num_part.replace(",", "")
    try:
        parsed = float(compact_digits) * scale
    except ValueError:
        return NumericParseOutcome(False, None, unit_part, raw_str, f"FLOAT_CONVERT_ERROR:{raw_str}")

    if not math.isfinite(parsed):
        return NumericParseOutcome(False, None, unit_part, raw_str, "NON_FINITE_NUMBER")
    if min_val is not None and parsed < min_val:
        return NumericParseOutcome(False, None, unit_part, raw_str, f"BELOW_MIN_BOUND:{parsed}<{min_val}")
    if max_val is not None and parsed > max_val:
        return NumericParseOutcome(False, None, unit_part, raw_str, f"ABOVE_MAX_BOUND:{parsed}>{max_val}")

    return NumericParseOutcome(True, round(parsed, 6), unit_part or "default", raw_str, "")


def _is_han_ideograph(symbol: str) -> bool:
    cp = ord(symbol)
    return 0x4E00 <= cp <= 0x9FFF or 0x3400 <= cp <= 0x4DBF


def extract_geology_anchors(text: str, source_column: str = "description") -> tuple[LexicalAnchor, ...]:
    """切分含全角字符、化学式下标、中英混排与 Emoji 的岩芯描述，精确保留原始字符 Offset。"""
    if not text:
        return ()

    anchors: list[LexicalAnchor] = []
    cursor = 0
    length = len(text)

    while cursor < length:
        ch = text[cursor]
        if ch.isspace() or unicodedata.category(ch).startswith("C"):
            cursor += 1
            continue

        # 1. 中文地质术语块：逐字生成单字与双字词元并严格记录原始切片
        if _is_han_ideograph(ch):
            seg_begin = cursor
            while cursor < length and _is_han_ideograph(text[cursor]):
                cursor += 1
            seg_end = cursor
            for pos in range(seg_begin, seg_end):
                anchors.append(
                    LexicalAnchor(
                        norm_term=text[pos],
                        surface_form=text[pos : pos + 1],
                        offset_begin=pos,
                        offset_end=pos + 1,
                        source_column=source_column,
                    )
                )
                if pos + 1 < seg_end:
                    anchors.append(
                        LexicalAnchor(
                            norm_term=text[pos : pos + 2],
                            surface_form=text[pos : pos + 2],
                            offset_begin=pos,
                            offset_end=pos + 2,
                            source_column=source_column,
                        )
                    )
            continue

        # 2. 拉丁/全角字母/化学式数字下标（如 CuFeS₂、ZK-204、Ａ段）
        norm_single = unicodedata.normalize("NFKC", ch).lower()
        if norm_single and all(c.isalnum() for c in norm_single) and not _is_han_ideograph(norm_single[0]):
            tok_begin = cursor
            buf: list[str] = []
            while cursor < length:
                cur_ch = text[cursor]
                if unicodedata.category(cur_ch) == "Mn":
                    cursor += 1
                    continue
                cur_norm = unicodedata.normalize("NFKC", cur_ch).lower()
                if cur_norm and all(c.isalnum() for c in cur_norm) and not _is_han_ideograph(cur_norm[0]):
                    buf.append(cur_norm)
                    cursor += 1
                else:
                    break
            joined = "".join(buf)
            if joined:
                anchors.append(
                    LexicalAnchor(
                        norm_term=joined,
                        surface_form=text[tok_begin:cursor],
                        offset_begin=tok_begin,
                        offset_end=cursor,
                        source_column=source_column,
                    )
                )
            continue

        # 3. 标点、括号、Emoji 等单步跳过，确保不偏移后续字符索引
        cursor += 1

    return tuple(anchors)


class BoreholeRecordCleaner:
    """钻孔岩芯编目记录清洗器：解析 TSV/字典行并隔离不合规记录。"""

    def __init__(
        self,
        max_depth_m: float = 6000.0,
        min_thickness_m: float = 0.05,
        density_bounds: tuple[float, float] = (1.0, 8.5),
    ) -> None:
        self.max_depth_m = float(max_depth_m)
        self.min_thickness_m = float(min_thickness_m)
        self.density_bounds = density_bounds

    def read_tsv_records(self, tsv_path: str | Path) -> list[dict[str, Any]]:
        """读取制表符分隔的岩芯编目台账。"""
        records: list[dict[str, Any]] = []
        with Path(tsv_path).open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle, delimiter="\t")
            for row in reader:
                if not any((val or "").strip() for val in row.values()):
                    continue
                records.append(dict(row))
        return records

    def clean_batch(self, raw_records: Iterable[dict[str, Any]]) -> CleaningSummary:
        """批量清洗原始编目记录，隔离脏行并输出标准化样品元组。"""
        cleaned: list[CleanedCoreSample] = []
        quarantined: list[QuarantinedCoreRow] = []

        for line_no, raw in enumerate(raw_records, 1):
            sample_id = str(raw.get("sample_id") or "").strip()
            borehole_id = str(raw.get("borehole_id") or "").strip().upper()
            lithology = str(raw.get("lithology") or "").strip()
            batch_code = str(raw.get("batch_code") or "B-UNSPECIFIED").strip()
            description = str(raw.get("description") or "").strip()

            if not sample_id or not borehole_id or not lithology:
                quarantined.append(
                    QuarantinedCoreRow(
                        line_number=line_no,
                        sample_id=sample_id,
                        error_code="MISSING_KEY_FIELD",
                        explanation="sample_id、borehole_id 或 lithology 缺失",
                        raw_fields=dict(raw),
                    )
                )
                continue

            top_res = parse_numeric_with_unit(
                raw.get("top_m"),
                unit_factors=DEFAULT_LENGTH_SCALE,
                min_val=0.0,
                max_val=self.max_depth_m,
            )
            bottom_res = parse_numeric_with_unit(
                raw.get("bottom_m"),
                unit_factors=DEFAULT_LENGTH_SCALE,
                min_val=0.0,
                max_val=self.max_depth_m,
            )
            if not top_res.ok or not bottom_res.ok:
                reason = top_res.error_reason if not top_res.ok else bottom_res.error_reason
                quarantined.append(
                    QuarantinedCoreRow(
                        line_number=line_no,
                        sample_id=sample_id,
                        error_code="INVALID_DEPTH_VALUE",
                        explanation=f"孔深数值归一化失败: {reason}",
                        raw_fields=dict(raw),
                    )
                )
                continue

            assert top_res.value is not None and bottom_res.value is not None
            if bottom_res.value - top_res.value < self.min_thickness_m:
                quarantined.append(
                    QuarantinedCoreRow(
                        line_number=line_no,
                        sample_id=sample_id,
                        error_code="INVALID_DEPTH_INTERVAL",
                        explanation=(
                            f"孔深区间非法或厚度不足: [{top_res.value}, {bottom_res.value}) "
                            f"最小要求 {self.min_thickness_m}m"
                        ),
                        raw_fields=dict(raw),
                    )
                )
                continue

            density_res = parse_numeric_with_unit(
                raw.get("bulk_density", "2.65"),
                unit_factors=DEFAULT_DENSITY_SCALE,
                min_val=self.density_bounds[0],
                max_val=self.density_bounds[1],
            )
            recovery_res = parse_numeric_with_unit(
                raw.get("recovery_pct", "95.0"),
                unit_factors=DEFAULT_PERCENT_SCALE,
                min_val=0.0,
                max_val=100.0,
            )
            if not density_res.ok or not recovery_res.ok:
                reason = density_res.error_reason if not density_res.ok else recovery_res.error_reason
                quarantined.append(
                    QuarantinedCoreRow(
                        line_number=line_no,
                        sample_id=sample_id,
                        error_code="INVALID_PHYSICAL_METRIC",
                        explanation=f"密度或采取率字段异常: {reason}",
                        raw_fields=dict(raw),
                    )
                )
                continue

            raw_minerals = raw.get("minerals", "")
            if isinstance(raw_minerals, (list, tuple)):
                mineral_list = [str(m).strip() for m in raw_minerals if str(m).strip()]
            else:
                mineral_list = [
                    part.strip()
                    for part in re.split(r"[,，;；/]", str(raw_minerals))
                    if part.strip()
                ]
            minerals_tuple = tuple(dict.fromkeys(mineral_list))

            anchors = (
                extract_geology_anchors(lithology, "lithology")
                + extract_geology_anchors(" ".join(minerals_tuple), "minerals")
                + extract_geology_anchors(description, "description")
            )
            assert density_res.value is not None and recovery_res.value is not None
            cleaned.append(
                CleanedCoreSample(
                    sample_id=sample_id,
                    borehole_id=borehole_id,
                    top_m=top_res.value,
                    bottom_m=bottom_res.value,
                    lithology=lithology,
                    minerals=minerals_tuple,
                    bulk_density=density_res.value,
                    recovery_pct=recovery_res.value,
                    description=description,
                    batch_code=batch_code,
                    anchors=anchors,
                )
            )

        return CleaningSummary(cleaned=tuple(cleaned), quarantined=tuple(quarantined))
