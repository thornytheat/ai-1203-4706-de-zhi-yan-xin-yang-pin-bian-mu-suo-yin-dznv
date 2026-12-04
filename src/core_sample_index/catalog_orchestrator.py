"""地质岩芯样品编目索引全链路编排层：串联清洗、清单、增量分段、撤回回滚、孔深检索、重排与谱系。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from core_sample_index.archive_lineage_log import ArchiveLineageService
from core_sample_index.borehole_record_clean import BoreholeRecordCleaner
from core_sample_index.core_repository import CoreCatalogStore
from core_sample_index.depth_interval_search import (
    DepthIntervalQuery,
    DepthIntervalSearcher,
    partition_depth_coverage,
)
from core_sample_index.errata_entry import ErrataEntryService
from core_sample_index.errata_entry.contracts import (
    ErrataAdjudication,
    ErrataEntrySubmission,
)
from core_sample_index.errata_revert_ctl import ErrataRevertCommand, ErrataRevertController
from core_sample_index.incremental_postings import (
    IncrementalPostingsBuilder,
    digest_rerank_profile,
)
from core_sample_index.lithology_manifest import LithologyManifestService
from core_sample_index.mineral_rerank_eval import (
    MineralRerankEvaluator,
    evaluate_ranking_batch,
)


def load_json_config(path: str | Path, fallback: dict[str, Any]) -> dict[str, Any]:
    """加载 JSON 配置文件，文件缺失时退回内置安全默认值。"""
    cfg_path = Path(path)
    if cfg_path.is_file():
        loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            merged = dict(fallback)
            merged.update(loaded)
            return merged
    return dict(fallback)


DEFAULT_STRATIGRAPHY_CFG: dict[str, Any] = {
    "ruleset_tag": "geo-strat-2026r1",
    "max_borehole_depth_m": 6000.0,
    "min_interval_thickness_m": 0.05,
    "density_bounds_g_cm3": [1.0, 8.5],
    "default_segment_size": 4,
}

DEFAULT_RERANK_CFG: dict[str, Any] = {
    "profile_tag": "mineral-rerank-2026r1",
    "temperature": 1.25,
    "lithology_weight": 2.4,
    "mineral_weight": 3.1,
    "depth_overlap_bonus": 1.8,
    "recovery_rate_weight": 0.9,
    "top_n": 6,
    "enable_bigram_terms": True,
}


class CoreCatalogOrchestrator:
    """组合 M1–M7 独立模块，为 CLI 与 HTTP 诊断接口提供统一编排能力。"""

    def __init__(
        self,
        db_file: str | Path,
        archive_dir: str | Path,
        stratigraphy_cfg_path: str | Path | None = None,
        rerank_cfg_path: str | Path | None = None,
    ) -> None:
        self.stratigraphy_cfg = (
            load_json_config(stratigraphy_cfg_path, DEFAULT_STRATIGRAPHY_CFG)
            if stratigraphy_cfg_path
            else dict(DEFAULT_STRATIGRAPHY_CFG)
        )
        self.rerank_profile = (
            load_json_config(rerank_cfg_path, DEFAULT_RERANK_CFG)
            if rerank_cfg_path
            else dict(DEFAULT_RERANK_CFG)
        )

        bounds_raw = self.stratigraphy_cfg.get("density_bounds_g_cm3", [1.0, 8.5])
        density_bounds = (float(bounds_raw[0]), float(bounds_raw[1]))
        segment_size = int(self.stratigraphy_cfg.get("default_segment_size", 4))

        self.store = CoreCatalogStore(db_file)
        self.cleaner = BoreholeRecordCleaner(
            max_depth_m=float(self.stratigraphy_cfg.get("max_borehole_depth_m", 6000.0)),
            min_thickness_m=float(self.stratigraphy_cfg.get("min_interval_thickness_m", 0.05)),
            density_bounds=density_bounds,
        )
        self.manifest = LithologyManifestService(self.store)
        self.postings = IncrementalPostingsBuilder(
            self.store,
            self.manifest,
            segment_size=segment_size,
        )
        self.revert_ctl = ErrataRevertController(
            self.store,
            self.manifest,
            self.postings,
        )
        self.searcher = DepthIntervalSearcher()
        self.reranker = MineralRerankEvaluator(self.rerank_profile)
        self.lineage = ArchiveLineageService(self.store, archive_dir)
        self.errata_entry = ErrataEntryService(
            self.store,
            self.manifest,
            self.postings,
            self.revert_ctl,
            cleaner=self.cleaner,
            lineage=self.lineage,
        )
        # 命名别名：勘误入口/复录控制/补测复检在编排层共享同一实现
        self.errata_entry_ctl = self.errata_entry
        self.errata_rerecord = self.errata_entry
        self.supplementary_retest = self.errata_entry

    def update_rerank_profile(self, overrides: Mapping[str, Any]) -> dict[str, Any]:
        """热更新重排/切词配置参数并刷新重排器实例，下一次检索自动触发缓存失效重建。"""
        updated = dict(self.rerank_profile)
        updated.update(overrides)
        self.rerank_profile = updated
        self.reranker = MineralRerankEvaluator(self.rerank_profile)
        return {
            "profile": dict(self.rerank_profile),
            "config_digest": digest_rerank_profile(self.rerank_profile),
        }

    def _annotate_lineage_tags(self, payload: dict[str, Any]) -> None:
        """为检索命中附加谱系标签，使当前检索能分清旧样、新证据与复录记录。"""
        try:
            tag_map = self.errata_entry.lineage_tag_map()
        except Exception:
            tag_map = {}

        def apply(item: dict[str, Any]) -> None:
            sample_id = str(item.get("sample_id", ""))
            tag = tag_map.get(sample_id) or {"record_role": "catalog"}
            item["lineage"] = tag
            item["record_role"] = tag.get("record_role", "catalog")
            if tag.get("original_sample_id"):
                item["original_sample_id"] = tag["original_sample_id"]

        reranked = payload.get("reranked")
        if isinstance(reranked, dict):
            for item in reranked.get("items", ()) or ():
                if isinstance(item, dict):
                    apply(item)
        search = payload.get("search")
        if isinstance(search, dict):
            for candidate in search.get("candidates", ()) or ():
                if isinstance(candidate, dict):
                    apply(candidate)
        batch = payload.get("reranked_batch")
        if isinstance(batch, dict):
            for result in batch.get("results", ()) or ():
                if isinstance(result, dict):
                    for item in result.get("items", ()) or ():
                        if isinstance(item, dict):
                            apply(item)

    def ingest_records(
        self,
        raw_records: Sequence[dict[str, Any]],
        expected_versions: dict[str, int] | None = None,
        summary_note: str = "",
    ) -> dict[str, Any]:
        """执行编目记录清洗、乐观锁入库、增量倒排世代发布与谱系快照落盘。"""
        cleaning = self.cleaner.clean_batch(raw_records)
        commit_report = self.manifest.commit_samples(
            cleaning.cleaned,
            expected_versions=expected_versions,
        )

        published_index = None
        publish_event = None
        if commit_report.inserted_ids or commit_report.updated_ids or self.postings.get_live_epoch() is None:
            published_index = self.postings.build_and_publish_epoch(
                profile=self.rerank_profile,
                summary_note=summary_note or f"ingest:{len(cleaning.cleaned)}_clean",
            )
            publish_event = self.lineage.record_epoch_publish_event(
                epoch_id=published_index.epoch.epoch_id,
                revert_seq=self.revert_ctl.current_revert_seq(),
                config_digest=published_index.epoch.config_digest,
                summary_note=published_index.epoch.summary_note,
                live_sample_count=len(published_index.samples_by_id),
                details={
                    "cleaned_count": len(cleaning.cleaned),
                    "quarantined_count": len(cleaning.quarantined),
                    "inserted_ids": list(commit_report.inserted_ids),
                    "updated_ids": list(commit_report.updated_ids),
                    "lock_conflicts": [c.as_dict() for c in commit_report.lock_conflicts],
                },
            )

        return {
            "cleaning": cleaning.as_dict(),
            "commit": commit_report.as_dict(),
            "epoch": published_index.as_summary() if published_index is not None else None,
            "lineage_event_id": publish_event.event_id if publish_event is not None else None,
            "snapshot_file": publish_event.snapshot_file if publish_event is not None else None,
        }

    def ingest_tsv(
        self,
        tsv_path: str | Path,
        expected_versions: dict[str, int] | None = None,
        summary_note: str = "",
    ) -> dict[str, Any]:
        """读取 TSV 岩芯编目台账并执行完整入库发布。"""
        rows = self.cleaner.read_tsv_records(tsv_path)
        note = summary_note or f"tsv:{Path(tsv_path).name}"
        return self.ingest_records(rows, expected_versions=expected_versions, summary_note=note)

    def search_single(
        self,
        query: DepthIntervalQuery,
        epoch_id: int | None = None,
        profile_override: Mapping[str, Any] | None = None,
        record_lineage: bool = True,
    ) -> dict[str, Any]:
        """在指定或当前生效世代上执行单条孔深区间检索与数值稳定重排，并记录谱系事件。"""
        effective_profile = dict(self.rerank_profile)
        if profile_override:
            effective_profile.update(profile_override)

        materialized = self.postings.acquire_index(effective_profile, epoch_id=epoch_id)
        raw_result = self.searcher.search_single(materialized, query)
        reranker = MineralRerankEvaluator(effective_profile)
        reranked = reranker.rerank_single(raw_result)

        event_entry = None
        if record_lineage:
            summary = (
                f"q={query.query_text or '*'} bh={query.borehole_id or 'ALL'} "
                f"win=[{query.top_m},{query.bottom_m})"
            )
            event_entry = self.lineage.record_search_event(
                reranked=reranked,
                revert_seq=self.revert_ctl.current_revert_seq(),
                query_summary=summary,
            )

        output = {
            "index_summary": materialized.as_summary(),
            "search": raw_result.as_dict(),
            "reranked": reranked.as_dict(),
            "lineage_event_id": event_entry.event_id if event_entry is not None else None,
            "snapshot_file": event_entry.snapshot_file if event_entry is not None else None,
        }
        self._annotate_lineage_tags(output)
        return output

    def search_batch(
        self,
        queries: Sequence[DepthIntervalQuery],
        epoch_id: int | None = None,
        relevance_map: Mapping[str, Sequence[str]] | None = None,
        cutoff_k: int = 5,
        batch_label: str = "cli_batch",
    ) -> dict[str, Any]:
        """执行批不变多查询检索与重排，可选输出多指标评估报告与谱系快照。"""
        materialized = self.postings.acquire_index(self.rerank_profile, epoch_id=epoch_id)
        raw_batch = self.searcher.search_batch(materialized, queries)
        reranked_batch = self.reranker.rerank_batch(raw_batch)
        event_entry = self.lineage.record_batch_search_event(
            reranked_batch=reranked_batch,
            revert_seq=self.revert_ctl.current_revert_seq(),
            batch_label=batch_label,
        )
        evaluation = (
            evaluate_ranking_batch(reranked_batch.results, relevance_map, cutoff_k=cutoff_k).as_dict()
            if relevance_map is not None
            else None
        )
        output = {
            "index_summary": materialized.as_summary(),
            "reranked_batch": reranked_batch.as_dict(),
            "evaluation": evaluation,
            "lineage_event_id": event_entry.event_id,
            "snapshot_file": event_entry.snapshot_file,
        }
        self._annotate_lineage_tags(output)
        return output

    def revert_errata(self, command: ErrataRevertCommand) -> dict[str, Any]:
        """执行勘误撤回、恢复安全世代样品并落盘回滚谱系快照。

        同一勘误单超时重试时返回首次回执与首次谱系指针，不新增撤回记录/世代/谱系事件。
        """
        replay = self.revert_ctl.lookup_idempotent(command)
        if replay is not None:
            receipt = replay["receipt"]
            event_id = replay.get("lineage_event_id")
            snapshot_file = ""
            if event_id:
                event = self.lineage.fetch_event(event_id)
                if event is not None:
                    snapshot_file = event.snapshot_file
            if not event_id:
                first_event = self.lineage.find_latest_revert_event_by_errata(command.errata_id.strip())
                if first_event is not None:
                    event_id = first_event.event_id
                    snapshot_file = first_event.snapshot_file
                    self.revert_ctl.attach_lineage_event(command.errata_id.strip(), event_id)
            return {
                "receipt": receipt.as_dict(),
                "monotonic_epochs_ok": self.revert_ctl.audit_epoch_monotonicity(),
                "lineage_event_id": event_id,
                "snapshot_file": snapshot_file,
                "idempotent_replay": True,
            }

        receipt = self.revert_ctl.execute_revert(command, profile=self.rerank_profile)
        cfg_digest = digest_rerank_profile(self.rerank_profile)
        event_entry = self.lineage.record_revert_event(receipt=receipt, config_digest=cfg_digest)
        self.revert_ctl.attach_lineage_event(command.errata_id.strip(), event_entry.event_id)
        return {
            "receipt": receipt.as_dict(),
            "monotonic_epochs_ok": self.revert_ctl.audit_epoch_monotonicity(),
            "lineage_event_id": event_entry.event_id,
            "snapshot_file": event_entry.snapshot_file,
            "idempotent_replay": False,
        }

    # ------------------------------------------------------------------
    # M8 勘误入口：联合提交 / 同号补测 / 原号追溯 / 复录裁定
    # ------------------------------------------------------------------

    def submit_errata_entry(
        self,
        submission: ErrataEntrySubmission | Mapping[str, Any],
        profile_override: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """勘误入口联合提交：增量入库与勘误撤回一次调用同时生效，重试返回首次结果。"""
        profile = dict(self.rerank_profile)
        if profile_override:
            profile.update(profile_override)
        if isinstance(submission, ErrataEntrySubmission):
            return self.errata_entry.submit(submission, profile)
        return self.errata_entry.submit_dict(submission, profile)

    def receive_supplement_materials(
        self,
        materials: Sequence[Mapping[str, Any]] | Mapping[str, Any],
        profile_override: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """同号补测件到库登记：证据入台账并作为新证据记录发布检索世代。"""
        profile = dict(self.rerank_profile)
        if profile_override:
            profile.update(profile_override)
        if isinstance(materials, Mapping):
            records = [materials]
        else:
            records = list(materials)
        return self.errata_entry.receive_materials(records, profile)

    def adjudicate_errata(
        self,
        decision: ErrataAdjudication | Mapping[str, Any],
        profile_override: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """依据补测材料裁定是否复录，并返回原号关联的目标记录。"""
        profile = dict(self.rerank_profile)
        if profile_override:
            profile.update(profile_override)
        if isinstance(decision, ErrataAdjudication):
            return self.errata_entry.adjudicate(decision, profile)
        return self.errata_entry.adjudicate_dict(decision, profile)

    def trace_original_number(self, original_sample_id: str) -> dict[str, Any]:
        """沿原号追溯旧样、各世代当时记录、撤回、补测来件、裁定与绑定链条。"""
        return self.errata_entry.trace_original_number(original_sample_id)

    def list_errata_cases(self, errata_id: str | None = None) -> dict[str, Any]:
        if errata_id:
            case = self.errata_entry.get_case(errata_id)
            return {"case": case, "cases": [case] if case else []}
        return {"cases": self.errata_entry.list_cases()}

    def list_supplemental_materials(
        self,
        original_sample_id: str | None = None,
        errata_id: str | None = None,
    ) -> dict[str, Any]:
        return {
            "materials": self.errata_entry.list_materials(
                original_sample_id=original_sample_id,
                errata_id=errata_id,
            )
        }

    # M8 常用方法别名（不同入口命名习惯的兼容门面）
    def submit_errata(
        self,
        submission: ErrataEntrySubmission | Mapping[str, Any],
        profile_override: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self.submit_errata_entry(submission, profile_override=profile_override)

    def register_supplemental_materials(
        self,
        materials: Sequence[Mapping[str, Any]] | Mapping[str, Any],
        profile_override: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self.receive_supplement_materials(materials, profile_override=profile_override)

    def adjudicate_rerecord(
        self,
        decision: ErrataAdjudication | Mapping[str, Any],
        profile_override: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self.adjudicate_errata(decision, profile_override=profile_override)

    def trace_by_original_sample_id(self, original_sample_id: str) -> dict[str, Any]:
        return self.trace_original_number(original_sample_id)

    def errata_trace(self, original_sample_id: str) -> dict[str, Any]:
        return self.trace_original_number(original_sample_id)

    def inspect_depth_coverage(
        self,
        borehole_id: str,
        boundaries_m: Sequence[float],
        epoch_id: int | None = None,
    ) -> dict[str, Any]:
        """检查目标钻孔在相邻半开区间下的孔深覆盖统计。"""
        materialized = self.postings.acquire_index(self.rerank_profile, epoch_id=epoch_id)
        report = partition_depth_coverage(materialized, borehole_id, boundaries_m)
        return report.as_dict()

    def health_status(self) -> dict[str, Any]:
        """汇总 SQLite WAL 模式、当前生效世代、撤回序号与谱系快照健康状态。"""
        live_epoch = self.postings.get_live_epoch()
        return {
            "status": "ok",
            "journal_mode": self.store.active_journal_mode(),
            "live_epoch_id": live_epoch.epoch_id if live_epoch is not None else 0,
            "config_digest": digest_rerank_profile(self.rerank_profile),
            "revert_seq": self.revert_ctl.current_revert_seq(),
            "active_samples": len(self.manifest.list_samples(state="active")),
            "retracted_samples": len(self.manifest.list_samples(state="retracted")),
        }
