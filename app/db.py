"""SQLite 持久化：一场核查会话、两路抄表读数、人工点数、核查结论快照。

并发模型（多进程 gunicorn 共用同一 SQLite 数据卷）
--------------------------------------------------
* 连接使用自动提交模式（``isolation_level=None``），事务全部显式开启；
* 写操作一律 ``BEGIN IMMEDIATE``：立即取得库级写锁，把
  「读当前已生效资料 -> 候选求解 -> 写入资料+新结论」整体串行化。
  后到者在锁内重新读库，看到的是先入库更正之后的资料，
  因此两笔相容的更正先后生效、合起来无解时后一笔在求解阶段被退回；
* 读操作包在显式读事务里：同一次请求的所有查询看到同一份已提交快照，
  页面/接口不会把「新资料」与「旧结论」拼在一起展示；
* 开启 WAL 并设置 busy_timeout：读不阻塞写、写不阻塞读，
  锁竞争时等待释放而不是立即报 database is locked。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    note        TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS readings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    gate        TEXT NOT NULL CHECK (gate IN ('in','out')),
    minute      INTEGER NOT NULL,
    value       INTEGER NOT NULL,
    UNIQUE (session_id, gate, minute)
);

CREATE TABLE IF NOT EXISTS manual_counts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    minute      INTEGER NOT NULL,
    count       INTEGER NOT NULL CHECK (count >= 0),
    UNIQUE (session_id, minute)
);

CREATE TABLE IF NOT EXISTS verifications (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id     INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    created_at     TEXT NOT NULL,
    status         TEXT NOT NULL CHECK (status IN ('ok','conflict')),
    T              INTEGER,
    peak_min       INTEGER,
    peak_max       INTEGER,
    peak_min_minutes TEXT,
    peak_max_minutes TEXT,
    curve_min      TEXT,
    curve_max      TEXT,
    upper_bounds   TEXT,
    conflicts      TEXT NOT NULL DEFAULT '[]',
    input_hash     TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_readings_session ON readings(session_id, gate, minute);
CREATE INDEX IF NOT EXISTS idx_manuals_session ON manual_counts(session_id, minute);
CREATE INDEX IF NOT EXISTS idx_verifications_session ON verifications(session_id, id);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def init_db(path: str) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout = 10000")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
    finally:
        conn.close()


def get_conn() -> sqlite3.Connection:
    if "db_conn" not in g:
        conn = sqlite3.connect(current_app.config["VENUE_DB"], isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 10000")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        g.db_conn = conn
    return g.db_conn


def close_conn(_exc: BaseException | None = None) -> None:
    conn = g.pop("db_conn", None)
    if conn is not None:
        conn.close()


# ---------------------------------------------------------------------------
# 事务与一致性
# ---------------------------------------------------------------------------

@contextmanager
def read_snapshot(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """读事务：事务内所有 SELECT 看到同一份已提交快照（WAL 下不阻塞写入）。"""
    conn.execute("BEGIN")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


@contextmanager
def write_txn(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """写事务：BEGIN IMMEDIATE 立即取得写锁，串行化并发写入。

    锁内重新读到的必是「先入库」事务提交后的最新资料；本事务的
    资料行与结论快照要么一起提交、要么一起回滚。
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def dataset_hash(in_rows, out_rows, manuals) -> str:
    """现场资料（两路读数 + 人工点）的规范哈希，用于标识一次已提交快照。"""
    payload = json.dumps(
        {
            "in": sorted((int(m), int(v)) for m, v in in_rows),
            "out": sorted((int(m), int(v)) for m, v in out_rows),
            "man": sorted((int(m), int(c)) for m, c in manuals),
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

def list_sessions(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute(
        "SELECT s.*, "
        "  (SELECT COUNT(*) FROM readings r WHERE r.session_id=s.id) AS reading_rows, "
        "  (SELECT COUNT(*) FROM manual_counts m WHERE m.session_id=s.id) AS manual_rows, "
        "  (SELECT v.peak_min FROM verifications v WHERE v.session_id=s.id "
        "     AND v.status='ok' ORDER BY v.id DESC LIMIT 1) AS peak_min, "
        "  (SELECT v.peak_max FROM verifications v WHERE v.session_id=s.id "
        "     AND v.status='ok' ORDER BY v.id DESC LIMIT 1) AS peak_max, "
        "  (SELECT v.created_at FROM verifications v WHERE v.session_id=s.id "
        "     ORDER BY v.id DESC LIMIT 1) AS last_checked_at "
        "FROM sessions s ORDER BY s.id DESC"
    ))


def get_session(conn: sqlite3.Connection, sid: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()


def get_readings(conn: sqlite3.Connection, sid: int) -> dict[str, list[tuple[int, int]]]:
    out: dict[str, list[tuple[int, int]]] = {"in": [], "out": []}
    for row in conn.execute(
        "SELECT gate, minute, value FROM readings WHERE session_id=? ORDER BY gate, minute",
        (sid,),
    ):
        out[row["gate"]].append((row["minute"], row["value"]))
    return out


def get_manuals(conn: sqlite3.Connection, sid: int) -> list[sqlite3.Row]:
    return list(conn.execute(
        "SELECT * FROM manual_counts WHERE session_id=? ORDER BY minute", (sid,)
    ))


def get_latest_ok_verification(conn: sqlite3.Connection, sid: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM verifications WHERE session_id=? AND status='ok' "
        "ORDER BY id DESC LIMIT 1",
        (sid,),
    ).fetchone()


def get_manual(conn: sqlite3.Connection, mid: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM manual_counts WHERE id=?", (mid,)).fetchone()


# ---------------------------------------------------------------------------
# 写入
# ---------------------------------------------------------------------------

def insert_verification(
    conn: sqlite3.Connection,
    sid: int,
    result: Any | None,
    *,
    status: str = "ok",
    conflicts: list[str] | None = None,
    input_hash: str = "",
) -> int:
    if result is None:
        cur = conn.execute(
            "INSERT INTO verifications(session_id, created_at, status, conflicts, input_hash) "
            "VALUES (?,?,?,?,?)",
            (sid, now_iso(), status, json.dumps(conflicts or [], ensure_ascii=False), input_hash),
        )
    else:
        cur = conn.execute(
            "INSERT INTO verifications("
            "session_id, created_at, status, T, peak_min, peak_max, "
            "peak_min_minutes, peak_max_minutes, curve_min, curve_max, upper_bounds, "
            "conflicts, input_hash) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                sid, now_iso(), status, result.T, result.peak_min, result.peak_max,
                json.dumps(result.peak_min_minutes),
                json.dumps(result.peak_max_minutes),
                json.dumps(result.curve_min),
                json.dumps(result.curve_max),
                json.dumps(result.upper_bounds),
                json.dumps(conflicts or [], ensure_ascii=False),
                input_hash,
            ),
        )
    return int(cur.lastrowid)


def create_session(
    conn: sqlite3.Connection,
    name: str,
    note: str,
    in_rows: list[tuple[int, int]],
    out_rows: list[tuple[int, int]],
    manuals: list[tuple[int, int]],
    result: Any,
) -> int:
    """创建会话并写入全部数据与首条核查结论（调用方负责 commit）。"""
    cur = conn.execute(
        "INSERT INTO sessions(name, created_at, note) VALUES (?,?,?)",
        (name, now_iso(), note),
    )
    sid = int(cur.lastrowid)
    conn.executemany(
        "INSERT INTO readings(session_id, gate, minute, value) VALUES (?,?,?,?)",
        [(sid, "in", m, v) for m, v in in_rows],
    )
    conn.executemany(
        "INSERT INTO readings(session_id, gate, minute, value) VALUES (?,?,?,?)",
        [(sid, "out", m, v) for m, v in out_rows],
    )
    conn.executemany(
        "INSERT INTO manual_counts(session_id, minute, count) VALUES (?,?,?)",
        [(sid, m, c) for m, c in manuals],
    )
    insert_verification(
        conn, sid, result,
        input_hash=dataset_hash(in_rows, out_rows, manuals),
    )
    return sid


def replace_reading_values(
    conn: sqlite3.Connection, sid: int, gate: str, values: dict[int, int]
) -> None:
    """按分钟覆盖读数；JSON 更正允许补登新分钟，故用 upsert 保证落库。"""
    conn.executemany(
        "INSERT INTO readings(session_id, gate, minute, value) VALUES (?,?,?,?) "
        "ON CONFLICT(session_id, gate, minute) DO UPDATE SET value=excluded.value",
        [(sid, gate, m, v) for m, v in values.items()],
    )


def upsert_manual(conn: sqlite3.Connection, sid: int, minute: int, count: int) -> int:
    existing = conn.execute(
        "SELECT id FROM manual_counts WHERE session_id=? AND minute=?", (sid, minute)
    ).fetchone()
    if existing:
        conn.execute("UPDATE manual_counts SET count=? WHERE id=?", (count, existing["id"]))
        return int(existing["id"])
    cur = conn.execute(
        "INSERT INTO manual_counts(session_id, minute, count) VALUES (?,?,?)",
        (sid, minute, count),
    )
    return int(cur.lastrowid)


def update_manual(conn: sqlite3.Connection, mid: int, minute: int, count: int) -> None:
    conn.execute(
        "UPDATE manual_counts SET minute=?, count=? WHERE id=?", (minute, count, mid)
    )


def delete_manual(conn: sqlite3.Connection, mid: int) -> None:
    conn.execute("DELETE FROM manual_counts WHERE id=?", (mid,))
