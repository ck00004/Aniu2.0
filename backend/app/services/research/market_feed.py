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
MINUTE_TOLERANCE = 120
# One-minute bars carry end labels. The opening prints at 09:30 and 13:00
# cannot make up for a missing minute in either session.
MINUTE_ENDS = frozenset(
    f"{minute // 60:02d}:{minute % 60:02d}"
    for opening in (9 * 60 + 30, 13 * 60)
    for minute in range(opening + 1, opening + 121)
)
MINUTE_PATHS = ("history", "security_bars", "history+security_bars")
GATEWAY_FAILURES = {
    "upstream_connect_failed": "TDX 上游候选节点均未建立可用连接",
    "upstream_timeout": "TDX 上游请求超时",
    "upstream_unavailable": "行情上游连接或协议失败",
    "invalid_data": "上游数据异常",
    "no_bars": "区间内未返回分钟线",
    "no_bars_both": "TDX 历史和普通分钟线接口在该区间均未返回数据",
    "truncated": "分钟线达到单次返回上限",
}
MINUTE_USAGE = (
    "时间为上海时间的分钟结束标签。is_closed=false 表示尚未确认收盘，"
    "只供盘中分析，量额仍会变化，不得作为完整分钟指标、收盘确认信号或回测输入。"
    "超前超过 60 秒的记录需复核。缺失时不要补造数据。"
)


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
                GATEWAY_FAILURES.get(r.text.strip(), "行情上游连接或协议失败")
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


def clock_phase(at):
    hm = at.astimezone(SHANGHAI_TZ).strftime("%H:%M")
    for end, name in (
        ("09:15", "pre"),
        ("09:30", "auction"),
        ("11:30", "morning"),
        ("13:00", "lunch"),
        ("15:00", "afternoon"),
    ):
        if hm < end:
            return name
    return "closed"


def market_phase(at):
    now = at.astimezone(SHANGHAI_TZ)
    if _session(now.date().isoformat()):
        return clock_phase(now)
    month = trading_calendar_service._load_calendar()["months"].get(
        now.strftime("%Y-%m")
    )
    return (
        "non_trading"
        if month and isinstance(month.get("trading_days"), list)
        else "unknown"
    )


def record_day(report, doc, kind, count, day):
    value = doc.get("server_day")
    raw = (
        str(value)
        if type(value) in (int, str) and re.fullmatch("[0-9]{8}", str(value))
        else None
    )
    status = (
        "match"
        if raw == day
        else "missing"
        if value is None
        else "mismatch"
        if raw
        else "invalid"
    )
    error = doc.get("day_error")
    if error not in (
        "heartbeat_failed",
        "empty_heartbeat",
        "invalid_heartbeat",
        "busy",
    ):
        error = None
    report["date_checks"].append(
        dict(
            endpoint=kind,
            expected=day,
            server_day=raw,
            status=status,
            reason=error,
            count=count,
        )
    )
    return status == "match"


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


def _intraday(at):
    return time(9, 30) <= at.time() < time(11, 30) or time(13) <= at.time() < time(15)


def overview(client, codes, now, *, auction=False, indices=False, minutes=False):
    codes = list(dict.fromkeys(codes))
    output = dict(
        source="gotdx",
        as_of=now.isoformat(timespec="seconds"),
        total=len(codes),
        quotes=[],
        missing=[],
        indices={},
        auction_requested=auction,
        date_checks=[],
        filtered=dict(
            invalid_code=0,
            date=0,
            missing=0,
            prev_close=0,
            clock=0,
            price=0,
            malformed=0,
            request=0,
        ),
        auction_only=[],
        issues=[],
    )
    requested = [c for c in codes if VALID.fullmatch(c)]
    rejected = output["filtered"]
    rejected["invalid_code"] = len(codes) - len(requested)
    day = now.strftime("%Y%m%d")
    trading = _session(now.date().isoformat())
    live = trading and minutes and _intraday(now)
    if live:
        output["intraday_minutes"] = {
            "usage": MINUTE_USAGE,
            "unit": "shares",
            "by_symbol": {},
            "errors": {},
            "missing": [],
        }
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
            params = {"symbols": ",".join(batch), "auction": int(auction)}
            if live:
                params["minutes"] = 1
            doc = request(client, "/v1/overview", **params)
            if not record_day(output, doc, "overview", len(batch), day):
                rejected["date"] += len(batch)
                output["issues"].append("行情服务器日期未确认")
                continue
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
            rejected["missing"] += len(batch) - len(found)
            for row in rows:
                try:
                    auction_data = _auction(row, now) if auction else {}
                    pre = now.strftime("%H:%M") < "09:30"
                    reason = None
                    if row.get("error") == "quote_unavailable":
                        reason = "missing"
                    elif not _valid_price(row.get("prev_close")):
                        reason = "prev_close"
                    elif not _fresh(row.get("clock", "00:00:00"), now):
                        reason = "clock"
                    elif not pre and not _valid_price(row.get("price")):
                        reason = "price"
                    if reason:
                        rejected[reason] += 1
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
                    if live:
                        # Failure here must not discard an independently valid quote.
                        minutes_data = _live_sample(row, observed)
                        if minutes_data:
                            output["intraday_minutes"]["by_symbol"][row["symbol"]] = (
                                minutes_data
                            )
                        else:
                            output["intraday_minutes"]["errors"][row["symbol"]] = (
                                _minute_issue(row)
                            )
                except (KeyError, ValueError, TypeError):
                    rejected["malformed"] += 1
                    continue
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            rejected["request"] += len(batch)
            output["issues"].append(
                str(e) if isinstance(e, FeedError) else "行情格式异常"
            )
    if trading and indices:
        try:
            ix = request(client, "/v1/indices")
            if record_day(output, ix, "indices", 3, day):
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
    if live:
        minute_context = output["intraday_minutes"]
        minute_context["missing"] = [
            c for c in codes if c not in minute_context["by_symbol"]
        ]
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


def watch_report(watch, now, minutes=False):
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
                minutes=minutes,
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


def detail_report(codes, now):
    """Separate bounded read; a detail failure never invalidates the quote census."""
    if codes:
        try:
            with gateway() as client:
                report = overview(client, codes, now, minutes=True)
            if "intraday_minutes" in report:
                return report["intraday_minutes"]
        except FeedError:
            pass
    return dict(
        usage=MINUTE_USAGE, unit="shares", by_symbol={}, errors={}, missing=list(codes)
    )


def research_day(now, phase):
    """A missing calendar month cannot establish the most recent session."""
    if phase in ("closed", "lunch"):
        return now.date() if _session(now.date().isoformat()) else None
    if phase not in ("pre", "non_trading"):
        return None
    for offset in range(1, 32):
        day = now.date() - timedelta(days=offset)
        if _session(day.isoformat()):
            return day
        month = trading_calendar_service._load_calendar()["months"].get(
            day.strftime("%Y-%m")
        )
        if not month or not isinstance(month.get("trading_days"), list):
            break
    return None


def _minute_error_code(exc):
    # Use an allowlist. Do not store raw exceptions, URLs or credentials.
    codes = {message: key for key, message in GATEWAY_FAILURES.items()}
    codes.update(
        {
            "网关认证失败": "authentication",
            "未配置有效的 ANIU_GOTDX_URL": "configuration",
            "网关不可达或响应超时": "transport",
            "网关时间过期或时钟不同步": "gateway_time",
            "分钟行情时钟来源异常": "clock",
            "分钟行情快照时间异常": "clock",
            "代码、周期、复权或单位不符": "identity",
            "分钟行情时间、价格、成交量或收盘标记异常": "invalid_bar",
            "分钟行情成交额异常": "invalid_amount",
            "无效代码": "invalid_code",
        }
    )
    if isinstance(exc, FeedError) and "无有效分钟数据" in str(exc):
        return "no_valid_bars"
    return codes.get(str(exc), "malformed")


def _research_close(client, code, day, end, due):
    try:
        if not VALID.fullmatch(code):
            raise FeedError("无效代码")
        stats = load_minutes(client, [code], day, day, audit=True)["minute_stats"][code]
        cov = stats["coverage"].get(day.isoformat(), {})
        latest = stats["latest"]
        labels = stats.get("session_labels") or []
        absent = sorted(due.difference(labels)) if "session_labels" in stats else []
        extra = sorted(set(labels) - due)
        if stats.get("forming"):
            error = cause = "forming"
        elif stats.get("quarantined"):
            error = cause = "quarantined"
        elif (
            cov.get("closed") != len(due) or cov.get("missing") != 0 or absent or extra
        ):
            error = "coverage"
            cause = (
                "calendar"
                if not cov
                else "unexpected_labels"
                if extra
                else "missing_labels"
            )
        elif (
            # Legacy summary-only readers supply verified counts without a row
            # flag. Normalized live rows must always carry an explicit True.
            latest.get("is_closed", "session_labels" not in stats) is not True
            or latest.get("time") != f"{day.isoformat()} {end}"
            or not _valid_price(latest.get("price"))
        ):
            error = cause = "close"
        else:
            return dict(
                symbol=code,
                close=latest["price"],
                time=latest["time"],
                closed_minutes=len(due),
            ), None
        return None, dict(
            symbol=code,
            error=error,
            cause=cause,
            path=stats.get("minute_path"),
            as_of=stats.get("as_of"),
            received=stats.get("received"),
            closed=len(due) - len(absent) if labels else cov.get("closed",0),
            first=labels[0] if labels else None,
            last=labels[-1] if labels else None,
            expected=len(due),
            missing_count=len(absent) if labels else cov.get("missing",len(due)),
            missing=absent[:8],
            extra=extra[:8],
            forming=stats.get("forming", 0),
            quarantined=stats.get("quarantined", 0),
        )
    except (ValueError, TypeError, KeyError, IndexError, OverflowError) as exc:
        return None, dict(
            symbol=code, error="request_or_format", cause=_minute_error_code(exc)
        )


def historical_close_context(codes, now, limit=90, *, phase=None):
    """Only closed, explicitly dated research bars. Never promote them to overview."""
    from .budget import scope

    now = now.astimezone(SHANGHAI_TZ)
    phase = phase or market_phase(now)
    day = research_day(now, phase)
    expected, end = (120, "11:30:00") if phase == "lunch" else (240, "15:00:00")
    selected = list(dict.fromkeys(codes))
    out = dict(
        usage="已收盘分钟线仅供研究，不能作为实时行情或写操作资格",
        phase=phase,
        date=day.isoformat() if day else None,
        end=end,
        expected=expected,
        total=len(selected),
        quotes=[],
        missing=[],
        not_requested=selected.copy(),
        failures={},
        write_eligible=False,
        complete=False,
    )
    if day is None or not selected:
        return out
    started = monotonic()
    budget = scope.get()
    due = {hm for hm in MINUTE_ENDS if hm <= end[:5]}
    diagnostics = out["diagnostics"] = []
    retry = []

    def has_time():
        return monotonic() - started < 40 and (not budget or budget.remaining() > 22)

    try:
        with gateway() as client:
            for code in selected[:limit]:
                if not has_time():
                    break
                out["not_requested"].pop(0)
                quote, detail = _research_close(client, code, day, end, due)
                if quote:
                    out["quotes"].append(quote)
                    continue
                diagnostics.append(detail)
                # Give the whole watchlist a first attempt before rechecking
                # transient misses. Never patch together prices from two snapshots.
                if detail["cause"] in {
                    "upstream_timeout",
                    "no_bars",
                    "no_bars_both",
                    "upstream_unavailable",
                    "transport",
                    "missing_labels",
                }:
                    retry.append(detail)
            for detail in retry[:3]:
                if not has_time():
                    break
                quote, second = _research_close(client, detail["symbol"], day, end, due)
                detail["retry"] = second["cause"] if second else "recovered"
                if quote:
                    out["quotes"].append(quote)
    except FeedError as exc:
        out["unavailable"] = True
        out["gateway_issue"] = _minute_error_code(exc)
    for detail in diagnostics:
        if detail.get("retry") == "recovered":
            continue
        error = detail["error"]
        out["failures"][error] = out["failures"].get(error, 0) + 1
        out["missing"].append(detail["symbol"])
    positions = {code: i for i, code in enumerate(selected)}
    out["quotes"].sort(key=lambda q: positions[q["symbol"]])
    out["complete"] = len(out["quotes"]) == len(selected)
    return out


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


def _minute_rows(doc, code, start, end, received):
    """Classify once using the market snapshot, never the later consumer clock."""
    if (
        not isinstance(doc, dict)
        or doc.get("symbol") != code
        or doc.get("unit") != "shares"
        or doc.get("period") != "1m"
        or doc.get("adjust") != "none"
        or not isinstance(doc.get("rows"), list)
    ):
        raise FeedError("代码、周期、复权或单位不符")
    # During a rolling upgrade an older gateway may only have received_at.
    source = doc.get("clock_source", "received_at")
    ref = received
    if "as_of" in doc or source != "received_at":
        stamp = datetime.fromisoformat(doc["as_of"])
        if stamp.tzinfo is None or source not in ("quote", "gateway"):
            raise FeedError("分钟行情时钟来源异常")
        ref = stamp.astimezone(SHANGHAI_TZ)
        # Quote freshness plus the gateway request deadline. This is independent
        # of the allowed lead of an end-labelled minute over the quote clock.
        if (
            ref.date() != received.date()
            or not -5 <= (received - ref).total_seconds() <= 138
        ):
            raise FeedError("分钟行情快照时间异常")
    excluded = doc.get("quarantined", 0)
    if type(excluded) is not int or excluded < 0:
        raise FeedError("隔离条数异常")
    previous = None
    rows = []
    for bar in doc["rows"]:
        if not isinstance(bar, dict):
            raise FeedError("分钟行情格式异常")
        ts = datetime.strptime(bar["time"], "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=SHANGHAI_TZ
        )
        hm = ts.strftime("%H:%M")
        if (
            not start <= ts.date() <= end
            or ts.second
            or not ("09:30" <= hm <= "11:30" or "13:00" <= hm <= "15:00")
            or (previous is not None and ts <= previous)
            or not _valid_price(bar["price"])
            or type(bar["volume"]) is not int
            or not 0 <= bar["volume"] <= 10**12
            or ("is_closed" in bar and type(bar["is_closed"]) is not bool)
            or ("as_of" in doc and "is_closed" not in bar)
        ):
            raise FeedError("分钟行情时间、价格、成交量或收盘标记异常")
        previous = ts
        ahead = (ts - ref).total_seconds()
        if ahead > 0 and (
            ahead > MINUTE_TOLERANCE
            or ts.date() != ref.date()
            or not _intraday(ref)
            or not _session(ref.date().isoformat())
        ):
            excluded += 1
            continue
        # A false flag is sticky, even if a delayed response crosses the boundary.
        closed = ahead <= 0 and bar.get("is_closed", True)
        row = {
            "symbol": code,
            "time": ts.strftime("%Y-%m-%d %H:%M:%S"),
            "price": bar["price"],
            "volume": bar["volume"],
            "is_closed": closed,
            "status": "closed" if closed else "forming",
        }
        if "amount" in bar:
            amount = bar["amount"]
            if type(amount) not in (int, float) or not isfinite(amount) or amount < 0:
                raise FeedError("分钟行情成交额异常")
            row["amount"] = amount
        if ahead > 60:
            row["time_warning"] = "超前超过 60 秒，需复核"
        rows.append(row)
    if not rows:
        raise FeedError(f"{code} 无有效分钟数据，隔离 {excluded} 条")
    return rows, ref, source, excluded


def _minute_issue(row):
    """Only pass known error codes to diagnostics and the analysis model."""
    reason = row.get("minute_error")
    if isinstance(reason, str) and reason in GATEWAY_FAILURES:
        return reason
    if "minutes" in row:
        return "stale_or_invalid"
    return "unavailable" if reason else "missing_minutes"


def _minute_path(doc):
    path = doc.get("minute_path")
    return path if path in MINUTE_PATHS else "unknown"


def _verified_closed_vwap(doc, ref, quote):
    """Gateway computes from its full validated bar set before wire truncation."""
    metric = doc.get("closed_session_vwap")
    if (
        not isinstance(metric, dict)
        or metric.get("scope") != "closed_regular_session_minutes"
    ):
        return None
    try:
        stamp = datetime.fromisoformat(metric["as_of"])
        expected = sum(label <= ref.strftime("%H:%M") for label in MINUTE_ENDS)
        volume, amount, price = (
            metric["volume_shares"],
            metric["amount_yuan"],
            metric["price"],
        )
        if (
            stamp.tzinfo is None
            or stamp != ref
            or doc.get("quarantined", 0) != 0
            or expected == 0
            or type(metric["closed_minutes"]) is not int
            or type(metric["expected_minutes"]) is not int
            or metric["closed_minutes"] != expected
            or metric["expected_minutes"] != expected
            or type(volume) is not int
            or not 0 < volume <= expected * 10**12
            or type(amount) not in (float, int)
            or not isfinite(amount)
            or amount <= 0
            or not _valid_price(price)
            or abs(price - amount / volume) > max(1e-8, price * 1e-8)
        ):
            return None
        if _valid_price(quote.get("low")) and price < quote["low"] * 0.97:
            return None
        if _valid_price(quote.get("high")) and price > quote["high"] * 1.03:
            return None
        return dict(
            scope=metric["scope"],
            as_of=ref.isoformat(),
            closed_minutes=expected,
            expected_minutes=expected,
            volume_shares=volume,
            amount_yuan=amount,
            price=price,
            usage="仅完整已收盘常规分钟的量额加权均价；排除未收盘及不明确的竞价边界，不冒充交易所累计均价。",
        )
    except (KeyError, ValueError, TypeError, OverflowError):
        return None


def _live_sample(quote, received):
    """Return only fresh observations, with explicit closure flags, for AI."""
    if not _intraday(received):
        return None
    try:
        day = received.date()
        rows, ref, source, excluded = _minute_rows(
            quote["minutes"], quote["symbol"], day, day, received
        )
        if source == "quote" and ref.time() != time.fromisoformat(quote["clock"]):
            return None
        fresh = [
            row
            for row in rows[-3:]
            if (
                received
                - datetime.fromisoformat(row["time"]).replace(tzinfo=SHANGHAI_TZ)
            ).total_seconds()
            <= 120
        ]
        if not fresh:
            return None
        result = {
            "as_of": ref.isoformat(),
            "clock_source": source,
            "minute_path": _minute_path(quote["minutes"]),
            "rows": fresh,
            "quarantined": excluded,
        }
        vwap = (
            _verified_closed_vwap(quote["minutes"], ref, quote)
            if not excluded
            else None
        )
        if vwap:
            result["closed_session_vwap"] = vwap
        else:
            result["vwap_status"] = "unavailable_or_incomplete"
        return result
    except (ValueError, TypeError, KeyError, OverflowError):
        return None


def _minute_coverage(closed, start, end, ref):
    """Check end labels due at this symbol's Shanghai snapshot, including missing days."""
    observed = {}
    for bar in closed:
        day, clock = bar["time"].split()
        observed.setdefault(day, set()).add(clock[:5])

    today = ref.date()
    cutoff = ref.strftime("%H:%M")
    coverage = {}
    for i in range((min(end, today) - start).days + 1):
        date = start + timedelta(days=i)
        day = date.isoformat()
        if not _session(day):
            continue
        due = MINUTE_ENDS
        if date == today:
            due = {label for label in MINUTE_ENDS if label <= cutoff}
        found = len(due.intersection(observed.get(day, ())))
        coverage[day] = {
            "closed": found,
            "expected": len(due),
            "missing": len(due) - found,
        }
    return coverage


def load_minutes(client, codes, start, end, *, audit=False):
    """Build a closed-only replay. Diagnostics may also inspect live rows."""
    rows = []
    gaps = []
    stats = {}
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
        received = datetime.fromisoformat(doc["received_at"]).astimezone(SHANGHAI_TZ)
        bars, ref, source, excluded = _minute_rows(doc, code, start, end, received)
        closed = [bar for bar in bars if bar["is_closed"] is True]
        forming = [bar for bar in bars if bar["is_closed"] is False]
        if not closed and not audit:
            raise FeedError(f"{code} 仅有未收盘分钟线，不能回测")
        rows.extend(closed)
        coverage = _minute_coverage(closed, start, end, ref)
        stats[code] = {
            "received_at": doc["received_at"],
            "as_of": ref.isoformat(),
            "clock_source": source,
            "received": len(bars) + excluded,
            "accepted": len(closed),
            "coverage": coverage,
            "forming": len(forming),
            "quarantined": excluded,
            "skipped_unclosed": forming[-1]["time"] if forming else None,
        }
        if audit:
            stats[code]["minute_path"] = _minute_path(doc)
            if start==end:
                labels={bar["time"][11:16] for bar in closed}
                stats[code]["session_labels"]=sorted(labels)
            stats[code]["latest"] = bars[-1]
            stats[code]["last_closed"] = closed[-1]["time"] if closed else None
            stats[code]["forming_times"] = [bar["time"] for bar in forming]
        for day, count in coverage.items():
            if count["missing"]:
                gaps.append(
                    f"{code} {day} · {count['closed']}/{count['expected']} 条，缺 {count['missing']} 条"
                )
    return {
        "csv_text": extract({"data": rows}, codes, start, end) if rows else "",
        "source": "gotdx",
        "gaps": gaps,
        "minute_stats": stats,
    }
