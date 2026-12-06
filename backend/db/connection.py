from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Generator, Iterator

from backend.config import DB_PATH, SEED_PATH
from backend.db.schema import SCHEMA_SQL

UTC_FMT = "%Y-%m-%dT%H:%M:%SZ"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime(UTC_FMT)


def _hash_password(raw: str) -> str:
    return hashlib.sha256(f"glassdraw::{raw}".encode("utf-8")).hexdigest()


def get_connection() -> sqlite3.Connection:
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    # timeout + busy_timeout：开段事务与风机反馈写入并发时，写锁等待而非立刻 SQLITE_BUSY
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


@contextmanager
def db_session() -> Generator[sqlite3.Connection, None, None]:
    conn = get_connection()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _migrate_schema(conn: sqlite3.Connection) -> None:
    """对旧版数据库做幂等补列/回填（CREATE TABLE IF NOT EXISTS 不会给已有表加列）。"""
    run_cols = {r[1] for r in conn.execute("PRAGMA table_info(furnace_runs)").fetchall()}
    run_columns = [
        ("current_segment_no",
         "ALTER TABLE furnace_runs ADD COLUMN current_segment_no INTEGER NOT NULL DEFAULT 1"),
        ("fan_feedback_ok",
         "ALTER TABLE furnace_runs ADD COLUMN fan_feedback_ok INTEGER NOT NULL DEFAULT 1"),
        ("fan_feedback_at",
         "ALTER TABLE furnace_runs ADD COLUMN fan_feedback_at TEXT"),
    ]
    for col, ddl in run_columns:
        if col not in run_cols:
            conn.execute(ddl)

    curve_cols = {r[1] for r in conn.execute("PRAGMA table_info(anneal_curves)").fetchall()}
    if "started_at" not in curve_cols:
        conn.execute("ALTER TABLE anneal_curves ADD COLUMN started_at TEXT")

    # 权威段号回填：取该机次已进入 running/finished/logged 的最大段号；
    # 没有任何已启动段时回到 1。
    conn.execute(
        """
        UPDATE furnace_runs
        SET current_segment_no = COALESCE(
            (SELECT MAX(c.segment_no) FROM anneal_curves c
             WHERE c.run_id = furnace_runs.id
               AND c.segment_status IN ('running', 'finished', 'logged')),
            1)
        """
    )


def init_database(force_seed: bool = False) -> None:
    with db_session() as conn:
        conn.executescript(SCHEMA_SQL)
        _migrate_schema(conn)
        cur = conn.execute("SELECT COUNT(*) AS c FROM users")
        count = int(cur.fetchone()["c"])
        if count == 0 or force_seed:
            _load_seed(conn)


def _load_seed(conn: sqlite3.Connection) -> None:
    if not SEED_PATH.exists():
        _minimal_seed(conn)
        return
    payload = json.loads(SEED_PATH.read_text(encoding="utf-8"))
    for table in (
        "users",
        "maint_plates",
        "kiln_slots",
        "furnace_runs",
        "anneal_curves",
        "segment_chronicles",
        "wall_gauges",
        "ship_lots",
        "stress_stamps",
        "shadow_holds",
        "mutex_events",
    ):
        rows = payload.get(table, [])
        if not rows:
            continue
        cols = list(rows[0].keys())
        if table == "users" and "password" in cols:
            cols = [c for c in cols if c != "password"] + ["password_hash"]
        placeholders = ",".join("?" for _ in cols)
        sql = f"INSERT OR REPLACE INTO {table} ({','.join(cols)}) VALUES ({placeholders})"
        for row in rows:
            item = dict(row)
            if table == "users" and "password" in row:
                item["password_hash"] = _hash_password(item.pop("password", ""))
            conn.execute(sql, [item[c] for c in cols])


def _minimal_seed(conn: sqlite3.Connection) -> None:
    now = _utc_now()
    conn.execute(
        "INSERT INTO users (username, password_hash, display_name, role, active, created_at)"
        " VALUES (?,?,?,?,?,?)",
        ("op01", _hash_password("op01"), "一线操作员", "operator", 1, now),
    )
    conn.execute(
        "INSERT INTO kiln_slots (slot_code, zone, capacity_tubes, occupied_count, cooling_lane)"
        " VALUES (?,?,?,?,?)",
        ("K-A01", "退火段", 120, 0, 0),
    )


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {k: row[k] for k in row.keys()}


def fetch_all(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    cur = conn.execute(sql, params)
    return [row_to_dict(r) for r in cur.fetchall()]  # type: ignore[misc]


def fetch_one(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
    cur = conn.execute(sql, params)
    return row_to_dict(cur.fetchone())
