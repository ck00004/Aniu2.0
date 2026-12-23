"""Read-only gotdx gateway. Never forward an MX key, account ID, or order."""

from __future__ import annotations
from datetime import datetime, time, timedelta
from math import isfinite
import re
from urllib.parse import urlsplit
from time import monotonic
import httpx
from app.core.config import get_settings
from app.services.service_values import SHANGHAI_TZ
from app.services.trading_calendar_service import trading_calendar_service
from .history import extract, query_spec

VALID = re.compile(r"(?:60|68|00|30|92|43|83|87|88)[0-9]{4}")


class FeedError(ValueError):
    pass


def gateway():
    settings = get_settings()
    url = settings.gotdx_url.rstrip("/")
    try:
        base = urlsplit(url)
        port = base.port
    except ValueError as exc:
        raise FeedError("未配置有效的 ANIU_GOTDX_URL") from exc
    if (
        not base.hostname
        or base.scheme not in {"http", "https"}
        or base.username is not None
        or port == 0
        or base.query
        or base.fragment
    ):
        raise FeedError("未配置有效的 ANIU_GOTDX_URL")
    headers = (
        {"Authorization": "Bearer " + settings.gotdx_token}
        if settings.gotdx_token
        else {}
    )
    return httpx.Client(
        base_url=url,
        headers=headers,
        timeout=httpx.Timeout(21, connect=3),
        trust_env=False,
        follow_redirects=False,
    )


def request(client, route, **params):
    try:
        r = client.get(route, params=params)
        if r.status_code == 401:
            raise FeedError("网关认证失败")
        if r.status_code == 502:
            raise FeedError(
                {
                    "upstream_connect_failed": "TDX 上游候选节点均未建立可用连接",
                    "upstream_timeout": "TDX 上游请求超时",
                    "invalid_data": "上游数据异常",
                    "no_bars": "区间内未返回分钟线",
                    "truncated": "分钟线达到单次返回上限",
                }.get(r.text.strip(), "行情上游连接或协议失败")
            )
        r.raise_for_status()
        doc = r.json()
        if not isinstance(doc, dict) or doc.get("source") != "gotdx":
            raise FeedError("网关格式不匹配")
        stamp = datetime.fromisoformat(doc["received_at"])
        if (
            not stamp.tzinfo
            or abs((datetime.now(SHANGHAI_TZ) - stamp).total_seconds()) > 60
        ):
            raise FeedError("网关时间过期或时钟不同步")
        return doc
    except FeedError:
        raise
    except httpx.HTTPError as exc:
        raise FeedError("网关不可达或响应超时") from exc
    except (TypeError, KeyError, ValueError) as exc:
        raise FeedError("网关响应格式异常") from exc


def _valid_price(value):
    return type(value) in (float, int) and isfinite(value) and 0 < value < 1e7


def _session(day):
    month = trading_calendar_service._load_calendar()["months"].get(day[:7], {})
    return day in month.get("trading_days", [])


def _fresh(clock, now):
    dt = datetime.combine(now.date(), time.fromisoformat(clock), tzinfo=SHANGHAI_TZ)
    # Ignore stale fields during continuous trading, tolerate lunch and after-close snapshots.
    if dt > now + timedelta(seconds=5):
        return False
    hm = now.strftime("%H:%M:%S")
    if "09:25:00" <= hm < "09:30:00":
        return clock >= "09:24:00"
    if "11:30:00" <= hm < "13:00:00":
        return clock >= "11:28:00"
    if hm >= "15:00:00":
        return clock >= "14:58:00"
    return (now - dt).total_seconds() <= 120


def _auction(item, now):
    state = item.get("auction_state")
    if state != "undated":
        return {
            "state": state
            if state in {"truncated", "timeout", "upstream", "invalid"}
            else "unavailable"
        }
    rows = item.get("auction") or []
    hm = now.strftime("%H:%M:%S")
    if not rows or hm < "09:15:00":
        return {"state": "unavailable"}
    valid = []
    for row in rows:
        t = row["Time"]
        time.fromisoformat(t)
        if not "09:15:00" <= t <= "09:25:00":
            continue
        if (
            t > hm
            or (valid and t <= valid[-1]["Time"])
            or not _valid_price(row["Price"])
            or row["Flag"] not in (1, -1)
            or any(type(row[k]) != int or row[k] < 0 for k in ("Matched", "Unmatched"))
        ):
            return {"state": "invalid"}
        valid.append(row)
    if not valid:
        return {"state": "unavailable"}
    last = valid[-1]
    if hm < "09:25:00" and not _fresh(last["Time"], now):
        return {"state": "stale"}
    if hm >= "09:25:00" and last["Time"] < "09:24:00":
        return {"state": "stale"}
    before = next((p for p in reversed(valid) if p["Time"] < "09:20:00"), None)
    return dict(
        before_0920=round(before["Price"], 4) if before else None,
        after_0920_change=round(last["Price"] / before["Price"] - 1, 6)
        if before and last["Time"] >= "09:20:00"
        else None,
        state="indicative",
        time=last["Time"],
        price=round(last["Price"], 4),
        matched=last["Matched"],
        unmatched=last["Unmatched"],
        side=("买" if last["Flag"] == 1 else "卖") if last["Unmatched"] else "平",
        points=len(valid),
    )


def overview(client, codes, now, *, auction=False, indices=False):
    codes = list(dict.fromkeys(codes))
    output = dict(
        source="gotdx",
        as_of=now.isoformat(timespec="seconds"),
        total=len(codes),
        quotes=[],
        missing=[],
        indices={},
        auction_requested=auction,
        auction_only=[],
        issues=[],
    )
    requested = [c for c in codes if VALID.fullmatch(c)]
    day = now.strftime("%Y%m%d")
    trading = _session(now.date().isoformat())
    if not trading:
        output["issues"].append("非已知交易日，不使用旧快照")
    started = monotonic()
    for pos in range(0, len(requested), 40):
        batch = requested[pos : pos + 40]
        if not trading:
            break
        if monotonic() - started > 45:
            output["issues"].append("行情采集超时")
            break
        try:
            doc = request(
                client, "/v1/overview", symbols=",".join(batch), auction=int(auction)
            )
            if str(doc.get("server_day")) != day:
                raise FeedError("行情服务器日期未确认")
            observed = datetime.fromisoformat(doc["received_at"]).astimezone(
                SHANGHAI_TZ
            )
            if (
                observed.date() == now.date()
                and 0 <= (observed - now).total_seconds() <= 90
            ):
                now = observed
            rows = doc["items"]
            found = [r["symbol"] for r in rows]
            if len(found) != len(set(found)) or set(found) - set(batch):
                raise FeedError("行情代码冲突")
            for row in rows:
                try:
                    auction_data = _auction(row, now) if auction else {}
                    pre = now.strftime("%H:%M") < "09:30"
                    if (
                        not _valid_price(row.get("prev_close"))
                        or not _fresh(row.get("clock", "00:00:00"), now)
                        or (not pre and not _valid_price(row.get("price")))
                    ):
                        if auction_data.get("state") == "indicative":
                            output["auction_only"].append(
                                {"symbol": row["symbol"], "auction": auction_data}
                            )
                        continue
                    data = dict(
                        symbol=row["symbol"],
                        clock=row["clock"],
                        prev_close=row["prev_close"],
                        price=None if pre else row["price"],
                    )
                    if not pre:
                        data.update(
                            {
                                k: row[k]
                                for k in ("open", "high", "low")
                                if _valid_price(row.get(k))
                            }
                        )
                    if auction:
                        data["auction"] = auction_data
                    output["quotes"].append(data)
                except (KeyError, ValueError, TypeError):
                    continue
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            output["issues"].append(
                str(e) if isinstance(e, FeedError) else "行情格式异常"
            )
    if trading and indices:
        try:
            ix = request(client, "/v1/indices")
            if str(ix.get("server_day")) == day:
                for code in ("000001", "399001", "399006"):
                    row = ix["indices"].get(code, {})
                    if (
                        _valid_price(row.get("price"))
                        and _valid_price(row.get("prev_close"))
                        and _fresh(row["clock"], now)
                    ):
                        output["indices"][code] = {
                            k: row[k] for k in ("price", "prev_close", "clock")
                        }
        except (AttributeError, KeyError, ValueError, TypeError):
            pass
        if len(output["indices"]) < 3:
            output["issues"].append("指数覆盖不完整")
    by_code = {q["symbol"]: q for q in output["quotes"]}
    output["missing"] = [c for c in codes if c not in by_code]
    by_code.update({r["symbol"]: r for r in output["auction_only"]})
    output["auction_missing"] = [
        c
        for c in codes
        if auction
        and by_code.get(c, {}).get("auction", {}).get("state") != "indicative"
    ]
    output["complete"] = not output["missing"] and not output["auction_missing"]
    output["issues"] = list(dict.fromkeys(output["issues"]))
    return output


def watch_codes(watch):
    codes = watch.get("codes") if isinstance(watch, dict) else None
    if (
        not isinstance(codes, list)
        or any(not isinstance(c, str) or not re.fullmatch("[0-9]{6}", c) for c in codes)
        or watch.get("total") != len(set(codes))
        or len(set(codes)) != len(codes)
    ):
        raise FeedError("无法核实自选清单")
    return codes


def watch_report(watch, now):
    if not isinstance(watch, dict):
        watch = {}
    try:
        codes = watch_codes(watch)
        with gateway() as client:
            return overview(
                client,
                codes,
                now,
                auction="09:15" <= now.strftime("%H:%M") < "09:30",
                indices=True,
            )
    except FeedError as e:
        return dict(
            source="gotdx",
            complete=False,
            total=watch.get("total") if isinstance(watch.get("total"), int) else None,
            quotes=[],
            missing=[
                c
                for c in (watch.get("codes") or [])
                if isinstance(c, str) and re.fullmatch("[0-9]{6}", c)
            ]
            if isinstance(watch.get("codes"), list)
            else [],
            auction_missing=[],
            issues=[str(e)],
        )


def summary(r):
    message = f"gotdx 自选行情覆盖 {len(r['quotes'])}/{r.get('total') if r.get('total') is not None else '未知'}"
    if r["missing"]:
        message += "，缺失 " + "、".join(r["missing"])
    if r["auction_missing"]:
        message += "，竞价未确认 " + "、".join(r["auction_missing"])
    if r.get("auction_requested"):
        message += "。竞价为参考快照，日期由网关心跳辅助核验，原生数量单位未确认，不作为实际成交"
    return message + "。" + "。".join(r["issues"])


def history(client, record):
    return load_minutes(client, *query_spec(record))


def load_minutes(client, codes, start, end):
    rows = []
    gaps = []
    started = monotonic()
    for code in codes:
        if monotonic() - started > 70:
            raise FeedError("分钟线查询超时，未采用部分返回")
        doc = request(
            client,
            "/v1/minutes",
            symbol=code,
            start=start.isoformat(),
            end=end.isoformat(),
        )
        if (
            doc.get("symbol") != code
            or doc.get("unit") != "shares"
            or doc.get("period") != "1m"
            or doc.get("adjust") != "none"
        ):
            raise FeedError("代码、周期、复权或单位不符")
        counts = {}
        now = datetime.now(SHANGHAI_TZ)
        for bar in doc["rows"]:
            ts = datetime.strptime(bar["time"], "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=SHANGHAI_TZ
            )
            hm = ts.strftime("%H:%M")
            if (
                not start <= ts.date() <= end
                or ts > now
                or ts.second
                or not ("09:30" <= hm <= "11:30" or "13:00" <= hm <= "15:00")
                or not _valid_price(bar["price"])
                or type(bar["volume"]) != int
                or bar["volume"] < 0
            ):
                raise FeedError("分钟行情时间、价格或成交量异常")
            counts[ts.date()] = counts.get(ts.date(), 0) + 1
            rows.append(
                dict(
                    symbol=code,
                    time=bar["time"],
                    price=bar["price"],
                    volume=bar["volume"],
                )
            )
        if not counts:
            raise FeedError(f"{code} 无分钟数据")
        for i in range((end - start).days + 1):
            d = start + timedelta(days=i)
            if _session(d.isoformat()) and counts.get(d, 0) < 240:
                gaps.append(f"{code} {d} · {counts.get(d, 0)} 条")
    return dict(
        csv_text=extract({"data": rows}, codes, start, end), source="gotdx", gaps=gaps
    )
