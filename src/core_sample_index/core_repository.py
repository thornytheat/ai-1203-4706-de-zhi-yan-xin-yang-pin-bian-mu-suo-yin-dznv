"""地质岩芯编目 SQLite WAL 存储仓库与原子 JSON 归档器。"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


CORE_DDL_SCRIPT = """
CREATE TABLE IF NOT EXISTS core_samples (
    sample_id TEXT PRIMARY KEY,
    borehole_id TEXT NOT NULL,
    top_m REAL NOT NULL,
    bottom_m REAL NOT NULL,
    lithology TEXT NOT NULL,
    minerals_json TEXT NOT NULL,
    bulk_density REAL NOT NULL,
    recovery_pct REAL NOT NULL,
    description TEXT NOT NULL,
    batch_code TEXT NOT NULL,
    state TEXT NOT NULL,
    row_version INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_core_samples_borehole_depth
ON core_samples(borehole_id, top_m, bottom_m);

CREATE TABLE IF NOT EXISTS posting_epochs (
    epoch_id INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_epoch INTEGER,
    config_digest TEXT NOT NULL,
    segment_count INTEGER NOT NULL,
    sample_ids_json TEXT NOT NULL,
    tombstones_json TEXT NOT NULL,
    is_live INTEGER NOT NULL,
    summary_note TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS errata_reverts (
    revert_seq INTEGER PRIMARY KEY AUTOINCREMENT,
    errata_id TEXT NOT NULL,
    engineer TEXT NOT NULL,
    reason TEXT NOT NULL,
    retracted_ids_json TEXT NOT NULL,
    before_epoch INTEGER NOT NULL,
    target_epoch INTEGER NOT NULL,
    after_epoch INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lineage_events (
    event_id TEXT PRIMARY KEY,
    event_kind TEXT NOT NULL,
    epoch_id INTEGER NOT NULL,
    revert_seq INTEGER NOT NULL,
    config_digest TEXT NOT NULL,
    query_summary TEXT NOT NULL,
    hit_count INTEGER NOT NULL,
    snapshot_file TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
"""


def now_utc_stamp() -> str:
    """生成精确到秒的 UTC ISO 时间字符串。"""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def write_json_atomically(dest: str | Path, document: dict[str, Any]) -> Path:
    """使用临时文件落盘并原子替换目标路径，避免半写损坏。"""
    out_path = Path(dest)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    raw_fd, temp_name = tempfile.mkstemp(
        prefix=".core_snap_",
        suffix=".part",
        dir=str(out_path.parent),
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(raw_fd, "w", encoding="utf-8") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, out_path)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise
    return out_path


class CoreCatalogStore:
    """面向岩芯编目清单、倒排世代与勘误谱系的 SQLite WAL 持久层。"""

    def __init__(self, db_file: str | Path) -> None:
        self.db_file = Path(db_file)
        self.db_file.parent.mkdir(parents=True, exist_ok=True)
        self._guard = threading.RLock()
        self._bootstrap()

    def _open_conn(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.db_file), timeout=25.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL;")
        connection.execute("PRAGMA synchronous=NORMAL;")
        connection.execute("PRAGMA busy_timeout=5000;")
        return connection

    def _bootstrap(self) -> None:
        with self._guard:
            conn = self._open_conn()
            try:
                conn.executescript(CORE_DDL_SCRIPT)
                conn.commit()
            finally:
                conn.close()

    @contextmanager
    def write_session(self) -> Iterator[sqlite3.Connection]:
        """受互斥锁保护的写事务会话。"""
        with self._guard:
            conn = self._open_conn()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def query_rows(self, statement: str, args: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        """执行只读 SQL 并返回字典记录列表。"""
        with self._guard:
            conn = self._open_conn()
            try:
                cursor = conn.execute(statement, args)
                return [dict(item) for item in cursor.fetchall()]
            finally:
                conn.close()

    def query_single(self, statement: str, args: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        """执行只读 SQL 并返回首条记录或 None。"""
        rows = self.query_rows(statement, args)
        return rows[0] if rows else None

    def active_journal_mode(self) -> str:
        """读取 SQLite 当前日志模式（应为 wal）。"""
        row = self.query_single("PRAGMA journal_mode;")
        if not row:
            return "unknown"
        return str(next(iter(row.values()))).lower()
