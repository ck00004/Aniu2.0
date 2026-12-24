"""Read-only gateway smoke check using a public symbol. No MX key or scheduler."""

import argparse
import csv
from datetime import datetime, timedelta
import io
import json
from app.services.service_values import SHANGHAI_TZ
from app.services.research import market_feed as feed


def probe(client, symbol, now):
    report = {
        "symbol": symbol,
        "gateway_port": getattr(getattr(client, "base_url", None), "port", None),
        "gateway": False,
        "heartbeat": False,
        "quote": False,
        "minutes": False,
        "auction": "unverified",
    }
    try:
        info = feed.request(client, "/health")
        if info.get("service") != "aniu-marketd" or info.get("version") != 1:
            raise feed.FeedError("网关版本不匹配")
        report["gateway"] = True
        capability = info.get("minute_capability")
        report["minute_capability"] = (
            capability if capability in feed.MINUTE_PATHS else "unknown"
        )
    except feed.FeedError as e:
        report["error"] = str(e)
        return report
    try:
        beat = feed.request(client, "/v1/heartbeat")
        day = datetime.strptime(str(beat["server_day"]), "%Y%m%d").date()
        report.update(
            heartbeat=True, server_day=day.isoformat(), same_day=day == now.date()
        )
    except feed.FeedError as e:
        report["heartbeat_error"] = str(e)
    except (KeyError, ValueError, TypeError):
        report["heartbeat_error"] = "心跳日期异常"
    live = feed.overview(client, [symbol], now, auction=True, minutes=True)
    if "intraday_minutes" in live:
        intraday = live["intraday_minutes"]
        report["ai_minutes"] = intraday["by_symbol"].get(symbol)
        if report["ai_minutes"] is None:
            report["ai_minute_error"] = intraday["errors"].get(
                symbol, "quote_unavailable"
            )
    report["quote"] = bool(live["quotes"])
    report["quote_issues"] = live["issues"]
    available = live["quotes"] or live["auction_only"]
    if available:
        report["auction"] = available[0]["auction"]["state"]
    try:
        end = now.date()
        data = feed.load_minutes(
            client, [symbol], end - timedelta(days=5), end, audit=True
        )
        forming = set(data["minute_stats"][symbol]["forming_times"])
        replay = {r["time"] for r in csv.DictReader(io.StringIO(data["csv_text"]))}
        report.update(
            minutes=True,
            gaps=data["gaps"],
            minute_stats=data["minute_stats"][symbol],
            has_closed_minutes=bool(data["csv_text"]),
            backtest_excludes_forming=forming.isdisjoint(replay) if forming else None,
        )
    except feed.FeedError as e:
        report["error"] = str(e)
    except (TypeError, KeyError, ValueError, OverflowError):
        report["error"] = "分钟线格式异常"
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--symbol", default="600000")
    parser.add_argument(
        "--require-forming",
        action="store_true",
        help="盘中要求 AI 收到未收盘记录，并实测同批未收盘时间没有出现在回测 CSV 中",
    )
    args = parser.parse_args()
    if not feed.VALID.fullmatch(args.symbol):
        parser.error("无效 A 股代码")
    try:
        with feed.gateway() as client:
            data = probe(client, args.symbol, datetime.now(SHANGHAI_TZ))
    except feed.FeedError as exc:
        data = dict(gateway=False, error=str(exc))
    ok = all(data.get(k) for k in ("same_day", "quote", "minutes"))
    if data.get("backtest_excludes_forming") is False:
        ok = False
    if args.require_forming:
        live = (data.get("ai_minutes") or {}).get("rows", [])
        data["forming_verified"] = (
            any(row["is_closed"] is False for row in live)
            and data.get("backtest_excludes_forming") is True
        )
        ok = ok and data["forming_verified"]
    print(json.dumps(data, ensure_ascii=False, indent=2))
    raise SystemExit(0 if ok else 1)
