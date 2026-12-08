#!/usr/bin/env python3
"""交付前端到端核查脚本（Flask 测试客户端 + 临时 SQLite，不依赖外部服务）。

覆盖任务要求的主线：
  1. 样例播种 -> 网页渲染最低/最高峰值与两条 SVG 曲线；
  2. 显式峰值核查 API，结果与独立求解一致且满足全部不变量；
  3. 网页更正读数制造冲突 -> 409/冲突提示，原数据与原结论保留；
  4. 更正为可行值 -> 新结论写入；再恢复样例；
  5. 人工点数增/改/删的冲突与更正；
  6. 上传无解 CSV 被拒且不新增会话；上传合法新会话成功；
  7. 表单（非 JSON）冲突走 PRG + flash，页面仍显示原结论。

用法：python3 tests/delivery_check.py
退出码 0 表示全部通过。
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import create_app  # noqa: E402
from app.seed import seed_sample  # noqa: E402
from app.solver import solve  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        raise AssertionError(f"检查失败: {name} {detail}")


def db_counts(db_path: str) -> dict:
    conn = sqlite3.connect(db_path)
    try:
        return {
            "sessions": conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0],
            "in_rows": conn.execute(
                "SELECT COUNT(*) FROM readings WHERE gate='in'"
            ).fetchone()[0],
            "out_rows": conn.execute(
                "SELECT COUNT(*) FROM readings WHERE gate='out'"
            ).fetchone()[0],
            "manuals": conn.execute("SELECT COUNT(*) FROM manual_counts").fetchone()[0],
            "ok_results": conn.execute(
                "SELECT COUNT(*) FROM verifications WHERE status='ok'"
            ).fetchone()[0],
            "latest_peak": conn.execute(
                "SELECT peak_min, peak_max FROM verifications "
                "WHERE session_id=1 ORDER BY id DESC LIMIT 1"
            ).fetchone(),
        }
    finally:
        conn.close()


def db_reading(db_path: str, gate: str, minute: int) -> int:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT value FROM readings WHERE session_id=1 AND gate=? AND minute=?",
            (gate, minute),
        ).fetchone()[0]
    finally:
        conn.close()


def db_manual(db_path: str, minute: int):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT count FROM manual_counts WHERE session_id=1 AND minute=?",
            (minute,),
        ).fetchone()
    finally:
        conn.close()


def db_manual_id(db_path: str, minute: int) -> int:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT id FROM manual_counts WHERE session_id=1 AND minute=?", (minute,)
        ).fetchone()[0]
    finally:
        conn.close()


def db_data_hash(db_path: str) -> str:
    """与 app.db.dataset_hash 相同的规范哈希，独立从库里算。"""
    import hashlib
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        readings = conn.execute(
            "SELECT gate, minute, value FROM readings WHERE session_id=1").fetchall()
        manuals = conn.execute(
            "SELECT minute, count FROM manual_counts WHERE session_id=1").fetchall()
    finally:
        conn.close()
    payload = json.dumps({
        "in": sorted((r["minute"], r["value"]) for r in readings if r["gate"] == "in"),
        "out": sorted((r["minute"], r["value"]) for r in readings if r["gate"] == "out"),
        "man": sorted((m["minute"], m["count"]) for m in manuals),
    }, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def db_latest_ok(db_path: str):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT peak_min, peak_max, input_hash FROM verifications "
            "WHERE session_id=1 AND status='ok' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    finally:
        conn.close()


def main() -> int:
    tmpdir = tempfile.mkdtemp(prefix="venue-delivery-")
    db_path = os.path.join(tmpdir, "venue.db")
    print(f"== 临时数据库: {db_path}")

    sid, created = seed_sample(db_path, sample_dir=str(ROOT / "sample"))
    check("样例播种返回新会话 id=1", sid == 1 and created, f"sid={sid} created={created}")

    app = create_app({"VENUE_DB": db_path, "SECRET_KEY": "delivery-test", "TESTING": True})
    client = app.test_client()

    # ---- 1. 首页跳转与核查页渲染 ---------------------------------------
    r = client.get("/")
    check("GET / 重定向到最新会话", r.status_code == 302 and "/sessions/1" in r.headers["Location"],
          r.headers.get("Location", ""))

    r = client.get("/sessions/1")
    check("核查页 200", r.status_code == 200)
    html = r.data.decode("utf-8")
    check("页面含最低/最高峰值标题", "可达的最低峰值" in html and "可达的最高峰值" in html)
    check("页面渲染两条 SVG 曲线", html.count("<svg") == 2, f"svg={html.count('<svg')}")
    check("页面显示样例峰值 110 与 220", ">110<" in html and ">220<" in html)
    check("SVG 含人工点数菱形标记", "人工点数" in html and 'fill="#f59e0b"' in html)
    check("读数更正表单含开场行", 'name="val_in_0"' in html and 'value="1000"' in html)
    check("出闸结束行在表单中", 'name="val_out_120"' in html and 'value="5420"' in html)
    check("人工点数 45/75/100 已渲染",
          'name="minute" value="45"' in html and 'name="minute" value="75"' in html
          and 'name="minute" value="100"' in html)

    r = client.get("/healthz")
    check("健康检查 /healthz", r.status_code == 200 and r.get_json()["ok"] is True)

    # ---- 2. 显式核查 API + 不变量 --------------------------------------
    r = client.post("/sessions/1/verify?format=json")
    check("POST 核查返回 200", r.status_code == 200, str(r.status_code))
    j = r.get_json()
    res = j["result"]
    check("核查结果峰值 110/220", res["peak_min"] == 110 and res["peak_max"] == 220,
          f"pmin={res['peak_min']} pmax={res['peak_max']}")
    check("两条曲线长度均为 121", len(res["curve_min"]) == 121 and len(res["curve_max"]) == 121)
    for name, curve in (("min", res["curve_min"]), ("max", res["curve_max"])):
        check(f"{name} 曲线全整数且非负、开场为0",
              all(isinstance(x, int) and x >= 0 for x in curve) and curve[0] == 0)
    manuals = {45: 90, 75: 110, 100: 70}
    for t, h in manuals.items():
        check(f"曲线命中人工点 第{t}分钟={h}",
              res["curve_min"][t] == h and res["curve_max"][t] == h)
    check("最低曲线实际最大值=Pmin", max(res["curve_min"]) == 110)
    check("最高曲线实际最大值=Pmax", max(res["curve_max"]) == 220 and res["curve_max"][61] == 220)

    r = client.get("/api/sessions/1/result")
    api = r.get_json()
    check("结果 API 返回 last_ok", r.status_code == 200 and api["last_ok"]["peak_max"] == 220)

    counts = db_counts(db_path)
    check("库内样例行数 5/5/3",
          counts["in_rows"] == 5 and counts["out_rows"] == 5 and counts["manuals"] == 3,
          str({k: counts[k] for k in ("in_rows", "out_rows", "manuals")}))
    baseline_ok_results = counts["ok_results"]

    # ---- 3. 网页更正读数制造冲突：开场基线改动 -> 与人工点冲突 -----------
    r = client.post("/sessions/1/readings?format=json", json={
        "in": {"0": 500},  # 开场读数 1000->500：所有进闸增量整体 +500
    })
    check("冲突读数更正返回 409", r.status_code == 409, str(r.status_code))
    cj = r.get_json()
    check("409 响应含冲突原因", cj.get("ok") is False and len(cj.get("conflicts", [])) >= 1,
          json.dumps(cj, ensure_ascii=False)[:300])
    check("冲突诊断点名第75分钟人工区间",
          any("第 75 分钟" in c and "人工点数冲突" in c for c in cj["conflicts"]),
          cj["conflicts"][-1] if cj.get("conflicts") else "")
    counts = db_counts(db_path)
    check("冲突后开场读数仍为 1000（未写入）", db_reading(db_path, "in", 0) == 1000)
    check("冲突后结论仍为 110/220", counts["latest_peak"] == (110, 220), str(counts["latest_peak"]))
    check("冲突未新增成功结论快照", counts["ok_results"] == baseline_ok_results)

    # 表单方式提交递减读数（非 JSON），走 PRG + flash
    r = client.post("/sessions/1/readings", data={"val_in_60": "1100"}, follow_redirects=True)
    check("表单冲突提交后跟随重定向到核查页", r.status_code == 200 and "/sessions/1" in r.request.path)
    page = r.data.decode("utf-8")
    check("页面 flash 显示递减冲突原因",
          "累计读数递减" in page and "1120" in page and "1100" in page)
    check("页面仍保留原读数 1260 的输入值", 'name="val_in_60" value="1260"' in page)
    r = client.get("/api/sessions/1/result")
    check("API 结论未被冲突改动", r.get_json()["last_ok"]["peak_min"] == 110)

    # ---- 4. 可行的读数更正 -> 新结论；再恢复 -----------------------------
    r = client.post("/sessions/1/readings?format=json", json={
        "in": {"30": 1150},  # 第30分钟 1120->1150（仍单调，增量+30）
    })
    check("可行读数更正返回 200", r.status_code == 200, str(r.status_code))
    new_res = r.get_json()["result"]
    # 用独立求解对照候选数据
    from app.solver import Reading, ManualPoint
    cand_in = [Reading(0, 1000), Reading(30, 1150), Reading(60, 1260),
               Reading(90, 1400), Reading(120, 1480)]
    cand_out = [Reading(0, 5000), Reading(20, 5060), Reading(50, 5180),
                Reading(80, 5300), Reading(120, 5420)]
    cand_man = [ManualPoint(45, 90), ManualPoint(75, 110), ManualPoint(100, 70)]
    expect = solve(cand_in, cand_out, cand_man)
    check("更正后峰值与独立求解一致",
          new_res["peak_min"] == expect.peak_min and new_res["peak_max"] == expect.peak_max,
          f"web=({new_res['peak_min']},{new_res['peak_max']}) "
          f"solver=({expect.peak_min},{expect.peak_max})")
    counts = db_counts(db_path)
    check("更正已落库（第30分钟=1150）", db_reading(db_path, "in", 30) == 1150)
    check("新结论快照已保存", counts["latest_peak"] == (expect.peak_min, expect.peak_max))

    # 恢复样例原值
    r = client.post("/sessions/1/readings?format=json", json={"in": {"30": 1120}})
    check("恢复读数返回 200 且峰值回到 110/220",
          r.status_code == 200 and r.get_json()["result"]["peak_min"] == 110
          and r.get_json()["result"]["peak_max"] == 220)
    check("恢复后库内第30分钟=1120", db_reading(db_path, "in", 30) == 1120)

    # ---- 5. 人工点数：冲突新增被拒、可行新增生效、冲突修改被拒、删除恢复 ---
    r = client.post("/sessions/1/manuals?format=json", json={"minute": 75, "count": 500})
    check("冲突人工点(75,500)返回 409", r.status_code == 409)
    check("冲突人工点给出可达区间 [0,220]",
          any("[0, 220]" in c for c in r.get_json()["conflicts"]),
          json.dumps(r.get_json(), ensure_ascii=False)[:300])
    check("冲突人工点未入库（仍3个）", db_counts(db_path)["manuals"] == 3)

    r = client.post("/sessions/1/manuals?format=json", json={"minute": 60, "count": 80})
    check("可行人工点(60,80)新增返回 200", r.status_code == 200, str(r.status_code))
    mres = r.get_json()["result"]
    check("新增人工点后曲线第60分钟=80",
          mres["curve_min"][60] == 80 and mres["curve_max"][60] == 80)
    check("新增后最低峰值仍 >= 80 且结果自洽",
          mres["peak_min"] == max(mres["curve_min"]) and mres["peak_max"] == max(mres["curve_max"]))
    counts = db_counts(db_path)
    check("人工点已入库（共4个，第60分钟=80）",
          counts["manuals"] == 4 and db_manual(db_path, 60) == (80,))
    new_mid = db_manual_id(db_path, 60)

    r = client.post(f"/manuals/{new_mid}/update?format=json",
                    json={"minute": 60, "count": 9999})
    check("把人工点改成 9999 返回 409", r.status_code == 409)
    check("冲突修改未生效（第60分钟仍80）", db_manual(db_path, 60) == (80,))

    # 编辑既有第45分钟点数 90 -> 95（可行），再改回 90
    mid45 = db_manual_id(db_path, 45)
    r = client.post(f"/manuals/{mid45}/update?format=json",
                    json={"minute": 45, "count": 95})
    check("可行修改人工点 45->95 返回 200", r.status_code == 200, str(r.status_code))
    check("修改已落库", db_manual(db_path, 45) == (95,))
    r = client.post(f"/manuals/{mid45}/update?format=json",
                    json={"minute": 45, "count": 90})
    check("人工点 45 恢复 90", r.status_code == 200 and db_manual(db_path, 45) == (90,))

    r = client.post(f"/manuals/{new_mid}/delete?format=json")
    check("删除新增人工点返回 200", r.status_code == 200, str(r.status_code))
    check("删除后人工点恢复为3个且峰值回到 110/220",
          db_counts(db_path)["manuals"] == 3 and r.get_json()["result"]["peak_min"] == 110
          and r.get_json()["result"]["peak_max"] == 220)

    # 5b. 把第45分钟人工点改到已存在的第75分钟 -> 应按分钟合并，不得误删目标行
    mid45 = db_manual_id(db_path, 45)
    mid75_before = db_manual_id(db_path, 75)
    r = client.post(f"/manuals/{mid45}/update?format=json",
                    json={"minute": 75, "count": 110})
    check("人工点改到已占用分钟（合并）返回 200", r.status_code == 200, str(r.status_code))
    check("合并后人工点总数为 2（45 行消失，75/100 保留）",
          db_counts(db_path)["manuals"] == 2, str(db_counts(db_path)["manuals"]))
    check("合并目标行(第75分钟=110)仍存在且 id 未被误删",
          db_manual(db_path, 75) == (110,) and db_manual_id(db_path, 75) == mid75_before)
    check("被编辑的旧分钟45已移除", db_manual(db_path, 45) is None)
    # 恢复样例人工点集合
    r = client.post("/sessions/1/manuals?format=json", json={"minute": 45, "count": 90})
    check("重新加回第45分钟人工点返回 200", r.status_code == 200)
    check("人工点集合恢复为 3 个且峰值回到 110/220",
          db_counts(db_path)["manuals"] == 3
          and r.get_json()["result"]["peak_min"] == 110
          and r.get_json()["result"]["peak_max"] == 220)

    # ---- 6. 上传无解 CSV：拒绝且保留原会话 -------------------------------
    bad_in = "minute,reading\n0,0\n120,0\n".encode()
    bad_out = "minute,reading\n0,0\n120,100\n".encode()  # 结束在场差 = -100
    r = client.post("/upload", data={
        "name": "冲突上传应被拒绝",
        "in_file": (io.BytesIO(bad_in), "in.csv"),
        "out_file": (io.BytesIO(bad_out), "out.csv"),
    }, content_type="multipart/form-data", follow_redirects=True)
    check("无解上传后页面 200 且提示非负冲突",
          r.status_code == 200 and "非负" in r.data.decode("utf-8"))
    counts = db_counts(db_path)
    check("无解上传未创建会话（仍1个）", counts["sessions"] == 1, str(counts["sessions"]))
    check("原会话结论保持 110/220", counts["latest_peak"] == (110, 220))

    bad_fmt = "minute,reading\n0,x\n120,5\n".encode()
    good_out = "minute,reading\n0,0\n120,5\n".encode()
    r = client.post("/upload", data={
        "in_file": (io.BytesIO(bad_fmt), "bad.csv"),
        "out_file": (io.BytesIO(good_out), "out.csv"),
    }, content_type="multipart/form-data", follow_redirects=True)
    check("格式错误 CSV 给出中文解析错误", "不是整数" in r.data.decode("utf-8"))

    # 合法新会话上传（JSON 协商）
    ok_in = "minute,reading\n0,100\n10,140\n20,180\n30,200\n".encode()
    ok_out = "minute,reading\n0,0\n10,20\n20,60\n30,90\n".encode()
    r = client.post("/upload?format=json", data={
        "name": "合法新会话 T=30",
        "in_file": (io.BytesIO(ok_in), "in.csv"),
        "out_file": (io.BytesIO(ok_out), "out.csv"),
    }, content_type="multipart/form-data")
    check("合法上传返回 201", r.status_code == 201, str(r.status_code))
    up = r.get_json()
    check("新会话有核查结果", up["ok"] and up["session_id"] == 2 and up["result"]["T"] == 30)
    # 该数据结束差 = (200-100) - (90-0) = 10；稀疏区间允许的峰值范围由求解器给出且自洽
    ur = up["result"]
    check("新会话峰值自洽（min<=max 且曲线命中端点）",
          ur["peak_min"] <= ur["peak_max"]
          and ur["curve_min"][30] == 10 and ur["curve_max"][30] == 10,
          f"pmin={ur['peak_min']} pmax={ur['peak_max']} end={ur['curve_max'][30]}")
    counts = db_counts(db_path)
    check("数据库现有 2 个会话", counts["sessions"] == 2)
    r = client.get("/sessions/2")
    check("新会话页面可打开并含曲线", r.status_code == 200 and r.data.decode("utf-8").count("<svg") == 2)

    # 6b. 边界：仅第 0 分钟开场行的 T=0 空场会话，SVG 刻度不得除零、页面正常
    zero_in = "minute,reading\n0,5\n".encode()
    zero_out = "minute,reading\n0,3\n".encode()
    r = client.post("/upload?format=json", data={
        "name": "T=0 边界会话",
        "in_file": (io.BytesIO(zero_in), "in.csv"),
        "out_file": (io.BytesIO(zero_out), "out.csv"),
    }, content_type="multipart/form-data")
    check("T=0 上传返回 201 且峰值为 0",
          r.status_code == 201 and r.get_json()["result"]["peak_min"] == 0
          and r.get_json()["result"]["peak_max"] == 0, str(r.status_code))
    r = client.get("/sessions/3")
    check("T=0 会话页面 200 且渲染 2 张 SVG",
          r.status_code == 200 and r.data.decode("utf-8").count("<svg") == 2)

    # ---- 7. 安全/边界：未知会话 404 -------------------------------------
    check("未知会话返回 404", client.get("/sessions/999").status_code == 404)
    r = client.get("/api/sessions/999/result?format=json")
    check("未知会话 API 返回 404 JSON", r.status_code == 404 and r.get_json()["ok"] is False)

    # ---- 8. 升级遗留库自愈：查询只返回同一次已提交的资料与结论 ------------
    # 8a. 旧版本一致库：结论缺 input_hash -> 首次查询后补齐，且与资料同属一次提交
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE verifications SET input_hash='' WHERE session_id=1")
    conn.commit()
    conn.close()
    r = client.get("/sessions/1")
    check("遗留库（结论缺哈希）页面 200", r.status_code == 200)
    latest = db_latest_ok(db_path)
    check("查询后结论已补齐资料哈希且与资料一致",
          latest["input_hash"] != "" and latest["input_hash"] == db_data_hash(db_path),
          f"hash={latest['input_hash']}")
    r = client.get("/api/sessions/1/result")
    api = r.get_json()
    check("API 报出的资料版本与结论哈希一致",
          api["data_hash"] == api["latest"]["input_hash"] == db_data_hash(db_path))

    # 8b. 旧版本缺陷现场：资料已被更正（绕过应用直接改库模拟），
    #     最新结论仍是旧资料所算 -> 首次查询即按当前资料重算并生效
    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE readings SET value=1150 WHERE session_id=1 AND gate='in' AND minute=30")
    conn.commit()
    conn.close()
    check("自愈前结论与资料确实不一致", db_latest_ok(db_path)["input_hash"] != db_data_hash(db_path))
    r = client.get("/api/sessions/1/result")
    api = r.get_json()
    from app.solver import Reading as _R, ManualPoint as _M
    expect = solve(
        [_R(0, 1000), _R(30, 1150), _R(60, 1260), _R(90, 1400), _R(120, 1480)],
        [_R(0, 5000), _R(20, 5060), _R(50, 5180), _R(80, 5300), _R(120, 5420)],
        [_M(45, 90), _M(75, 110), _M(100, 70)],
    )
    check("自愈后 API 资料与结论同属一次提交",
          api["data_hash"] == api["latest"]["input_hash"])
    check("自愈后峰值与当前资料独立求解一致",
          (api["latest"]["peak_min"], api["latest"]["peak_max"])
          == (expect.peak_min, expect.peak_max),
          f"api=({api['latest']['peak_min']},{api['latest']['peak_max']}) "
          f"solver=({expect.peak_min},{expect.peak_max})")
    # 直接改库还原样例，再次查询后结论亦跟随还原
    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE readings SET value=1120 WHERE session_id=1 AND gate='in' AND minute=30")
    conn.commit()
    conn.close()
    r = client.get("/api/sessions/1/result")
    api = r.get_json()
    check("还原后结论跟随当前资料（110/220）",
          api["data_hash"] == api["latest"]["input_hash"]
          and api["latest"]["peak_min"] == 110 and api["latest"]["peak_max"] == 220)

    # ---- 汇总 ------------------------------------------------------------
    total = len(CHECKS)
    passed = sum(1 for _, ok, _ in CHECKS if ok)
    print(f"\n== 交付核查：{passed}/{total} 项通过；临时目录 {tmpdir}")
    if passed != total:
        failed = [n for n, ok, _ in CHECKS if not ok]
        print("失败项：", failed)
        return 1
    print("全部通过 ✅")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        print("交付核查脚本异常退出 ❌")
        raise SystemExit(2)
