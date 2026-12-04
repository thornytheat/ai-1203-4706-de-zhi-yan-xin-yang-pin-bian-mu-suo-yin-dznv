"""地质岩芯样品编目索引命令行入口（基于标准库 argparse）。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Sequence

from core_sample_index.catalog_orchestrator import CoreCatalogOrchestrator
from core_sample_index.depth_interval_search import DepthIntervalQuery
from core_sample_index.errata_revert_ctl import ErrataRevertCommand
from core_sample_index.http_service import run_http_server


def _build_orchestrator(args: argparse.Namespace) -> CoreCatalogOrchestrator:
    db_path = args.db or os.environ.get("CORE_INDEX_DB", "var/core_catalog.sqlite3")
    archive_dir = args.archive_dir or os.environ.get("CORE_INDEX_ARCHIVE_DIR", "var/lineage_snapshots")
    strat_cfg = args.stratigraphy_cfg or os.environ.get("CORE_STRATIGRAPHY_CFG", "configs/stratigraphy_rules.json")
    rerank_cfg = args.rerank_cfg or os.environ.get("CORE_RERANK_CFG", "configs/rerank_profile.json")
    return CoreCatalogOrchestrator(
        db_file=db_path,
        archive_dir=archive_dir,
        stratigraphy_cfg_path=strat_cfg,
        rerank_cfg_path=rerank_cfg,
    )


def build_parser() -> argparse.ArgumentParser:
    """构造岩芯编目索引 CLI 参数解析器。"""
    parser = argparse.ArgumentParser(
        prog="core-sample-index",
        description="地质岩芯样品增量编目索引、孔深区间检索与勘误撤回回滚工具",
    )
    parser.add_argument("--db", default="", help="SQLite 数据库文件路径")
    parser.add_argument("--archive-dir", default="", help="原子 JSON 谱系快照目录")
    parser.add_argument("--stratigraphy-cfg", default="", help="地层与孔深清洗规则 JSON 路径")
    parser.add_argument("--rerank-cfg", default="", help="岩性重排配置 JSON 路径")

    sub = parser.add_subparsers(dest="command", required=True)

    serve_cmd = sub.add_parser("serve", help="启动纯标准库 HTTP 检索与诊断服务")
    serve_cmd.add_argument("--bind", default="0.0.0.0", help="监听地址")
    serve_cmd.add_argument("--port", type=int, default=int(os.environ.get("CORE_INDEX_PORT", "8000")), help="监听端口")

    ingest_cmd = sub.add_parser("ingest", help="清洗 TSV 岩芯台账、乐观锁入库并发布新世代")
    ingest_cmd.add_argument("--input", required=True, help="TSV 岩芯数据路径")
    ingest_cmd.add_argument("--expected-versions", default="", help="可选 JSON 乐观锁版本号映射")
    ingest_cmd.add_argument("--note", default="", help="世代发布备注")

    search_cmd = sub.add_parser("search", help="按半开孔深区间与岩性词元检索重排")
    search_cmd.add_argument("--query", default="", help="岩性或矿物检索词")
    search_cmd.add_argument("--borehole", default="", help="钻孔编号（如 ZK-204）")
    search_cmd.add_argument("--top", type=float, default=None, help="半开区间顶深 top_m（含）")
    search_cmd.add_argument("--bottom", type=float, default=None, help="半开区间底深 bottom_m（不含）")
    search_cmd.add_argument("--mineral", action="append", default=[], help="必含矿物过滤（可多次传入）")
    search_cmd.add_argument("--top-k", type=int, default=6, help="返回候选上限")
    search_cmd.add_argument("--epoch", type=int, default=None, help="指定查询世代号（默认最新生效世代）")

    revert_cmd = sub.add_parser("revert", help="按勘误通知单执行撤回与世代原子回滚")
    revert_cmd.add_argument("--notice", required=True, help="勘误撤回通知 JSON 路径")

    errata_submit_cmd = sub.add_parser(
        "errata-submit",
        aliases=["errata_submit", "submit-errata"],
        help="勘误入口联合提交：增量台账（可选 TSV）与勘误撤回同时生效，同单号重试返回首次结果",
    )
    errata_submit_cmd.add_argument("--notice", required=True, help="勘误入口提交单 JSON 路径（可含 incremental_tsv/records）")

    supplement_cmd = sub.add_parser(
        "supplement",
        aliases=["supplements", "receive-supplement"],
        help="登记同号补测件（JSON 列表/对象或 TSV），沿原号可追溯并作为新证据检索",
    )
    supplement_cmd.add_argument("--input", required=True, help="补测件 JSON 或 TSV 路径")

    adjudicate_cmd = sub.add_parser(
        "adjudicate",
        aliases=["errata-adjudicate", "rerecord"],
        help="依据补测材料裁定是否复录，并绑定原号到复录记录",
    )
    adjudicate_cmd.add_argument("--request", required=True, help="裁定请求 JSON 路径")

    trace_cmd = sub.add_parser(
        "trace",
        aliases=["trace-number", "trace-original"],
        help="沿原号追溯旧样、补测来件、撤回、裁定与原号绑定链条",
    )
    trace_cmd.add_argument("--original-sample-id", required=True, help="原始样品编号（原号），如 CORE-ZK204-006")

    cases_cmd = sub.add_parser("errata-cases", aliases=["cases"], help="列出勘误入口案件、裁定与绑定")
    cases_cmd.add_argument("--errata-id", default="", help="只看指定勘误单")

    errata_flow_cmd = sub.add_parser(
        "errata-flow",
        aliases=["errata_demo"],
        help="一键演示勘误入口联合提交、幂等重试、补测到库、原号追溯与复录裁定全流程",
    )
    errata_flow_cmd.add_argument("--data-dir", default="sample_data", help="样例数据目录路径")

    lineage_cmd = sub.add_parser("lineage", help="查看谱系日志并核验原子快照完整性")
    lineage_cmd.add_argument("--limit", type=int, default=20, help="最多显示谱系条数")
    lineage_cmd.add_argument("--kind", default="", help="按事件类型过滤（PUBLISH/SEARCH/REVERT）")

    demo_cmd = sub.add_parser("demo", help="运行正常基线、增量、脏数据隔离与勘误回滚全流程演示")
    demo_cmd.add_argument("--data-dir", default="sample_data", help="样例数据目录路径")

    return parser


def _emit_json(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _run_demo(orchestrator: CoreCatalogOrchestrator, data_dir: Path) -> dict[str, Any]:
    baseline = orchestrator.ingest_tsv(data_dir / "zk204_core_baseline.tsv", summary_note="demo_baseline")
    delta = orchestrator.ingest_tsv(data_dir / "zk204_delta_batch.tsv", summary_note="demo_delta")
    dirty = orchestrator.ingest_tsv(data_dir / "zk_dirty_errata_samples.tsv", summary_note="demo_dirty")

    before_revert = orchestrator.search_single(
        DepthIntervalQuery(
            query_id="DEMO-Q1",
            query_text="黄铜矿 斑铜矿 石英脉",
            borehole_id="ZK-204",
            top_m=100.0,
            bottom_m=600.0,
            top_k=6,
        )
    )

    notice_doc = json.loads((data_dir / "errata_revert_notice.json").read_text(encoding="utf-8"))
    revert_cmd = ErrataRevertCommand(
        errata_id=str(notice_doc["errata_id"]),
        engineer=str(notice_doc.get("engineer", "geologist_chen")),
        reason=str(notice_doc["reason"]),
        retracted_sample_ids=tuple(str(sid) for sid in notice_doc["retracted_sample_ids"]),
        target_epoch=int(notice_doc["target_epoch"]),
    )
    revert_res = orchestrator.revert_errata(revert_cmd)

    after_revert = orchestrator.search_single(
        DepthIntervalQuery(
            query_id="DEMO-Q2",
            query_text="黄铜矿 斑铜矿 石英脉",
            borehole_id="ZK-204",
            top_m=100.0,
            bottom_m=600.0,
            top_k=6,
        )
    )

    return {
        "baseline_epoch": baseline["epoch"],
        "delta_epoch": delta["epoch"],
        "dirty_cleaning_summary": {
            "cleaned_count": dirty["cleaning"]["cleaned_count"],
            "quarantined_count": dirty["cleaning"]["quarantined_count"],
            "quarantined_errors": [
                {"sample_id": item["sample_id"], "error_code": item["error_code"]}
                for item in dirty["cleaning"]["quarantined"]
            ],
        },
        "search_before_revert_ids": [item["sample_id"] for item in before_revert["reranked"]["items"]],
        "revert_receipt": revert_res["receipt"]["log"],
        "search_after_revert_ids": [item["sample_id"] for item in after_revert["reranked"]["items"]],
        "lineage_ledger": orchestrator.lineage.build_lineage_ledger().as_dict(),
    }


def _load_errata_submission(orchestrator: CoreCatalogOrchestrator, notice_path: Path) -> dict[str, Any]:
    """读取勘误入口提交单；若引用 incremental_tsv 则把台账行并入 records。"""
    doc = json.loads(notice_path.read_text(encoding="utf-8"))
    tsv_ref = doc.get("incremental_tsv")
    if tsv_ref:
        tsv_path = Path(str(tsv_ref))
        if not tsv_path.is_file():
            candidate = notice_path.resolve().parent / Path(str(tsv_ref)).name
            if candidate.is_file():
                tsv_path = candidate
        tsv_rows = orchestrator.cleaner.read_tsv_records(tsv_path)
        existing = doc.get("records") if isinstance(doc.get("records"), list) else []
        doc["records"] = [*tsv_rows, *existing]
    return doc


def _run_errata_flow_demo(orchestrator: CoreCatalogOrchestrator, data_dir: Path) -> dict[str, Any]:
    """M8 全链路演示：基线/增量 → 勘误入口联合提交 → 同单重试 → 补测到库 → 原号追溯 → 裁定复录 → 检索核对。"""
    baseline = orchestrator.ingest_tsv(data_dir / "zk204_core_baseline.tsv", summary_note="flow_baseline")
    delta = orchestrator.ingest_tsv(data_dir / "zk204_delta_batch.tsv", summary_note="flow_delta")

    submission_doc = _load_errata_submission(
        orchestrator, data_dir / "errata_entry_submission.json"
    )
    first_submit = orchestrator.submit_errata_entry(submission_doc)
    retry_submit = orchestrator.submit_errata_entry(dict(submission_doc))

    supplements_doc = json.loads((data_dir / "supplemental_materials.json").read_text(encoding="utf-8"))
    materials = supplements_doc if isinstance(supplements_doc, list) else supplements_doc.get("materials", [])
    supplement_result = orchestrator.receive_supplement_materials(materials)

    trace_before = orchestrator.trace_original_number("CORE-ZK204-006")

    adjudication_doc = json.loads(
        (data_dir / "errata_adjudication_rerecord.json").read_text(encoding="utf-8")
    )
    adjudication = orchestrator.adjudicate_errata(adjudication_doc)
    adjudication_retry = orchestrator.adjudicate_errata(dict(adjudication_doc))

    final_search = orchestrator.search_single(
        DepthIntervalQuery(
            query_id="FLOW-Q1",
            query_text="黄铜矿 斑铜矿 石英脉",
            borehole_id="ZK-204",
            top_m=460.0,
            bottom_m=600.0,
            top_k=8,
        )
    )
    search_hits = [
        {
            "sample_id": item["sample_id"],
            "lithology": item["lithology"],
            "top_m": item["top_m"],
            "bottom_m": item["bottom_m"],
            "record_role": item.get("record_role", "catalog"),
            "original_sample_id": item.get("original_sample_id"),
        }
        for item in final_search["reranked"]["items"]
    ]

    revert_rows = orchestrator.store.query_rows("SELECT COUNT(*) AS cnt FROM errata_reverts")
    case_rows = orchestrator.store.query_rows("SELECT COUNT(*) AS cnt FROM errata_cases")
    decision_rows = orchestrator.store.query_rows("SELECT COUNT(*) AS cnt FROM errata_decisions")
    epoch_rows = orchestrator.store.query_rows("SELECT COUNT(*) AS cnt FROM posting_epochs")

    return {
        "baseline_epoch_id": baseline["epoch"]["epoch_id"],
        "delta_epoch_id": delta["epoch"]["epoch_id"],
        "first_submit": {
            "idempotent_replay": first_submit["idempotent_replay"],
            "errata_id": first_submit["receipt"]["log"]["errata_id"],
            "revert_seq": first_submit["receipt"]["log"]["revert_seq"],
            "after_epoch": first_submit["receipt"]["log"]["after_epoch"],
            "cleaned_incremental": first_submit["cleaning"]["cleaned_count"],
            "inserted_ids": first_submit["commit"]["inserted_ids"],
        },
        "retry_submit": {
            "idempotent_replay": retry_submit["idempotent_replay"],
            "revert_seq": retry_submit["receipt"]["log"]["revert_seq"],
            "after_epoch": retry_submit["receipt"]["log"]["after_epoch"],
        },
        "counts_after_retry": {
            "errata_reverts": int(revert_rows[0]["cnt"]),
            "errata_cases": int(case_rows[0]["cnt"]),
            "errata_decisions": int(decision_rows[0]["cnt"]),
            "posting_epochs": int(epoch_rows[0]["cnt"]),
        },
        "supplement_arrival": {
            "received": [item["material_id"] for item in supplement_result["received"]],
            "catalog_sample_ids": [item["catalog_sample_id"] for item in supplement_result["received"]],
            "epoch_id": supplement_result["epoch"]["epoch_id"] if supplement_result["epoch"] else None,
        },
        "trace_original": {
            "original_state": trace_before["original_record"]["state"] if trace_before["original_record"] else None,
            "materials": [item["material_id"] for item in trace_before["supplemental_materials"]],
            "chain_stages": [item["stage"] for item in trace_before["chain"]],
        },
        "adjudication": {
            "decision": adjudication["decision"],
            "rerecorded_sample_id": adjudication["rerecorded_sample_id"],
            "binding": adjudication["binding"],
            "idempotent_replay": adjudication["idempotent_replay"],
        },
        "adjudication_retry": {
            "idempotent_replay": adjudication_retry["idempotent_replay"],
            "rerecorded_sample_id": adjudication_retry["rerecorded_sample_id"],
        },
        "final_depth_search_hits": search_hits,
        "final_live_epoch": final_search["index_summary"]["epoch_id"],
        "lineage_ledger": orchestrator.lineage.build_lineage_ledger().as_dict(),
    }


def run_entrypoint(argv: Sequence[str] | None = None) -> int:
    """命令行统一入口，返回进程退出码。"""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    orchestrator = _build_orchestrator(args)

    if args.command == "serve":
        run_http_server(orchestrator, bind=args.bind, port=args.port)
        return 0

    if args.command == "ingest":
        expected_map: dict[str, int] | None = None
        if args.expected_versions:
            raw_map = json.loads(args.expected_versions)
            expected_map = {str(key): int(val) for key, val in raw_map.items()}
        output = orchestrator.ingest_tsv(
            args.input,
            expected_versions=expected_map,
            summary_note=args.note,
        )
        _emit_json(output)
        return 0

    if args.command == "search":
        query = DepthIntervalQuery(
            query_id="CLI-Q1",
            query_text=args.query,
            borehole_id=args.borehole or None,
            top_m=args.top,
            bottom_m=args.bottom,
            required_minerals=tuple(args.mineral or ()),
            top_k=args.top_k,
        )
        output = orchestrator.search_single(query, epoch_id=args.epoch)
        _emit_json(output)
        return 0

    if args.command == "revert":
        notice_path = Path(args.notice)
        doc = json.loads(notice_path.read_text(encoding="utf-8"))
        cmd = ErrataRevertCommand(
            errata_id=str(doc["errata_id"]),
            engineer=str(doc.get("engineer", "geology_engineer")),
            reason=str(doc["reason"]),
            retracted_sample_ids=tuple(str(sid) for sid in doc["retracted_sample_ids"]),
            target_epoch=int(doc["target_epoch"]),
        )
        output = orchestrator.revert_errata(cmd)
        _emit_json(output)
        return 0

    if args.command in {"errata-submit", "errata_submit", "submit-errata"}:
        doc = _load_errata_submission(orchestrator, Path(args.notice))
        output = orchestrator.submit_errata_entry(doc)
        _emit_json(output)
        return 0

    if args.command in {"supplement", "supplements", "receive-supplement"}:
        input_path = Path(args.input)
        if input_path.suffix.lower() == ".tsv":
            records = orchestrator.cleaner.read_tsv_records(input_path)
        else:
            doc = json.loads(input_path.read_text(encoding="utf-8"))
            if isinstance(doc, list):
                records = doc
            elif isinstance(doc, dict):
                records = doc.get("materials") or doc.get("records") or [doc]
            else:
                records = []
        output = orchestrator.receive_supplement_materials(records)
        _emit_json(output)
        return 0

    if args.command in {"adjudicate", "errata-adjudicate", "rerecord"}:
        doc = json.loads(Path(args.request).read_text(encoding="utf-8"))
        output = orchestrator.adjudicate_errata(doc)
        _emit_json(output)
        return 0

    if args.command in {"trace", "trace-number", "trace-original"}:
        output = orchestrator.trace_original_number(args.original_sample_id)
        _emit_json(output)
        return 0

    if args.command in {"errata-cases", "cases"}:
        output = orchestrator.list_errata_cases(errata_id=args.errata_id or None)
        _emit_json(output)
        return 0

    if args.command in {"errata-flow", "errata_demo"}:
        output = _run_errata_flow_demo(orchestrator, Path(args.data_dir))
        _emit_json(output)
        return 0

    if args.command == "lineage":
        kind = args.kind.strip().upper() or None
        events = [entry.as_dict() for entry in orchestrator.lineage.list_events(event_kind=kind, limit=args.limit)]
        ledger = orchestrator.lineage.build_lineage_ledger().as_dict()
        _emit_json({"ledger": ledger, "events": events})
        return 0

    if args.command == "demo":
        output = _run_demo(orchestrator, Path(args.data_dir))
        _emit_json(output)
        return 0

    parser.error(f"UNKNOWN_COMMAND:{args.command}")
    return 2
