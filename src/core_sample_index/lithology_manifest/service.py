"""M2 钻孔岩芯清单库服务：SQLite WAL 持久化与基于 row_version 的乐观锁控制。"""

from __future__ import annotations

import json
from typing import Iterable

from core_sample_index.borehole_record_clean import CleanedCoreSample
from core_sample_index.core_repository import CoreCatalogStore, now_utc_stamp
from core_sample_index.lithology_manifest.contracts import (
    ManifestCommitReport,
    ManifestSampleRow,
    OptimisticLockConflict,
)


class LithologyManifestService:
    """管理钻孔岩芯样品清单的写入、版本受控更新与状态转换。"""

    def __init__(self, store: CoreCatalogStore) -> None:
        self.store = store

    def _deserialize(self, row: dict) -> ManifestSampleRow:
        return ManifestSampleRow(
            sample_id=str(row["sample_id"]),
            borehole_id=str(row["borehole_id"]),
            top_m=float(row["top_m"]),
            bottom_m=float(row["bottom_m"]),
            lithology=str(row["lithology"]),
            minerals=tuple(json.loads(str(row["minerals_json"]))),
            bulk_density=float(row["bulk_density"]),
            recovery_pct=float(row["recovery_pct"]),
            description=str(row["description"]),
            batch_code=str(row["batch_code"]),
            state=str(row["state"]),
            row_version=int(row["row_version"]),
            updated_at=str(row["updated_at"]),
        )

    def row_from_dict(self, data: dict) -> ManifestSampleRow:
        """从世代快照 JSON 字典还原不可变清单记录（minerals 归一为元组）。"""
        minerals = data.get("minerals", ())
        if isinstance(minerals, str):
            minerals = json.loads(minerals)
        return ManifestSampleRow(
            sample_id=str(data["sample_id"]),
            borehole_id=str(data["borehole_id"]),
            top_m=float(data["top_m"]),
            bottom_m=float(data["bottom_m"]),
            lithology=str(data["lithology"]),
            minerals=tuple(str(item) for item in minerals),
            bulk_density=float(data["bulk_density"]),
            recovery_pct=float(data["recovery_pct"]),
            description=str(data.get("description", "")),
            batch_code=str(data.get("batch_code", "B-UNSPECIFIED")),
            state=str(data.get("state", "active")),
            row_version=int(data.get("row_version", 1)),
            updated_at=str(data.get("updated_at", "")),
        )

    def commit_samples(
        self,
        samples: Iterable[CleanedCoreSample],
        expected_versions: dict[str, int] | None = None,
    ) -> ManifestCommitReport:
        """持久化一批岩芯样品；更新已存在样品时强制校验乐观锁版本号防陈旧覆盖。"""
        version_map = expected_versions or {}
        inserted: list[str] = []
        updated: list[str] = []
        conflicts: list[OptimisticLockConflict] = []
        stamp = now_utc_stamp()

        with self.store.write_session() as conn:
            for item in samples:
                existing = conn.execute(
                    "SELECT row_version, state FROM core_samples WHERE sample_id = ?",
                    (item.sample_id,),
                ).fetchone()
                minerals_json = json.dumps(list(item.minerals), ensure_ascii=False)

                if existing is None:
                    # 若调用方显式期待非 0 版本号但记录并不存在，拒绝写入
                    if item.sample_id in version_map and version_map[item.sample_id] != 0:
                        conflicts.append(
                            OptimisticLockConflict(
                                sample_id=item.sample_id,
                                expected_version=int(version_map[item.sample_id]),
                                actual_version=0,
                                reason="目标样品不存在，但提交携带了非零期望版本号",
                            )
                        )
                        continue
                    conn.execute(
                        """
                        INSERT INTO core_samples
                        (sample_id, borehole_id, top_m, bottom_m, lithology, minerals_json,
                         bulk_density, recovery_pct, description, batch_code, state, row_version, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', 1, ?)
                        """,
                        (
                            item.sample_id,
                            item.borehole_id,
                            item.top_m,
                            item.bottom_m,
                            item.lithology,
                            minerals_json,
                            item.bulk_density,
                            item.recovery_pct,
                            item.description,
                            item.batch_code,
                            stamp,
                        ),
                    )
                    inserted.append(item.sample_id)
                    continue

                actual_ver = int(existing["row_version"])
                if item.sample_id not in version_map:
                    conflicts.append(
                        OptimisticLockConflict(
                            sample_id=item.sample_id,
                            expected_version=-1,
                            actual_version=actual_ver,
                            reason="覆盖已有岩芯样品必须显式提供 expected_version，拒绝无锁覆盖",
                        )
                    )
                    continue

                expected_ver = int(version_map[item.sample_id])
                if expected_ver != actual_ver:
                    conflicts.append(
                        OptimisticLockConflict(
                            sample_id=item.sample_id,
                            expected_version=expected_ver,
                            actual_version=actual_ver,
                            reason=f"陈旧提交被乐观锁拦截: expected_version={expected_ver}, actual_version={actual_ver}",
                        )
                    )
                    continue

                cursor = conn.execute(
                    """
                    UPDATE core_samples
                    SET borehole_id = ?, top_m = ?, bottom_m = ?, lithology = ?,
                        minerals_json = ?, bulk_density = ?, recovery_pct = ?,
                        description = ?, batch_code = ?, state = 'active',
                        row_version = row_version + 1, updated_at = ?
                    WHERE sample_id = ? AND row_version = ?
                    """,
                    (
                        item.borehole_id,
                        item.top_m,
                        item.bottom_m,
                        item.lithology,
                        minerals_json,
                        item.bulk_density,
                        item.recovery_pct,
                        item.description,
                        item.batch_code,
                        stamp,
                        item.sample_id,
                        expected_ver,
                    ),
                )
                if cursor.rowcount == 1:
                    updated.append(item.sample_id)
                else:
                    conflicts.append(
                        OptimisticLockConflict(
                            sample_id=item.sample_id,
                            expected_version=expected_ver,
                            actual_version=actual_ver,
                            reason="并发写入导致乐观锁条件更新未命中",
                        )
                    )

        return ManifestCommitReport(
            inserted_ids=tuple(inserted),
            updated_ids=tuple(updated),
            lock_conflicts=tuple(conflicts),
        )

    def fetch_sample(self, sample_id: str) -> ManifestSampleRow | None:
        """按样品主键查询单条清单记录（含当前 row_version）。"""
        row = self.store.query_single(
            "SELECT * FROM core_samples WHERE sample_id = ?",
            (sample_id,),
        )
        return self._deserialize(row) if row is not None else None

    def list_samples(
        self,
        state: str | None = None,
        borehole_id: str | None = None,
        sample_ids: Iterable[str] | None = None,
    ) -> list[ManifestSampleRow]:
        """按状态、钻孔编号或样品 ID 集合检索岩芯清单。"""
        where: list[str] = []
        params: list[object] = []
        if state is not None:
            where.append("state = ?")
            params.append(state)
        if borehole_id is not None:
            where.append("borehole_id = ?")
            params.append(borehole_id.strip().upper())
        if sample_ids is not None:
            id_list = list(sample_ids)
            if not id_list:
                return []
            marks = ",".join("?" for _ in id_list)
            where.append(f"sample_id IN ({marks})")
            params.extend(id_list)

        sql = "SELECT * FROM core_samples"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY borehole_id ASC, top_m ASC, sample_id ASC"
        return [self._deserialize(r) for r in self.store.query_rows(sql, tuple(params))]

    def mark_sample_states(self, sample_ids: Iterable[str], target_state: str) -> int:
        """批量变更样品状态（如勘误撤回标记 retracted 或回滚恢复 active），同时递增版本号。"""
        ids = list(sample_ids)
        if not ids:
            return 0
        marks = ",".join("?" for _ in ids)
        stamp = now_utc_stamp()
        with self.store.write_session() as conn:
            cur = conn.execute(
                f"""
                UPDATE core_samples
                SET state = ?, row_version = row_version + 1, updated_at = ?
                WHERE sample_id IN ({marks})
                """,
                tuple([target_state, stamp, *ids]),
            )
            return int(cur.rowcount)

    def restore_sample_records(self, records: Iterable[ManifestSampleRow]) -> int:
        """按目标世代冻结快照还原岩性/孔深等全部编目字段（回退旧世代时按当时记录呈现）。

        仅还原字段内容并递增 row_version，不直接改动 state（状态由勘误流程统一转换）。
        """
        rows = list(records)
        if not rows:
            return 0
        stamp = now_utc_stamp()
        restored = 0
        with self.store.write_session() as conn:
            for row in rows:
                cur = conn.execute(
                    """
                    UPDATE core_samples
                    SET borehole_id = ?, top_m = ?, bottom_m = ?, lithology = ?,
                        minerals_json = ?, bulk_density = ?, recovery_pct = ?,
                        description = ?, batch_code = ?,
                        row_version = row_version + 1, updated_at = ?
                    WHERE sample_id = ?
                    """,
                    (
                        row.borehole_id,
                        row.top_m,
                        row.bottom_m,
                        row.lithology,
                        json.dumps(list(row.minerals), ensure_ascii=False),
                        row.bulk_density,
                        row.recovery_pct,
                        row.description,
                        row.batch_code,
                        stamp,
                        row.sample_id,
                    ),
                )
                restored += int(cur.rowcount)
        return restored
