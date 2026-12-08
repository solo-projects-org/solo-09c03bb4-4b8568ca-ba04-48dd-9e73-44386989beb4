"""CSV 读取：进/出闸累计读数（分钟号, 读数）与样例人工点数（分钟号, 人数）。

兼容可选表头（首行第一列不是整数时视为表头）、BOM、首尾空白。
"""

from __future__ import annotations

import csv
import io
from pathlib import Path

from .solver import ManualPoint, Reading


class CsvFormatError(ValueError):
    """CSV 结构/格式错误（区别于约束冲突 ConflictError）。"""


def _parse_int(token: str, what: str, lineno: int) -> int:
    t = token.strip()
    if t == "":
        raise CsvFormatError(f"第 {lineno} 行{what}为空")
    try:
        # 拒绝 1.0 / 1.2 之类：读数与分钟号都必须是整数
        return int(t, 10)
    except ValueError as exc:
        raise CsvFormatError(f"第 {lineno} 行{what}不是整数：{token!r}") from exc


def parse_readings_csv(raw: bytes | str, gate_name: str) -> list[Reading]:
    if isinstance(raw, bytes):
        text = raw.decode("utf-8-sig")
    else:
        text = raw.encode("utf-8-sig").decode("utf-8-sig")
    reader = csv.reader(io.StringIO(text))
    rows: list[Reading] = []
    for lineno, row in enumerate(reader, start=1):
        if not row or all((c or "").strip() == "" for c in row):
            continue  # 跳过空行
        if len(row) < 2:
            raise CsvFormatError(
                f"{gate_name} CSV 第 {lineno} 行只有 {len(row)} 列，应为「分钟号,读数」两列"
            )
        minute_tok, value_tok = row[0], row[1]
        # 表头行：第一列非整数且含字母/中文
        if lineno == 1 and not _looks_like_int(minute_tok):
            continue
        minute = _parse_int(minute_tok, "分钟号", lineno)
        value = _parse_int(value_tok, "读数", lineno)
        rows.append(Reading(minute=minute, value=value))
    if not rows:
        raise CsvFormatError(f"{gate_name} CSV 没有可解析的数据行（需要「分钟号,读数」）")
    return rows


def parse_manual_csv(raw: bytes | str) -> list[ManualPoint]:
    if isinstance(raw, bytes):
        text = raw.decode("utf-8-sig")
    else:
        text = raw
    reader = csv.reader(io.StringIO(text))
    points: list[ManualPoint] = []
    for lineno, row in enumerate(reader, start=1):
        if not row or all((c or "").strip() == "" for c in row):
            continue
        if len(row) < 2:
            raise CsvFormatError(f"人工点数 CSV 第 {lineno} 行列数不足，应为「分钟号,人数」")
        if lineno == 1 and not _looks_like_int(row[0]):
            continue
        minute = _parse_int(row[0], "分钟号", lineno)
        count = _parse_int(row[1], "人工点数", lineno)
        points.append(ManualPoint(minute=minute, count=count))
    return points


def read_readings_file(path: str | Path, gate_name: str) -> list[Reading]:
    return parse_readings_csv(Path(path).read_bytes(), gate_name)


def read_manual_file(path: str | Path) -> list[ManualPoint]:
    return parse_manual_csv(Path(path).read_bytes())


def _looks_like_int(token: str) -> bool:
    try:
        int(token.strip(), 10)
        return True
    except (ValueError, AttributeError):
        return False
