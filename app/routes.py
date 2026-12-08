"""HTTP 路由：核查页、CSV 上传、读数更正、人工点数增改删、JSON API。

关键行为
--------
任何对数据的修改（上传/更正读数/增改人工点）都先构造候选数据集并调用
``solver.solve``：
* 有解 -> 在同一事务内写入数据行与新的核查结论快照并提交；
* 无解 -> 返回冲突原因，**不写库**，页面继续展示原数据与最近一次有效结论。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime

from flask import (
    Blueprint,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from . import db as dbmod
from .charts import render_curve_svg
from .csvio import CsvFormatError, parse_readings_csv
from .solver import ConflictError, ManualPoint, Reading, solve

bp = Blueprint("venue", __name__)

GATE_NAME = {"in": "进闸", "out": "出闸"}


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------

def wants_json() -> bool:
    if request.args.get("format") == "json":
        return True
    if request.is_json:
        return True
    accept = request.headers.get("Accept", "")
    return "application/json" in accept and "text/html" not in accept


def parse_int_token(token: str, label: str) -> int:
    text = (token or "").strip()
    if text == "":
        raise ConflictError([f"{label}不能为空，且必须是整数"])
    try:
        return int(text, 10)
    except ValueError as exc:
        raise ConflictError([f"{label}不是整数：{token!r}（缺报读数只补整数）"]) from exc


def request_json_body() -> dict | None:
    return request.get_json(silent=True) if request.is_json else None


def candidate_readings(conn, sid: int, body: dict | None) -> dict[str, list[Reading]]:
    """以库中现有读数为底，用提交的新值覆盖，返回候选两路读数。"""
    current = dbmod.get_readings(conn, sid)
    overrides: dict[str, dict[int, int]] = {"in": {}, "out": {}}

    if body is not None:
        for gate in ("in", "out"):
            raw_map = body.get(gate) or {}
            if not isinstance(raw_map, dict):
                raise ConflictError([f"JSON 中 {gate} 读数必须是 {{分钟: 读数}} 对象"])
            for minute_tok, value in raw_map.items():
                minute = parse_int_token(str(minute_tok), f"{GATE_NAME[gate]}分钟号")
                if isinstance(value, bool) or not isinstance(value, int):
                    value = parse_int_token(str(value), f"{GATE_NAME[gate]}第{minute}分钟读数")
                overrides[gate][minute] = int(value)
    else:
        for gate in ("in", "out"):
            for minute, _old in current[gate]:
                field = f"val_{gate}_{minute}"
                if field in request.form:
                    overrides[gate][minute] = parse_int_token(
                        request.form[field], f"{GATE_NAME[gate]}第 {minute} 分钟读数"
                    )

    candidate: dict[str, list[Reading]] = {}
    for gate in ("in", "out"):
        rows = [Reading(minute=m, value=overrides[gate].get(m, v)) for m, v in current[gate]]
        known = {r.minute for r in rows}
        for m, v in overrides[gate].items():
            if m not in known:
                rows.append(Reading(minute=m, value=v))
        rows.sort(key=lambda r: r.minute)
        candidate[gate] = rows
    return candidate


def parse_manual_override(body: dict | None) -> ManualPoint:
    if body is not None:
        minute = parse_int_token(str(body.get("minute", "")), "人工点数分钟号")
        raw_count = body.get("count", body.get("value", ""))
        if isinstance(raw_count, int) and not isinstance(raw_count, bool):
            count = raw_count
        else:
            count = parse_int_token(str(raw_count), "人工点数")
    else:
        minute = parse_int_token(request.form.get("minute", ""), "人工点数分钟号")
        count = parse_int_token(request.form.get("count", ""), "人工点数")
    if count < 0:
        raise ConflictError([f"第 {minute} 分钟人工点数不能为负数：{count}"])
    return ManualPoint(minute=minute, count=count)


def candidate_manuals(conn, sid: int, override: ManualPoint | None, exclude_id: int | None = None):
    rows = dbmod.get_manuals(conn, sid)
    points = [
        ManualPoint(minute=r["minute"], count=r["count"])
        for r in rows if exclude_id is None or r["id"] != exclude_id
    ]
    by_minute = {m.minute: m for m in points}
    if override is not None:
        by_minute[override.minute] = override
    return sorted(by_minute.values(), key=lambda m: m.minute)


def manual_points_from_rows(rows) -> list[ManualPoint]:
    return [ManualPoint(minute=r["minute"], count=r["count"]) for r in rows]


def readings_from_db(conn, sid: int) -> tuple[list[Reading], list[Reading]]:
    rm = dbmod.get_readings(conn, sid)
    return [Reading(m, v) for m, v in rm["in"]], [Reading(m, v) for m, v in rm["out"]]


def format_minutes(minutes: list[int]) -> str:
    """把峰值出现分钟列表格式化为 '第 61–75 分钟末' 或 '第 61、63 分钟末'。"""
    if not minutes:
        return "—"
    mins = sorted(minutes)
    ranges: list[tuple[int, int]] = []
    start = prev = mins[0]
    for t in mins[1:]:
        if t == prev + 1:
            prev = t
        else:
            ranges.append((start, prev))
            start = prev = t
    ranges.append((start, prev))
    parts = []
    for a, b in ranges:
        parts.append(f"第 {a} 分钟末" if a == b else f"第 {a}–{b} 分钟末")
    return "、".join(parts)


def build_verification_view(vrow, manuals: list[ManualPoint]) -> dict | None:
    if vrow is None:
        return None

    def loads(col: str, default):
        try:
            return json.loads(vrow[col])
        except (TypeError, ValueError):
            return default

    curve_min = loads("curve_min", []) or []
    curve_max = loads("curve_max", []) or []
    pm_min = loads("peak_min_minutes", []) or []
    pm_max = loads("peak_max_minutes", []) or []
    view = {
        "id": vrow["id"],
        "created_at": vrow["created_at"],
        "status": vrow["status"],
        "T": vrow["T"],
        "peak_min": vrow["peak_min"],
        "peak_max": vrow["peak_max"],
        "peak_min_minutes": pm_min,
        "peak_max_minutes": pm_max,
        "peak_min_text": format_minutes(pm_min),
        "peak_max_text": format_minutes(pm_max),
        "curve_min": curve_min,
        "curve_max": curve_max,
        "upper_bounds": loads("upper_bounds", []) or [],
        "conflicts": loads("conflicts", []) or [],
        "svg_min": "",
        "svg_max": "",
    }
    if curve_min:
        view["svg_min"] = render_curve_svg(
            curve_min,
            title=f"最低可达峰值曲线 · Pmin={view['peak_min']} 人",
            color="#2563eb",
            manuals=manuals,
            peak_minutes=view["peak_min_minutes"],
        )
    if curve_max:
        view["svg_max"] = render_curve_svg(
            curve_max,
            title=f"最高可达峰值曲线 · Pmax={view['peak_max']} 人",
            color="#dc2626",
            manuals=manuals,
            peak_minutes=view["peak_max_minutes"],
        )
    return view


def minute_table_rows(view: dict | None, manuals: list[ManualPoint]) -> list[dict]:
    if not view or not view["curve_min"]:
        return []
    manual_map = {m.minute: m.count for m in manuals}
    T = view["T"] if view["T"] is not None else (len(view["curve_min"]) - 1)
    return [
        {
            "minute": t,
            "min_curve": view["curve_min"][t] if t < len(view["curve_min"]) else "",
            "max_curve": view["curve_max"][t] if t < len(view["curve_max"]) else "",
            "manual": manual_map.get(t, ""),
        }
        for t in range(T + 1)
    ]


def input_hash(in_rows, out_rows, manuals) -> str:
    payload = json.dumps(
        {
            "in": [(r.minute, r.value) for r in sorted(in_rows, key=lambda r: r.minute)],
            "out": [(r.minute, r.value) for r in sorted(out_rows, key=lambda r: r.minute)],
            "man": [(m.minute, m.count) for m in sorted(manuals, key=lambda m: m.minute)],
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def store_result(conn, sid: int, result, in_rows, out_rows, manuals) -> int:
    """写入核查结论快照（不提交，由调用方统一 commit）。"""
    return dbmod.insert_verification(
        conn, sid, result, status="ok",
        input_hash=input_hash(in_rows, out_rows, manuals),
    )


def conflict_response(exc: ConflictError, endpoint: str, **kwargs):
    if wants_json():
        return jsonify({"ok": False, "conflicts": exc.reasons}), 409
    for reason in exc.reasons:
        flash(reason, "conflict")
    return redirect(url_for(endpoint, **kwargs))


def success_json_or_redirect(result: object, sid: int, flash_msg: str, anchor: str = "result"):
    flash(flash_msg, "success")
    if wants_json():
        return jsonify({"ok": True, "session_id": sid, "result": result.to_dict()})
    return redirect(url_for("venue.session_detail", sid=sid, _anchor=anchor))


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------

@bp.get("/healthz")
def healthz():
    return jsonify({"ok": True, "service": "venue-peak-check"})


@bp.context_processor
def inject_nav_sessions():
    try:
        return {"nav_sessions": dbmod.list_sessions(dbmod.get_conn())}
    except Exception:  # noqa: BLE001 - 初始化前等极端情况不阻断渲染
        return {"nav_sessions": []}


@bp.get("/")
def index():
    conn = dbmod.get_conn()
    sessions = dbmod.list_sessions(conn)
    if sessions:
        return redirect(url_for("venue.session_detail", sid=sessions[0]["id"]))
    return render_template("welcome.html")


@bp.get("/sessions/<int:sid>")
def session_detail(sid: int):
    conn = dbmod.get_conn()
    session = dbmod.get_session(conn, sid)
    if session is None:
        abort(404)
    reading_map = dbmod.get_readings(conn, sid)
    manual_rows = dbmod.get_manuals(conn, sid)
    manuals = manual_points_from_rows(manual_rows)

    latest = build_verification_view(dbmod.get_latest_verification(conn, sid), manuals)
    last_ok_row = conn.execute(
        "SELECT * FROM verifications WHERE session_id=? AND status='ok' "
        "ORDER BY id DESC LIMIT 1",
        (sid,),
    ).fetchone()
    last_ok = build_verification_view(last_ok_row, manuals)

    return render_template(
        "session.html",
        session=session,
        in_rows=reading_map["in"],
        out_rows=reading_map["out"],
        manual_rows=manual_rows,
        latest=latest,
        last_ok=last_ok,
        table_rows=minute_table_rows(last_ok or latest, manuals),
        max_minute=180,
    )


# ---------------------------------------------------------------------------
# 上传新会话
# ---------------------------------------------------------------------------

@bp.post("/upload")
def upload():
    name = (request.form.get("name") or "").strip() or (
        f"上传会话 {datetime.now().strftime('%m-%d %H:%M')}"
    )
    in_file = request.files.get("in_file")
    out_file = request.files.get("out_file")

    parse_errors: list[str] = []
    in_rows: list[Reading] = []
    out_rows: list[Reading] = []
    if in_file is None or not in_file.filename:
        parse_errors.append("请选择进闸机累计读数 CSV 文件（两列：分钟号,读数）")
    else:
        try:
            in_rows = parse_readings_csv(in_file.read(), "进闸闸机")
        except CsvFormatError as exc:
            parse_errors.append(str(exc))
    if out_file is None or not out_file.filename:
        parse_errors.append("请选择出闸机累计读数 CSV 文件（两列：分钟号,读数）")
    else:
        try:
            out_rows = parse_readings_csv(out_file.read(), "出闸闸机")
        except CsvFormatError as exc:
            parse_errors.append(str(exc))

    if parse_errors:
        return conflict_response(ConflictError(parse_errors), "venue.index")

    try:
        result = solve(in_rows, out_rows, [])
    except ConflictError as exc:
        # 新数据无解：不创建会话，保留现有会话及其结论
        return conflict_response(exc, "venue.index")

    conn = dbmod.get_conn()
    sid = dbmod.create_session(
        conn,
        name=name,
        note="网页上传的进/出闸累计读数；人工点数可在核查页增改。",
        in_rows=[(r.minute, r.value) for r in in_rows],
        out_rows=[(r.minute, r.value) for r in out_rows],
        manuals=[],
        result=result,
    )
    conn.commit()
    msg = (
        f"新会话「{name}」已上传并核查：最低可达峰值 {result.peak_min} 人，"
        f"最高可达峰值 {result.peak_max} 人。可继续添加人工点数复核。"
    )
    if wants_json():
        return jsonify({"ok": True, "session_id": sid, "result": result.to_dict()}), 201
    flash(msg, "success")
    return redirect(url_for("venue.session_detail", sid=sid, _anchor="result"))


# ---------------------------------------------------------------------------
# 显式重新核查
# ---------------------------------------------------------------------------

@bp.post("/sessions/<int:sid>/verify")
def verify_session(sid: int):
    conn = dbmod.get_conn()
    if dbmod.get_session(conn, sid) is None:
        abort(404)
    in_rows, out_rows = readings_from_db(conn, sid)
    manuals = manual_points_from_rows(dbmod.get_manuals(conn, sid))
    try:
        result = solve(in_rows, out_rows, manuals)
        store_result(conn, sid, result, in_rows, out_rows, manuals)
        conn.commit()
    except ConflictError as exc:
        return conflict_response(exc, "venue.session_detail", sid=sid)
    msg = (
        f"峰值核查完成：可达最低峰值 {result.peak_min} 人"
        f"（第 {', '.join(map(str, result.peak_min_minutes))} 分钟末）；"
        f"可达最高峰值 {result.peak_max} 人"
        f"（第 {', '.join(map(str, result.peak_max_minutes))} 分钟末）。"
    )
    return success_json_or_redirect(result, sid, msg)


# ---------------------------------------------------------------------------
# 更正读数（整表提交；候选无解则不写库）
# ---------------------------------------------------------------------------

@bp.post("/sessions/<int:sid>/readings")
def update_readings(sid: int):
    conn = dbmod.get_conn()
    if dbmod.get_session(conn, sid) is None:
        abort(404)
    body = request_json_body()
    try:
        candidate = candidate_readings(conn, sid, body)
        manuals = manual_points_from_rows(dbmod.get_manuals(conn, sid))
        result = solve(candidate["in"], candidate["out"], manuals)
        # 候选有解：同一事务更新读数 + 写结论
        dbmod.replace_reading_values(
            conn, sid, "in", {r.minute: r.value for r in candidate["in"]}
        )
        dbmod.replace_reading_values(
            conn, sid, "out", {r.minute: r.value for r in candidate["out"]}
        )
        store_result(conn, sid, result, candidate["in"], candidate["out"], manuals)
        conn.commit()
    except ConflictError as exc:
        conn.rollback()
        return conflict_response(exc, "venue.session_detail", sid=sid)
    msg = (
        f"读数更正已保存并重新核查：最低可达峰值 {result.peak_min} 人，"
        f"最高可达峰值 {result.peak_max} 人。"
    )
    return success_json_or_redirect(result, sid, msg)


# ---------------------------------------------------------------------------
# 人工点数：新增/改/删
# ---------------------------------------------------------------------------

@bp.post("/sessions/<int:sid>/manuals")
def add_manual(sid: int):
    conn = dbmod.get_conn()
    if dbmod.get_session(conn, sid) is None:
        abort(404)
    override = parse_manual_override(request_json_body())
    try:
        candidate = candidate_manuals(conn, sid, override)
        in_rows, out_rows = readings_from_db(conn, sid)
        result = solve(in_rows, out_rows, candidate)
        dbmod.upsert_manual(conn, sid, override.minute, override.count)
        store_result(conn, sid, result, in_rows, out_rows, candidate)
        conn.commit()
    except ConflictError as exc:
        conn.rollback()
        return conflict_response(exc, "venue.session_detail", sid=sid)
    msg = f"人工点数已保存（第 {override.minute} 分钟 {override.count} 人）并重新核查。"
    return success_json_or_redirect(result, sid, msg, anchor="manuals")


@bp.post("/manuals/<int:mid>/update")
def update_manual(mid: int):
    conn = dbmod.get_conn()
    row = dbmod.get_manual(conn, mid)
    if row is None:
        abort(404)
    sid = row["session_id"]
    override = parse_manual_override(request_json_body())
    try:
        candidate = candidate_manuals(conn, sid, override, exclude_id=mid)
        in_rows, out_rows = readings_from_db(conn, sid)
        result = solve(in_rows, out_rows, candidate)
        # 目标分钟若已被另一条记录占用，candidate 已按分钟合并：
        # upsert 更新目标行；被编辑的旧行 mid 仅在分钟确实改变时删除。
        dbmod.upsert_manual(conn, sid, override.minute, override.count)
        conn.execute("DELETE FROM manual_counts WHERE id=? AND minute<>?",
                    (mid, override.minute))
        store_result(conn, sid, result, in_rows, out_rows, candidate)
        conn.commit()
    except ConflictError as exc:
        conn.rollback()
        return conflict_response(exc, "venue.session_detail", sid=sid)
    msg = f"人工点数已更正（第 {override.minute} 分钟 {override.count} 人）并重新核查。"
    return success_json_or_redirect(result, sid, msg, anchor="manuals")


@bp.post("/manuals/<int:mid>/delete")
def delete_manual(mid: int):
    conn = dbmod.get_conn()
    row = dbmod.get_manual(conn, mid)
    if row is None:
        abort(404)
    sid = row["session_id"]
    try:
        manuals = [
            ManualPoint(m["minute"], m["count"])
            for m in dbmod.get_manuals(conn, sid) if m["id"] != mid
        ]
        in_rows, out_rows = readings_from_db(conn, sid)
        result = solve(in_rows, out_rows, manuals)
        dbmod.delete_manual(conn, mid)
        store_result(conn, sid, result, in_rows, out_rows, manuals)
        conn.commit()
    except ConflictError as exc:
        conn.rollback()
        return conflict_response(exc, "venue.session_detail", sid=sid)
    msg = "人工点数已删除并重新核查。"
    return success_json_or_redirect(result, sid, msg, anchor="manuals")


# ---------------------------------------------------------------------------
# JSON 查询 API
# ---------------------------------------------------------------------------

@bp.get("/api/sessions/<int:sid>/result")
def api_result(sid: int):
    conn = dbmod.get_conn()
    session = dbmod.get_session(conn, sid)
    if session is None:
        abort(404)
    manuals = manual_points_from_rows(dbmod.get_manuals(conn, sid))
    latest = build_verification_view(dbmod.get_latest_verification(conn, sid), manuals)
    last_ok_row = conn.execute(
        "SELECT * FROM verifications WHERE session_id=? AND status='ok' "
        "ORDER BY id DESC LIMIT 1",
        (sid,),
    ).fetchone()
    last_ok = build_verification_view(last_ok_row, manuals)
    return jsonify({
        "ok": True,
        "session": {"id": sid, "name": session["name"], "created_at": session["created_at"]},
        "latest": _public_view(latest),
        "last_ok": _public_view(last_ok),
    })


def _public_view(view: dict | None) -> dict | None:
    if view is None:
        return None
    return {k: v for k, v in view.items() if k not in ("svg_min", "svg_max")}


@bp.app_errorhandler(404)
def not_found(_err):
    if wants_json():
        return jsonify({"ok": False, "error": "会话或资源不存在"}), 404
    return render_template("404.html"), 404
