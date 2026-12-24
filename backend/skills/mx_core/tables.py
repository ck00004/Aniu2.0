"""Decode named cells of a Miaoxiang column table. No position-based guesses."""

from __future__ import annotations

import re

LABELS = frozenset(
    (
        "上涨家数",
        "下跌家数",
        "涨停家数",
        "跌停家数",
        "炸板家数",
        "连板高度",
        "昨日涨停家数",
        "晋级家数",
        "高位大跌家数",
        "高位股家数",
        "主线板块",
        "主线净流入亿元",
        "成交额亿元",
        "小盘涨跌幅",
        "大盘涨跌幅",
        "所属行业",
        "证券代码",
        "交易时间",
        "时间",
        "收盘价",
        "成交价",
        "is_closed",
        "分钟成交量(股)",
        "分钟成交量（股）",
        "分钟成交量(手)",
        "分钟成交量（手）",
        "成交量(股)",
        "成交量（股）",
        "成交量(手)",
        "成交量（手）",
    )
)


def table_rows(response):
    node = response
    for k in ("data", "data", "searchDataResultDTO", "dataTableDTOList"):
        if not isinstance(node, dict):
            return
        node = node.get(k)
    if not isinstance(node, list):
        return
    for dto in node:
        if not isinstance(dto, dict):
            continue
        table = dto.get("table")
        names = dto.get("nameMap")
        if not isinstance(table, dict) or not isinstance(names, dict):
            continue
        axis = table.get("headName")
        if not isinstance(axis, list):
            continue
        columns = {}
        duplicate = False
        for key, column in table.items():
            name = str(names.get(key, key)).strip()
            if name not in LABELS or not isinstance(column, list):
                continue
            if name in columns or len(column) != len(axis):
                duplicate = True
                break
            columns[name] = column
        if not columns or duplicate:
            continue
        hint = str(dto.get("code", "")) + " " + str(dto.get("entityName", ""))
        for i, label in enumerate(axis):
            row = {
                key: values[i]
                for key, values in columns.items()
                if isinstance(values[i], (int, str, float))
                and not isinstance(values[i], bool)
            }
            if "is_closed" in columns:
                # Preserve negative/unknown flags across the column-to-row adapter.
                row["is_closed"] = columns["is_closed"][i] is True
            if not row:
                continue
            dim = str(label).strip()
            if re.fullmatch(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d(?::\d\d)?", dim):
                row.setdefault("交易时间", dim)
            if re.fullmatch(r"\d{4}-\d\d-\d\d", dim):
                row.setdefault("日期", dim)
            text = hint if "交易时间" in row or "日期" in row else dim
            codes = set(re.findall(r"(?<!\d)(\d{6})(?!\d)", text))
            if len(codes) == 1:
                row.setdefault("证券代码", codes.pop())
            yield row
