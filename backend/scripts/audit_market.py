"""Read-only gateway smoke check using a public symbol. No MX key or scheduler."""

import argparse
from datetime import datetime, timedelta
import json
from app.services.service_values import SHANGHAI_TZ
from app.services.research import market_feed as feed


def probe(client, symbol, now):
    report = dict(
        gateway=False, heartbeat=False, quote=False, minutes=False, auction="unverified"
    )
    try:
        info = feed.request(client, "/health")
        if info.get("service") != "aniu-marketd" or info.get("version") != 1:
            raise feed.FeedError("网关版本不匹配")
        report["gateway"] = True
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
    live = feed.overview(client, [symbol], now, auction=True)
    report["quote"] = bool(live["quotes"])
    report["quote_issues"] = live["issues"]
    available = live["quotes"] or live["auction_only"]
    if available:
        report["auction"] = available[0]["auction"]["state"]
    try:
        end = now.date()
        data = feed.load_minutes(client, [symbol], end - timedelta(days=5), end)
        report.update(minutes=True, gaps=data["gaps"])
    except feed.FeedError as e:
        report["error"] = str(e)
    except (TypeError, KeyError, ValueError, OverflowError):
        report["error"] = "分钟线格式异常"
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--symbol", default="600000")
    args = parser.parse_args()
    if not feed.VALID.fullmatch(args.symbol):
        parser.error("无效 A 股代码")
    try:
        with feed.gateway() as client:
            data = probe(client, args.symbol, datetime.now(SHANGHAI_TZ))
    except feed.FeedError as exc:
        data = dict(gateway=False, error=str(exc))
    print(json.dumps(data, ensure_ascii=False, indent=2))
    raise SystemExit(
        0 if all(data.get(k) for k in ("same_day", "quote", "minutes")) else 1
    )
