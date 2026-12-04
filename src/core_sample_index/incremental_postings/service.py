"""M3 增量倒排分段构建服务：支持分段发布、Tombstone 过滤与版本+配置摘要缓存失效。"""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from typing import Any, Iterable

from core_sample_index.borehole_record_clean import extract_geology_anchors
from core_sample_index.core_repository import CoreCatalogStore, now_utc_stamp
from core_sample_index.incremental_postings.contracts import (
    CoreEpochRecord,
    InvertedSegment,
    MaterializedCoreIndex,
)
from core_sample_index.lithology_manifest import LithologyManifestService, ManifestSampleRow


def digest_rerank_profile(profile: dict[str, Any]) -> str:
    """对索引切词与重排配置生成稳定哈希摘要，驱动缓存失效判定。"""
    encoded = json.dumps(profile, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def check_pipeline_acyclic(graph: dict[str, Iterable[str]]) -> list[str]:
    """采用三色深度优先搜索校验分段计算图无环，遇环立即抛出 ValueError。"""
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=visited
    topo: list[str] = []

    def visit(node: str) -> None:
        mark = state.get(node, 0)
        if mark == 1:
            raise ValueError(f"POSTINGS_DAG_CYCLE_AT:{node}")
        if mark == 2:
            return
        state[node] = 1
        for dep in sorted(graph.get(node, ())):
            visit(dep)
        state[node] = 2
        topo.append(node)

    for key in sorted(graph.keys()):
        if state.get(key, 0) == 0:
            visit(key)
    return topo


class IncrementalPostingsBuilder:
    """构建并缓存钻孔岩芯的岩性/矿物增量分段倒排索引。"""

    BUILD_GRAPH: dict[str, tuple[str, ...]] = {
        "load_manifest": (),
        "tokenize_lithology": ("load_manifest",),
        "partition_segments": ("tokenize_lithology",),
        "publish_epoch": ("partition_segments",),
    }

    def __init__(
        self,
        store: CoreCatalogStore,
        manifest: LithologyManifestService,
        segment_size: int = 4,
    ) -> None:
        self.store = store
        self.manifest = manifest
        self.segment_size = max(1, int(segment_size))
        self._index_cache: dict[str, MaterializedCoreIndex] = {}
        self._rebuild_count = 0

    @property
    def rebuild_count(self) -> int:
        """返回真实物化分段索引的累计次数。"""
        return self._rebuild_count

    def drop_cache(self) -> int:
        """主动清空所有内存倒排分段缓存。"""
        dropped = len(self._index_cache)
        self._index_cache.clear()
        return dropped

    def _row_to_epoch(self, row: dict[str, Any]) -> CoreEpochRecord:
        return CoreEpochRecord(
            epoch_id=int(row["epoch_id"]),
            parent_epoch=int(row["parent_epoch"]) if row["parent_epoch"] is not None else None,
            config_digest=str(row["config_digest"]),
            segment_count=int(row["segment_count"]),
            sample_ids=tuple(json.loads(str(row["sample_ids_json"]))),
            tombstones=tuple(json.loads(str(row["tombstones_json"]))),
            is_live=bool(int(row["is_live"])),
            summary_note=str(row["summary_note"]),
            created_at=str(row["created_at"]),
        )

    def build_and_publish_epoch(
        self,
        profile: dict[str, Any],
        summary_note: str = "",
        explicit_sample_ids: Iterable[str] | None = None,
        tombstones: Iterable[str] = (),
        parent_epoch: int | None = None,
    ) -> MaterializedCoreIndex:
        """基于当前活跃岩芯或显式样品集合构建增量倒排分段并签发新世代。

        每个世代在发布事务内冻结所辖样品的完整记录到 sample_epoch_snapshots，
        使后续回查/回退该世代时岩性与孔深始终按发布当时的记录呈现。
        """
        check_pipeline_acyclic(self.BUILD_GRAPH)
        cfg_digest = digest_rerank_profile(profile)
        # 累积撤回集：显式 Tombstone 与清单中当前 retracted 样品取并集，
        # 保证即使是常规发版（未显式传 Tombstone）也不会重新放出已撤样品。
        tombstone_set = set(tombstones)
        tombstone_set.update(row.sample_id for row in self.manifest.list_samples(state="retracted"))

        if explicit_sample_ids is not None:
            candidates = self.manifest.list_samples(sample_ids=explicit_sample_ids)
        else:
            candidates = self.manifest.list_samples(state="active")

        live_rows = [
            row
            for row in candidates
            if row.sample_id not in tombstone_set and row.state != "retracted"
        ]
        live_ids = tuple(sorted(row.sample_id for row in live_rows))
        tombstone_tuple = tuple(sorted(tombstone_set))
        seg_count = max(1, (len(live_ids) + self.segment_size - 1) // self.segment_size) if live_ids else 0
        stamp = now_utc_stamp()

        prev = self.get_live_epoch()
        resolved_parent = parent_epoch if parent_epoch is not None else (prev.epoch_id if prev else None)

        with self.store.write_session() as conn:
            conn.execute("UPDATE posting_epochs SET is_live = 0 WHERE is_live = 1")
            cur = conn.execute(
                """
                INSERT INTO posting_epochs
                (parent_epoch, config_digest, segment_count, sample_ids_json,
                 tombstones_json, is_live, summary_note, created_at)
                VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    resolved_parent,
                    cfg_digest,
                    seg_count,
                    json.dumps(list(live_ids), ensure_ascii=False),
                    json.dumps(list(tombstone_tuple), ensure_ascii=False),
                    summary_note,
                    stamp,
                ),
            )
            epoch_id = int(cur.lastrowid)
            for row in live_rows:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO sample_epoch_snapshots
                    (epoch_id, sample_id, record_json, frozen_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        epoch_id,
                        row.sample_id,
                        json.dumps(row.as_dict(), ensure_ascii=False),
                        stamp,
                    ),
                )

        epoch = CoreEpochRecord(
            epoch_id=epoch_id,
            parent_epoch=resolved_parent,
            config_digest=cfg_digest,
            segment_count=seg_count,
            sample_ids=live_ids,
            tombstones=tombstone_tuple,
            is_live=True,
            summary_note=summary_note,
            created_at=stamp,
        )
        # 签发新世代后立即清理旧缓存
        self.drop_cache()
        return self._materialize(epoch, live_rows, profile)

    def acquire_index(
        self,
        profile: dict[str, Any],
        epoch_id: int | None = None,
    ) -> MaterializedCoreIndex:
        """获取指定世代或当前生效世代的倒排索引；版本或配置变更时自动失效重建。"""
        epoch = self.get_epoch(epoch_id) if epoch_id is not None else self.get_live_epoch()
        if epoch is None:
            raise ValueError(f"CORE_EPOCH_NOT_AVAILABLE:{epoch_id}")

        cfg_digest = digest_rerank_profile(profile)
        token = f"epoch:{epoch.epoch_id}|cfg:{cfg_digest}"
        hit = self._index_cache.get(token)
        if hit is not None:
            return MaterializedCoreIndex(
                epoch=hit.epoch,
                cache_token=hit.cache_token,
                segments=hit.segments,
                samples_by_id=hit.samples_by_id,
                term_doc_freq=hit.term_doc_freq,
                from_cache=True,
            )

        # 淘汰同世代但旧配置摘要的缓存项
        obsolete = [key for key in self._index_cache if key.startswith(f"epoch:{epoch.epoch_id}|") and key != token]
        for key in obsolete:
            self._index_cache.pop(key, None)

        # 优先使用世代发布时冻结的记录快照：回查旧世代时岩性/孔深按当时记录呈现；
        # 对没有快照的历史库（如外部直接写入的世代）回退到当前清单行。
        snapshot_rows = self.get_epoch_snapshot_rows(epoch.epoch_id)
        if snapshot_rows:
            rows = snapshot_rows
        else:
            rows = self.manifest.list_samples(sample_ids=epoch.sample_ids)
        tombstone_set = set(epoch.tombstones)
        usable = [r for r in rows if r.sample_id not in tombstone_set and r.state != "retracted"]
        return self._materialize(epoch, usable, profile)

    def get_epoch_snapshot_rows(self, epoch_id: int) -> list[ManifestSampleRow]:
        """读取指定世代冻结的全部样品记录（按 sample_id 排序）；无快照时返回空列表。"""
        records = self.store.query_rows(
            "SELECT record_json FROM sample_epoch_snapshots WHERE epoch_id = ? ORDER BY sample_id ASC",
            (int(epoch_id),),
        )
        return [self.manifest.row_from_dict(json.loads(str(item["record_json"]))) for item in records]

    def _materialize(
        self,
        epoch: CoreEpochRecord,
        rows: list[ManifestSampleRow],
        profile: dict[str, Any],
    ) -> MaterializedCoreIndex:
        enable_bigrams = bool(profile.get("enable_bigram_terms", True))
        lith_w = max(1, int(round(float(profile.get("lithology_weight", 2.4)))))
        min_w = max(1, int(round(float(profile.get("mineral_weight", 3.1)))))

        sorted_rows = sorted(rows, key=lambda r: (r.borehole_id, r.top_m, r.sample_id))
        segments: list[InvertedSegment] = []
        samples_by_id: dict[str, dict[str, Any]] = {}
        df_counter: Counter[str] = Counter()

        for seg_idx in range(0, len(sorted_rows), self.segment_size):
            chunk = sorted_rows[seg_idx : seg_idx + self.segment_size]
            postings: dict[str, list[tuple[str, int]]] = defaultdict(list)
            chunk_ids: list[str] = []

            for row in chunk:
                chunk_ids.append(row.sample_id)
                tf: Counter[str] = Counter()
                for anchor in extract_geology_anchors(row.lithology, "lithology"):
                    if not enable_bigrams and len(anchor.norm_term) == 2 and anchor.norm_term.isalpha():
                        continue
                    tf[anchor.norm_term] += lith_w
                for mineral in row.minerals:
                    tf[f"mineral:{mineral}"] += min_w
                    for anchor in extract_geology_anchors(mineral, "minerals"):
                        tf[anchor.norm_term] += min_w
                for anchor in extract_geology_anchors(row.description, "description"):
                    if not enable_bigrams and len(anchor.norm_term) == 2:
                        continue
                    tf[anchor.norm_term] += 1
                tf[f"bh:{row.borehole_id.lower()}"] += 2

                samples_by_id[row.sample_id] = {
                    **row.as_dict(),
                    "term_freqs": dict(tf),
                    "doc_token_total": sum(tf.values()),
                }
                for term, freq in tf.items():
                    df_counter[term] += 1
                    postings[term].append((row.sample_id, freq))

            segments.append(
                InvertedSegment(
                    segment_id=f"seg-{epoch.epoch_id}-{seg_idx // self.segment_size:02d}",
                    sample_ids=tuple(chunk_ids),
                    term_postings={term: tuple(items) for term, items in postings.items()},
                )
            )

        cfg_digest = digest_rerank_profile(profile)
        token = f"epoch:{epoch.epoch_id}|cfg:{cfg_digest}"
        built = MaterializedCoreIndex(
            epoch=epoch,
            cache_token=token,
            segments=tuple(segments),
            samples_by_id=samples_by_id,
            term_doc_freq=dict(df_counter),
            from_cache=False,
        )
        self._index_cache[token] = built
        self._rebuild_count += 1
        return built

    def get_live_epoch(self) -> CoreEpochRecord | None:
        row = self.store.query_single(
            "SELECT * FROM posting_epochs WHERE is_live = 1 ORDER BY epoch_id DESC LIMIT 1"
        )
        return self._row_to_epoch(row) if row is not None else None

    def get_epoch(self, epoch_id: int) -> CoreEpochRecord | None:
        row = self.store.query_single(
            "SELECT * FROM posting_epochs WHERE epoch_id = ?",
            (int(epoch_id),),
        )
        return self._row_to_epoch(row) if row is not None else None

    def list_epochs(self) -> list[CoreEpochRecord]:
        return [
            self._row_to_epoch(r)
            for r in self.store.query_rows("SELECT * FROM posting_epochs ORDER BY epoch_id ASC")
        ]
