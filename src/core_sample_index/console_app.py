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
