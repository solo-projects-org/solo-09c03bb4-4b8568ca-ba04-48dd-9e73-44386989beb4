#!/usr/bin/env python3
"""并发语义交付核查：真实多进程服务（gunicorn 2 worker）+ 临时 SQLite 数据卷。

对照任务要求覆盖：
  1. 相容的两笔更正同时提交 -> 都生效，现行结论与合并后的资料一致；
  2. 合起来无解的两笔更正同时提交 -> 恰一笔成功：先入库的保留，
     后一笔 409 并附冲突说明；随后再提交该笔仍 409，状态不变；
  3. 重新核查与更正并发 -> 现行结论始终与当时已生效资料一致
     （更正先入库时，按旧资料重算的结果不得成为现行结论）；
  4. 查询（场次页 / 结果接口）与更正并发 -> 每次响应的资料与结论
     来自同一次已提交快照（data_hash == 结论 input_hash）；
  5. 网页表单并发更正（整表提交）-> 未改动分钟以库内当前值为准，
     两笔相容的表单更正都生效。

用法：python3 tests/concurrency_check.py
需要当前解释器可导入 gunicorn（见 requirements.txt）。退出码 0 表示全部通过。
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.seed import seed_sample  # noqa: E402
from app.solver import ManualPoint, Reading, solve  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []

# 样例基线（与 sample/*.csv 一致）
SAMPLE_IN = {0: 1000, 30: 1120, 60: 1260, 90: 1400, 120: 1480}
SAMPLE_OUT = {0: 5000, 20: 5060, 50: 5180, 80: 5300, 120: 5420}
SAMPLE_MANUALS = {45: 90, 75: 110, 100: 70}

BASE = ""  # "host:port"，main() 里赋值


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        raise AssertionError(f"检查失败: {name} {detail}")


# ---------------------------------------------------------------------------
# HTTP 与并发工具
# ---------------------------------------------------------------------------

def req(method: str, path: str, json_body=None, form: dict | None = None):
    conn = http.client.HTTPConnection(BASE, timeout=30)
    headers = {}
    payload = None
    if json_body is not None:
        payload = json.dumps(json_body)
        headers["Content-Type"] = "application/json"
    elif form is not None:
        payload = urllib.parse.urlencode(form)
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    conn.request(method, path, body=payload, headers=headers)
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    try:
        return resp.status, json.loads(data)
    except (ValueError, UnicodeDecodeError):
        return resp.status, data


def fire_all(calls: list[tuple]) -> list:
    """用屏障对齐后并发发起请求，返回与 calls 同序的 [(status, body), ...]。"""
    barrier = threading.Barrier(len(calls))
    results: list = [None] * len(calls)

    def worker(i, method, path, kwargs):
        barrier.wait()
        results[i] = req(method, path, **kwargs)

    threads = [
        threading.Thread(target=worker, args=(i, m, p, kw))
        for i, (m, p, kw) in enumerate(calls)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


# ---------------------------------------------------------------------------
# 直接读库做独立核对（不经过应用代码）
# ---------------------------------------------------------------------------

def db_rows(db_path: str):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        readings = conn.execute(
            "SELECT gate, minute, value FROM readings WHERE session_id=1").fetchall()
        manuals = conn.execute(
            "SELECT minute, count FROM manual_counts WHERE session_id=1").fetchall()
        latest = conn.execute(
            "SELECT id, peak_min, peak_max, input_hash FROM verifications "
            "WHERE session_id=1 AND status='ok' ORDER BY id DESC LIMIT 1").fetchone()
        return readings, manuals, latest
    finally:
        conn.close()


def rows_hash(readings, manuals) -> str:
    payload = json.dumps({
        "in": sorted((r["minute"], r["value"]) for r in readings if r["gate"] == "in"),
        "out": sorted((r["minute"], r["value"]) for r in readings if r["gate"] == "out"),
        "man": sorted((m["minute"], m["count"]) for m in manuals),
    }, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def independent_peaks(readings, manuals) -> tuple[int, int]:
    in_rows = [Reading(r["minute"], r["value"]) for r in readings if r["gate"] == "in"]
    out_rows = [Reading(r["minute"], r["value"]) for r in readings if r["gate"] == "out"]
    man = [ManualPoint(m["minute"], m["count"]) for m in manuals]
    result = solve(in_rows, out_rows, man)
    return result.peak_min, result.peak_max


def check_db_consistent(db_path: str, label: str) -> None:
    """库内不变量：现行结论与当前资料属于同一次提交，且峰值与独立求解一致。"""
    readings, manuals, latest = db_rows(db_path)
    check(f"{label}：现行结论与当前资料同属一次提交",
          latest is not None and latest["input_hash"] == rows_hash(readings, manuals),
          f"latest_hash={latest['input_hash'] if latest else None} "
          f"data_hash={rows_hash(readings, manuals)}")
    pmin, pmax = independent_peaks(readings, manuals)
    check(f"{label}：现行峰值与独立求解一致",
          (latest["peak_min"], latest["peak_max"]) == (pmin, pmax),
          f"db=({latest['peak_min']},{latest['peak_max']}) solver=({pmin},{pmax})")


def reading_value(db_path: str, gate: str, minute: int) -> int:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT value FROM readings WHERE session_id=1 AND gate=? AND minute=?",
            (gate, minute)).fetchone()[0]
    finally:
        conn.close()


def manual_value(db_path: str, minute: int):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT count FROM manual_counts WHERE session_id=1 AND minute=?",
            (minute,)).fetchone()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 通过 API 还原样例基线
# ---------------------------------------------------------------------------

def reset_sample(db_path: str) -> None:
    s, _ = req("POST", "/sessions/1/readings?format=json",
               json_body={"in": SAMPLE_IN, "out": SAMPLE_OUT})
    if s != 200:
        raise AssertionError(f"还原读数失败: {s}")
    conn = sqlite3.connect(db_path)
    rows = conn.execute(
        "SELECT id, minute FROM manual_counts WHERE session_id=1").fetchall()
    conn.close()
    for mid, minute in rows:
        if minute not in SAMPLE_MANUALS:
            s, _ = req("POST", f"/manuals/{mid}/delete?format=json")
            if s != 200:
                raise AssertionError(f"还原删除人工点失败: {s}")
    for minute, count in SAMPLE_MANUALS.items():
        s, _ = req("POST", "/sessions/1/manuals?format=json",
                   json_body={"minute": minute, "count": count})
        if s != 200:
            raise AssertionError(f"还原人工点失败: {s}")
    check("基线已还原为样例资料", reading_value(db_path, "in", 30) == 1120
          and manual_value(db_path, 75) == (110,))


# ---------------------------------------------------------------------------
# 各测试小节
# ---------------------------------------------------------------------------

def section_compatible(db_path: str) -> None:
    """相容更正并发：读数更正 + 人工点登记，两笔都应生效。"""
    print("\n== 1. 相容的两笔更正同时提交 ==")
    res = fire_all([
        ("POST", "/sessions/1/readings?format=json",
         {"json_body": {"in": {"30": 1150}}}),
        ("POST", "/sessions/1/manuals?format=json",
         {"json_body": {"minute": 60, "count": 80}}),
    ])
    statuses = [s for s, _ in res]
    check("两笔相容更正都返回 200", statuses == [200, 200], str(statuses))
    check("读数更正已生效（进闸第30分钟=1150）",
          reading_value(db_path, "in", 30) == 1150)
    check("人工点登记已生效（第60分钟=80）", manual_value(db_path, 60) == (80,))
    check_db_consistent(db_path, "相容更正后")
    reset_sample(db_path)


def section_conflicting(db_path: str) -> None:
    """合起来无解的两笔更正并发：恰一笔生效，另一笔 409 且说明冲突。"""
    print("\n== 2. 合起来无解的两笔更正同时提交 ==")
    # A: 出闸第20分钟 5060->5120（单独可行）；B: 人工点(30,50)（单独可行）；
    # A+B: 第30分钟末 N=50 要求出闸累计=70，但 A 已锁定第20分钟起 >=120 -> 无解。
    res = fire_all([
        ("POST", "/sessions/1/readings?format=json",
         {"json_body": {"out": {"20": 5120}}}),
        ("POST", "/sessions/1/manuals?format=json",
         {"json_body": {"minute": 30, "count": 50}}),
    ])
    statuses = sorted(s for s, _ in res)
    check("恰一笔 200、另一笔 409", statuses == [200, 409], str(statuses))
    loser = next((b for s, b in res if s == 409), None)
    check("被退回的一笔附冲突说明",
          isinstance(loser, dict) and loser.get("ok") is False
          and len(loser.get("conflicts", [])) >= 1,
          json.dumps(loser, ensure_ascii=False)[:200] if loser else "无 409 响应")

    a_won = reading_value(db_path, "out", 20) == 5120
    b_won = manual_value(db_path, 30) == (50,)
    check("库内恰保留先入库的一笔", a_won != b_won,
          f"读数更正生效={a_won} 人工点生效={b_won}")
    check_db_consistent(db_path, "冲突更正后")

    # 随后再提交被退回的一笔：仍应 409，且状态不变
    if a_won:
        s, body = req("POST", "/sessions/1/manuals?format=json",
                      json_body={"minute": 30, "count": 50})
    else:
        s, body = req("POST", "/sessions/1/readings?format=json",
                      json_body={"out": {"20": 5120}})
    check("后到的更正再次提交仍 409", s == 409, str(s))
    check("再次 409 仍附冲突说明",
          isinstance(body, dict) and len(body.get("conflicts", [])) >= 1)
    check("状态未被再次提交改变",
          (reading_value(db_path, "out", 20) == 5120) == a_won
          and (manual_value(db_path, 30) == (50,)) == b_won)
    check_db_consistent(db_path, "再次退回后")
    reset_sample(db_path)


def section_verify_race(db_path: str) -> None:
    """重新核查与更正并发：现行结论不得是按旧资料重算的结果。"""
    print("\n== 3. 重新核查与更正并发 ==")
    for round_i in range(8):
        target = 1150 if round_i % 2 == 0 else 1120
        res = fire_all([
            ("POST", "/sessions/1/readings?format=json",
             {"json_body": {"in": {"30": target}}}),
            ("POST", "/sessions/1/verify?format=json", {}),
        ])
        statuses = [s for s, _ in res]
        check(f"第{round_i + 1}轮：更正与核查都成功", statuses == [200, 200],
              str(statuses))
        readings, manuals, latest = db_rows(db_path)
        check(f"第{round_i + 1}轮：核查结论未被旧资料结果盖回",
              latest["input_hash"] == rows_hash(readings, manuals),
              f"latest={latest['input_hash']} data={rows_hash(readings, manuals)}")
        pmin, pmax = independent_peaks(readings, manuals)
        check(f"第{round_i + 1}轮：现行峰值匹配当前资料（进闸30={target}）",
              (latest["peak_min"], latest["peak_max"]) == (pmin, pmax))
    reset_sample(db_path)


def section_reads_during_writes(db_path: str) -> None:
    """查询与更正并发：每次响应的资料与结论必须来自同一次已提交快照。"""
    print("\n== 4. 查询与更正并发（快照一致性） ==")
    errors: list[str] = []
    stop = threading.Event()

    def api_reader():
        while not stop.is_set():
            try:
                s, body = req("GET", "/api/sessions/1/result")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"API 请求异常: {exc}")
                return
            if s != 200:
                errors.append(f"API 状态码 {s}")
                return
            latest = body.get("latest") or {}
            if body.get("data_hash") != latest.get("input_hash"):
                errors.append(
                    f"快照不一致: data_hash={body.get('data_hash')} "
                    f"latest.input_hash={latest.get('input_hash')}")
                return
            if latest.get("input_hash") != (body.get("last_ok") or {}).get("input_hash"):
                errors.append("latest 与 last_ok 不一致")
                return

    def page_reader():
        while not stop.is_set():
            try:
                s, body = req("GET", "/sessions/1")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"页面请求异常: {exc}")
                return
            if s != 200:
                errors.append(f"页面状态码 {s}")
                return
            text = body.decode("utf-8") if isinstance(body, bytes) else str(body)
            if text.count("<svg") != 2 or "资料版本" not in text:
                errors.append("页面渲染不完整（曲线/资料版本缺失）")
                return

    readers = [threading.Thread(target=api_reader) for _ in range(2)]
    readers.append(threading.Thread(target=page_reader))
    for t in readers:
        t.start()
    try:
        for i in range(6):
            target = 1150 if i % 2 == 0 else 1120
            s, _ = req("POST", "/sessions/1/readings?format=json",
                       json_body={"in": {"30": target}})
            if s != 200:
                errors.append(f"更正返回 {s}")
                break
            # 第60分钟可达区间为 [0,80]，70/80 均可行
            s, _ = req("POST", "/sessions/1/manuals?format=json",
                       json_body={"minute": 60, "count": 70 + (i % 2) * 10})
            if s != 200:
                errors.append(f"人工点更正返回 {s}")
                break
    finally:
        stop.set()
        for t in readers:
            t.join()
    check("并发查询期间每次响应都是一致快照", not errors,
          "; ".join(errors[:3]))
    check_db_consistent(db_path, "并发查询后")
    reset_sample(db_path)


def section_form_concurrent(db_path: str) -> None:
    """网页表单并发更正：未改动分钟以库内当前值为准，两笔相容更正都生效。"""
    print("\n== 5. 网页表单并发更正（整表提交） ==")

    def build_form(change: tuple[str, int, int]) -> dict:
        form = {}
        for m, v in SAMPLE_IN.items():
            form[f"val_in_{m}"] = str(v)
            form[f"base_in_{m}"] = str(v)
        for m, v in SAMPLE_OUT.items():
            form[f"val_out_{m}"] = str(v)
            form[f"base_out_{m}"] = str(v)
        gate, minute, value = change
        form[f"val_{gate}_{minute}"] = str(value)
        return form

    # 两张表单都渲染自样例基线；A 改进闸第30分钟，B 改出闸第20分钟。
    res = fire_all([
        ("POST", "/sessions/1/readings", {"form": build_form(("in", 30, 1150))}),
        ("POST", "/sessions/1/readings", {"form": build_form(("out", 20, 5120))}),
    ])
    statuses = [s for s, _ in res]
    check("两笔相容表单更正都被接受（302 PRG）", statuses == [302, 302], str(statuses))
    check("表单A的更正生效（进闸第30分钟=1150）",
          reading_value(db_path, "in", 30) == 1150)
    check("表单B的更正生效（出闸第20分钟=5120，未被整表冲掉）",
          reading_value(db_path, "out", 20) == 5120)
    check_db_consistent(db_path, "表单并发更正后")
    reset_sample(db_path)


# ---------------------------------------------------------------------------
# 服务启动
# ---------------------------------------------------------------------------

def free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def main() -> int:
    global BASE
    tmpdir = tempfile.mkdtemp(prefix="venue-concurrency-")
    db_path = os.path.join(tmpdir, "venue.db")
    print(f"== 临时数据库: {db_path}")

    sid, created = seed_sample(db_path, sample_dir=str(ROOT / "sample"))
    check("样例播种成功", sid == 1 and created, f"sid={sid} created={created}")

    port = free_port()
    BASE = f"127.0.0.1:{port}"
    env = dict(os.environ, VENUE_DB=db_path)
    log_path = os.path.join(tmpdir, "gunicorn.log")
    log_file = open(log_path, "wb")
    proc = subprocess.Popen(
        [sys.executable, "-m", "gunicorn", "--bind", BASE,
         "--workers", "2", "--timeout", "60", "wsgi:app"],
        cwd=str(ROOT), env=env, stdout=log_file, stderr=subprocess.STDOUT)
    try:
        for _ in range(80):
            if proc.poll() is not None:
                print(f"gunicorn 提前退出，日志见 {log_path}")
                return 2
            try:
                s, _ = req("GET", "/healthz")
                if s == 200:
                    break
            except Exception:  # noqa: BLE001
                time.sleep(0.25)
        else:
            print("服务未就绪")
            return 2
        check("gunicorn 2 worker 服务已就绪", True, BASE)

        section_compatible(db_path)
        section_conflicting(db_path)
        section_verify_race(db_path)
        section_reads_during_writes(db_path)
        section_form_concurrent(db_path)

        total = len(CHECKS)
        passed = sum(1 for _, ok, _ in CHECKS if ok)
        print(f"\n== 并发核查：{passed}/{total} 项通过；临时目录 {tmpdir}")
        if passed != total:
            return 1
        print("全部通过 ✅")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_file.close()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        print("并发核查脚本异常退出 ❌")
        raise SystemExit(2)
