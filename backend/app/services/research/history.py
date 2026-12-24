"""Convert known structured minute bars. Do not interpret prose or cumulative volumes."""

from datetime import datetime, timedelta
from math import isfinite
import io, csv, re
from skills.mx_core.tables import table_rows
from app.services.service_values import SHANGHAI_TZ


def query_spec(record):
    snap = record.payload.get("snapshot", {})
    at = record.payload.get("decision_at") or snap.get("as_of")
    if not at:
        raise ValueError
    start = datetime.fromisoformat(at).astimezone(SHANGHAI_TZ).date()
    stop = min(start + timedelta(days=7), datetime.now(SHANGHAI_TZ).date())
    if start > stop:
        raise ValueError
    codes = list(
        dict.fromkeys(
            str(v).split(".")[0]
            for v in (
                [p.get("symbol") for p in record.payload.get("plans", [])]
                + snap.get("watch", [])
            )
            if re.fullmatch(r"[0-9]{6}(?:\.[A-Z]+)?", str(v))
        )
    )[:12]
    if not codes:
        raise ValueError
    return codes, start, stop


def extract(payload, codes, start, stop):
    joined = {}
    unclosed = set()
    for row in table_rows(payload):
        code = str(row.get("证券代码", "")).split(".")[0]
        ts = row.get("交易时间") or row.get("时间")
        if code not in codes or not ts or ":" not in str(ts):
            continue
        key = (code, str(ts))
        if row.get("is_closed", True) is not True:
            unclosed.add(key)
            joined.pop(key, None)
            continue
        if key in unclosed:
            continue
        record = joined.setdefault(key, dict(symbol=code, time=ts))
        for field, value in row.items():
            if field in ("收盘价", "成交价"):
                k, v = "price", float(value)
            elif re.fullmatch(r"(分钟)?成交量[（(][手股][）)]", field):
                if not re.fullmatch(r"\d{1,12}", str(value)):
                    continue
                k, v = "volume", int(value) * (100 if "手" in field else 1)
            else:
                continue
            if k in record and record[k] != v:
                raise ValueError("行情字段冲突")
            record[k] = v
    nodes = list(joined.values()) if joined else [payload]
    rows = {}
    for _ in range(100000):
        if not nodes:
            break
        row = nodes.pop()
        if isinstance(row, list):
            nodes.extend(row[:50000])
            continue
        if not isinstance(row, dict):
            continue
        if row.get("is_closed", True) is not True:
            continue
        code = str(
            row.get("symbol") or row.get("SECURITY_CODE") or row.get("证券代码") or ""
        ).split(".")[0]
        ts = row.get("time") or row.get("时间") or row.get("交易时间")
        if code not in codes or not ts:
            nodes.extend(list(row.values())[:80])
            continue
        if ":" not in str(ts):
            continue
        at = datetime.fromisoformat(str(ts))
        if at.tzinfo:
            at = at.astimezone(SHANGHAI_TZ).replace(tzinfo=None)
        if not start <= at.date() <= stop:
            continue
        price = float(row.get("price") or row.get("收盘价") or row.get("成交价") or 0)
        volume = str(
            row.get(
                "volume", row.get("分钟成交量(股)", row.get("分钟成交量（股）", ""))
            )
        )
        if not isfinite(price) or price <= 0 or not re.fullmatch("[0-9]{1,13}", volume):
            continue
        if (at, code) in rows:
            raise ValueError
        rows[at, code] = (price, int(volume))
    if not rows or len(rows) > 50000:
        raise ValueError
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["symbol", "time", "price", "volume"])
    for (at, code), values in sorted(rows.items()):
        writer.writerow([code, at.isoformat(sep=" ", timespec="seconds"), *values])
    return buf.getvalue()


def history(client, record):
    codes, start, stop = query_spec(record)
    payload = client.query_market(
        f"{'、'.join(codes)} 从{start}到{stop}的历史分钟行情，每行给出证券代码、交易时间（上海）、收盘价、分钟成交量（股），不要累计成交量"
    )
    return extract(payload, codes, start, stop)
