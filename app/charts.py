"""把逐分钟人数曲线渲染成自包含的 SVG 折线图（不依赖 CDN/JS）。"""

from __future__ import annotations

import html
import math

from .solver import ManualPoint


def _nice_step(raw_max: int, target_ticks: int = 5) -> int:
    """返回整数友好的 Y 轴步长（人数为整数，步长也必须是正整数）。"""
    if raw_max <= 0:
        return 1
    candidates = (1, 2, 5, 10, 20, 25, 50, 100, 200, 250, 500, 1000,
                  2000, 2500, 5000, 10000, 20000, 25000, 50000, 100000)
    for step in candidates:
        if raw_max <= step * target_ticks:
            return step
    mag = 10 ** (math.floor(math.log10(raw_max)) + 1)
    return int(mag)


def _x_ticks(T: int, plot_w: int, target: int = 12) -> list[int]:
    if T <= 0:
        return [0]
    raw = T / target
    step = 1
    for cand in (1, 2, 5, 10, 15, 20, 30, 60, 90, 120, 180):
        if cand >= raw:
            step = cand
            break
    ticks = list(range(0, T + 1, step))
    if ticks[-1] != T:
        ticks.append(T)
    return ticks


def render_curve_svg(
    curve: list[int],
    *,
    title: str,
    color: str,
    manuals: list[ManualPoint] | None = None,
    peak_minutes: list[int] | None = None,
    width: int = 780,
    height: int = 300,
) -> str:
    T = len(curve) - 1
    manuals = manuals or []
    peak_minutes = peak_minutes or []

    ml, mr, mt, mb = 52, 18, 40, 42
    pw = width - ml - mr
    ph = height - mt - mb

    data_max = max(curve) if curve else 0
    manual_max = max((m.count for m in manuals), default=0)
    raw_max = max(data_max, manual_max, 1)
    y_step = _nice_step(raw_max, 5)
    y_max = max(y_step, int(math.ceil(raw_max / y_step) * y_step))

    def X(t: int) -> float:
        return ml + (t / T * pw if T > 0 else pw / 2)

    def Y(v: int) -> float:
        return mt + ph - (v / y_max) * ph

    parts: list[str] = []
    parts.append(
        f'<svg viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="{html.escape(title)}" xmlns="http://www.w3.org/2000/svg" '
        f'style="width:100%;height:auto;background:#fff;border:1px solid #e2e8f0;border-radius:10px">'
    )
    # 标题
    parts.append(
        f'<text x="{ml}" y="22" font-size="15" font-weight="700" fill="#0f172a" '
        f'font-family="system-ui,-apple-system,&quot;Segoe UI&quot;,sans-serif">'
        f'{html.escape(title)}</text>'
    )

    # 网格 + Y 轴刻度
    y_ticks = list(range(0, y_max + 1, y_step))
    for v in y_ticks:
        y = Y(v)
        parts.append(
            f'<line x1="{ml}" y1="{y:.1f}" x2="{width - mr}" y2="{y:.1f}" '
            f'stroke="#eef2f7" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{ml - 8}" y="{y + 4:.1f}" font-size="11" fill="#64748b" '
            f'text-anchor="end" font-family="system-ui,sans-serif">{v}</text>'
        )
    # Y 轴标题
    parts.append(
        f'<text x="16" y="{mt + ph / 2:.0f}" font-size="11" fill="#64748b" '
        f'text-anchor="middle" transform="rotate(-90 16 {mt + ph / 2:.0f})" '
        f'font-family="system-ui,sans-serif">在场人数（人）</text>'
    )

    # X 轴刻度
    for t in _x_ticks(T, pw):
        x = X(t)
        parts.append(
            f'<line x1="{x:.1f}" y1="{mt + ph}" x2="{x:.1f}" y2="{mt + ph + 5}" '
            f'stroke="#94a3b8" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{x:.1f}" y="{mt + ph + 20}" font-size="11" fill="#64748b" '
            f'text-anchor="middle" font-family="system-ui,sans-serif">{t}</text>'
        )
    parts.append(
        f'<text x="{ml + pw / 2:.0f}" y="{height - 6}" font-size="11" fill="#64748b" '
        f'text-anchor="middle" font-family="system-ui,sans-serif">分钟（第 0 分钟为开场）</text>'
    )

    # 坐标轴
    parts.append(
        f'<line x1="{ml}" y1="{mt}" x2="{ml}" y2="{mt + ph}" stroke="#94a3b8" stroke-width="1.2"/>'
    )
    parts.append(
        f'<line x1="{ml}" y1="{mt + ph}" x2="{width - mr}" y2="{mt + ph}" '
        f'stroke="#94a3b8" stroke-width="1.2"/>'
    )

    # 峰值参考虚线
    if peak_minutes and data_max > 0:
        py = Y(data_max)
        parts.append(
            f'<line x1="{ml}" y1="{py:.1f}" x2="{width - mr}" y2="{py:.1f}" '
            f'stroke="{color}" stroke-width="1" stroke-dasharray="5 4" opacity="0.45"/>'
        )

    # 面积 + 折线
    pts = " ".join(f"{X(t):.1f},{Y(v):.1f}" for t, v in enumerate(curve))
    area_pts = (
        f"{X(0):.1f},{Y(0):.1f} "
        + pts
        + f" {X(T):.1f},{Y(0):.1f}"
    )
    parts.append(f'<polygon points="{area_pts}" fill="{color}" opacity="0.10"/>')
    parts.append(
        f'<polyline points="{pts}" fill="none" stroke="{color}" stroke-width="2.4" '
        f'stroke-linejoin="round" stroke-linecap="round"/>'
    )

    # 逐分钟点（数据少时全部画点；多时只画峰值与人工点，避免拥挤）
    if T <= 60:
        for t, v in enumerate(curve):
            parts.append(
                f'<circle cx="{X(t):.1f}" cy="{Y(v):.1f}" r="2.2" fill="{color}">'
                f"<title>第 {t} 分钟末：{v} 人</title></circle>"
            )

    # 人工点数标记（橙色菱形）
    for m in manuals:
        x, y = X(m.minute), Y(m.count)
        d = 6
        parts.append(
            f'<path d="M {x:.1f} {y - d} L {x + d} {y} L {x:.1f} {y + d} L {x - d} {y} Z" '
            f'fill="#f59e0b" stroke="#7c2d12" stroke-width="1">'
            f"<title>人工点数 · 第 {m.minute} 分钟：{m.count} 人（曲线须与此重合）</title></path>"
        )

    # 峰值点
    for t in peak_minutes:
        v = curve[t]
        x, y = X(t), Y(v)
        parts.append(
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="5" fill="#fff" stroke="{color}" stroke-width="3">'
            f"<title>峰值 {v} 人 · 第 {t} 分钟末</title></circle>"
        )
        parts.append(
            f'<text x="{x + 8:.1f}" y="{y - 8:.1f}" font-size="12" font-weight="700" '
            f'fill="{color}" font-family="system-ui,sans-serif">峰值 {v} 人</text>'
        )

    # 图例
    lx = width - mr - 150
    ly = mt - 14
    parts.append(
        f'<line x1="{lx}" y1="{ly}" x2="{lx + 22}" y2="{ly}" stroke="{color}" '
        f'stroke-width="2.4"/>'
        f'<text x="{lx + 28}" y="{ly + 4}" font-size="11" fill="#334155" '
        f'font-family="system-ui,sans-serif">人数曲线（整数补全）</text>'
    )
    parts.append(
        f'<path d="M {lx + 120} {ly - 5} L {lx + 126} {ly} L {lx + 120} {ly + 5} '
        f'L {lx + 114} {ly} Z" fill="#f59e0b" stroke="#7c2d12" stroke-width="1"/>'
        f'<text x="{lx + 132}" y="{ly + 4}" font-size="11" fill="#334155" '
        f'font-family="system-ui,sans-serif">人工点数</text>'
    )

    parts.append("</svg>")
    return "".join(parts)
