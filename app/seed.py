"""把随仓库附带的样例载入 SQLite（幂等），并立即完成一次峰值核查。

Docker 入口与本地 `python -m app.seed` 都会调用；交付测试也可直接调用
``seed_sample`` 在临时数据库中重建样例。
"""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

from .csvio import read_manual_file, read_readings_file
from .db import create_session, init_db
from .solver import solve

DEFAULT_SAMPLE_DIR = Path(__file__).resolve().parent.parent / "sample"
DEFAULT_DB = Path(__file__).resolve().parent.parent / "data" / "venue.db"
SAMPLE_NAME = "样例 · 120 分钟展馆高峰（错峰抄表 + 人工点数）"
SAMPLE_NOTE = (
    "随交付附带的样例：第 0 分钟开场空馆，会话长 120 分钟；"
    "进闸抄表于 0/30/60/90/120 分钟，出闸抄表于 0/20/50/80/120 分钟（中间时刻错开）；"
    "第 45/75/100 分钟有人工点数 90/110/70。"
)


def load_sample(sample_dir: str | Path | None = None):
    d = Path(sample_dir or os.environ.get("SAMPLE_DIR") or DEFAULT_SAMPLE_DIR)
    in_rows = read_readings_file(d / "in_readings.csv", "进闸闸机")
    out_rows = read_readings_file(d / "out_readings.csv", "出闸闸机")
    manuals = read_manual_file(d / "manual_counts.csv")
    return in_rows, out_rows, manuals


def seed_sample(
    db_path: str | Path | None = None,
    sample_dir: str | Path | None = None,
    *,
    name: str = SAMPLE_NAME,
) -> tuple[int, bool]:
    """返回 (session_id, 是否本次新建)。已有会话时不重复播种。"""
    db_path = str(db_path or os.environ.get("VENUE_DB") or DEFAULT_DB)
    init_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT id FROM sessions ORDER BY id LIMIT 1").fetchone()
        if row is not None:
            return int(row["id"]), False

        in_rows, out_rows, manuals = load_sample(sample_dir)
        result = solve(in_rows, out_rows, manuals)
        sid = create_session(
            conn,
            name,
            SAMPLE_NOTE,
            [(r.minute, r.value) for r in in_rows],
            [(r.minute, r.value) for r in out_rows],
            [(m.minute, m.count) for m in manuals],
            result,
        )
        conn.commit()
        print(
            f"[seed] 已写入样例会话 id={sid}：T={result.T}，"
            f"最低可达峰值={result.peak_min}（第 {result.peak_min_minutes} 分钟末），"
            f"最高可达峰值={result.peak_max}（第 {result.peak_max_minutes} 分钟末）"
        )
        return sid, True
    finally:
        conn.close()


def main() -> int:
    try:
        _sid, created = seed_sample()
        if not created:
            print("[seed] 数据库中已有会话，跳过播种（如需重建请删除 VENUE_DB 指向的数据库文件）")
        return 0
    except Exception as exc:  # noqa: BLE001 - 入口需要非零退出并打印原因
        print(f"[seed] 样例播种/核查失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
