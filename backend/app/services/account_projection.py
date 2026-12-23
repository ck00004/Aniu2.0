"""将妙想账户、持仓和委托载荷转换为账户视图。缓存和远程请求由调用方管理。"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from app.services.service_values import SHANGHAI_TZ, _coalesce, _parse_float
from app.services.trading_calendar_service import trading_calendar_service
from skills.mx_core.order_schema import (
    get_order_quantities,
    get_order_side,
    order_terminal_status,
)


def _normalize_percent(value: float | None) -> float | None:
    if value is None:
        return None
    return value / 100.0


def _scaled_decimal(value: Any, decimal_places: Any) -> float | None:
    numeric = _parse_float(value)
    if numeric is None:
        return None

    decimals = _parse_float(decimal_places)
    scale = int(decimals) if decimals is not None else 0
    if scale <= 0:
        return numeric
    return numeric / (10**scale)


def _market_suffix(value: Any) -> str:
    mapping = {
        0: "SZ",
        1: "SH",
    }
    numeric = _parse_float(value)
    if numeric is None:
        return ""
    return mapping.get(int(numeric), "")


def _format_open_date(value: Any) -> str | None:
    text = str(value or "").strip()
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    return text or None


def _format_timestamp(value: Any) -> str | None:
    numeric = _parse_float(value)
    if numeric is None:
        return None
    if numeric > 10_000_000_000:
        numeric = numeric / 1000
    try:
        return datetime.fromtimestamp(numeric, tz=SHANGHAI_TZ).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
    except (OverflowError, OSError, ValueError):
        return None


def _order_status_text(
    value: Any,
    *,
    filled_quantity: Any = None,
    order_quantity: Any = None,
    db_status: Any = None,
) -> str:
    text = str(value if value is not None else "").strip()
    if not text and db_status is not None:
        text = str(db_status).strip()
    if (
        text in {str(i) for i in range(1, 11)}
        and order_quantity is not None
        and filled_quantity is not None
    ):
        state = order_terminal_status(
            dict(orderStatus=text, orderCount=order_quantity, dealCount=filled_quantity)
        )
        if state == "partially_filled" and text == "5":
            return "部分成交待撤"
        if state != "submitted":
            return {
                "filled": "已成交",
                "partially_filled": "部分成交",
                "canceled_partial": "部分成交后撤单",
                "failed": "废单",
                "canceled": "已撤单",
            }.get(state, "待核对")
    mapping = {
        "0": "未知",
        "1": "未报",
        "2": "已报",
        "3": "部分成交",
        "4": "已成交",
        "5": "部分成交待撤",
        "6": "已报待撤",
        "7": "部分成交后撤单",
        "8": "已撤单",
        "9": "废单",
        "10": "撤单失败",
        "100": "处理中",
        "200": "已完成",
        "206": "已撤单",
    }
    return mapping.get(text, text or "未知")


def empty_account_overview(errors: list[str] | None = None) -> dict[str, Any]:
    return {
        "open_date": None,
        "operating_days": None,
        "initial_capital": None,
        "total_assets": None,
        "total_market_value": None,
        "cash_balance": None,
        "total_position_ratio": None,
        "holding_profit": None,
        "total_return_ratio": None,
        "nav": None,
        "daily_profit": None,
        "daily_return_ratio": None,
        "positions": [],
        "orders": [],
        "trade_summaries": [],
        "errors": errors or [],
    }


def with_account_raw(
    overview: dict[str, Any],
    *,
    include_raw: bool,
    balance_result: dict[str, Any] | None,
    positions_result: dict[str, Any] | None,
    orders_result: dict[str, Any] | None,
) -> dict[str, Any]:
    if include_raw:
        overview["raw_balance"] = balance_result
        overview["raw_positions"] = positions_result
        overview["raw_orders"] = orders_result
    return overview


def build_account_response(
    today: date,
    *,
    balance_result: dict[str, Any] | None,
    positions_result: dict[str, Any] | None,
    orders_result: dict[str, Any] | None,
    errors: list[str],
    include_raw: bool,
) -> dict[str, Any]:
    if balance_result is None and positions_result is None and orders_result is None:
        return with_account_raw(
            empty_account_overview(errors),
            include_raw=include_raw,
            balance_result=balance_result,
            positions_result=positions_result,
            orders_result=orders_result,
        )

    overview = build_account_overview(today, balance_result, positions_result)
    normalized_orders = build_orders_overview(orders_result)
    overview["orders"] = normalized_orders
    overview["trade_summaries"] = build_trade_summaries(
        normalized_orders,
        overview.get("positions") or [],
    )
    overview["errors"] = errors
    return with_account_raw(
        overview,
        include_raw=include_raw,
        balance_result=balance_result,
        positions_result=positions_result,
        orders_result=orders_result,
    )


def build_orders_overview(
    orders_payload: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    orders_source = (
        orders_payload.get("data") if isinstance(orders_payload, dict) else {}
    )
    if isinstance(orders_source, dict):
        rows = (
            orders_source.get("rows")
            or orders_source.get("list")
            or orders_source.get("orderList")
            or orders_source.get("orders")
            or []
        )
    else:
        rows = orders_source or []

    normalized_orders: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue

        side = (get_order_side(row) or "unknown").lower()

        status_raw = str(
            row.get("orderStatus")
            or row.get("status")
            or row.get("dbStatus")
            or "unknown"
        ).strip()

        raw_symbol = str(
            row.get("stockCode") or row.get("secCode") or row.get("code") or ""
        ).strip()
        market_code = row.get("secMkt")
        if market_code is None:
            market_code = row.get("market")
        suffix = _market_suffix(market_code)
        symbol = f"{raw_symbol}.{suffix}" if raw_symbol and suffix else raw_symbol

        quantities = row
        if "filledQuantity" in row and not any(
            k in row for k in ("dealCount", "tradeCount", "filledCount", "filledQty")
        ):
            quantities = {**row, "filledCount": row["filledQuantity"]}
        order_quantity, filled_quantity = get_order_quantities(quantities)

        normalized_orders.append(
            {
                "order_id": str(
                    row.get("orderID")
                    or row.get("orderId")
                    or row.get("order_id")
                    or row.get("entrustNo")
                    or row.get("id")
                    or "--"
                ),
                "order_time": _format_timestamp(
                    row.get("orderTime") or row.get("entrustTime") or row.get("time")
                ),
                "name": str(
                    row.get("stockName")
                    or row.get("secName")
                    or row.get("name")
                    or "--"
                ).strip(),
                "symbol": symbol,
                "side": side,
                "side_text": {"sell": "卖出", "buy": "买入"}.get(side, "待核对"),
                "status": status_raw.lower(),
                "status_text": _order_status_text(
                    status_raw,
                    filled_quantity=filled_quantity,
                    order_quantity=order_quantity,
                    db_status=row.get("dbStatus"),
                ),
                "order_price": _scaled_decimal(
                    row.get("orderPrice") or row.get("price"),
                    row.get("priceDec") or row.get("orderPriceDec"),
                ),
                "order_quantity": order_quantity,
                "filled_price": _scaled_decimal(
                    row.get("dealPrice")
                    or row.get("tradePrice")
                    or row.get("filledPrice"),
                    row.get("priceDec") or row.get("dealPriceDec"),
                ),
                "filled_quantity": filled_quantity,
            }
        )

    return normalized_orders


def build_trade_summaries(
    orders: list[dict[str, Any]],
    positions: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    active_symbols = {
        str(position.get("symbol") or "").strip()
        for position in positions
        if isinstance(position, dict)
        and str(position.get("symbol") or "").strip()
        and int(_parse_float(position.get("volume")) or 0) > 0
    }

    grouped_orders: dict[str, list[dict[str, Any]]] = {}
    for order in orders:
        if not isinstance(order, dict):
            continue
        symbol = str(order.get("symbol") or "").strip()
        if not symbol or order.get("side") not in ("buy", "sell"):
            continue
        grouped_orders.setdefault(symbol, []).append(order)

    summaries: list[dict[str, Any]] = []
    for symbol, symbol_orders in grouped_orders.items():
        buy_lots: list[dict[str, Any]] = []
        matched_quantity = 0
        matched_buy_amount = 0.0
        matched_sell_amount = 0.0
        first_buy_time: str | None = None
        last_exit_time: str | None = None
        name = "--"

        sorted_orders = sorted(
            symbol_orders,
            key=lambda item: (
                str(item.get("order_time") or ""),
                str(item.get("order_id") or ""),
            ),
        )

        for order in sorted_orders:
            filled_quantity = int(_parse_float(order.get("filled_quantity")) or 0)
            if filled_quantity <= 0:
                continue

            filled_price = _parse_float(order.get("filled_price"))
            if filled_price is None or filled_price <= 0:
                filled_price = _parse_float(order.get("order_price"))
            if filled_price is None or filled_price <= 0:
                continue

            order_name = str(order.get("name") or "").strip()
            if order_name:
                name = order_name

            if str(order.get("side") or "") == "buy":
                order_time = str(order.get("order_time") or "").strip() or None
                if first_buy_time is None and order_time:
                    first_buy_time = order_time
                buy_lots.append(
                    {
                        "quantity": filled_quantity,
                        "price": filled_price,
                        "order_time": order_time,
                    }
                )
                continue

            remaining_sell = filled_quantity
            while remaining_sell > 0 and buy_lots:
                lot = buy_lots[0]
                lot_quantity = int(lot.get("quantity") or 0)
                lot_price = _parse_float(lot.get("price")) or 0.0
                if lot_quantity <= 0 or lot_price <= 0:
                    buy_lots.pop(0)
                    continue

                matched = min(remaining_sell, lot_quantity)
                matched_quantity += matched
                matched_buy_amount += lot_price * matched
                matched_sell_amount += filled_price * matched
                remaining_sell -= matched
                lot["quantity"] = lot_quantity - matched
                last_exit_time = (
                    str(order.get("order_time") or "").strip() or last_exit_time
                )

                if int(lot.get("quantity") or 0) <= 0:
                    buy_lots.pop(0)

        if matched_quantity <= 0:
            continue
        if symbol in active_symbols:
            continue
        if any(int(lot.get("quantity") or 0) > 0 for lot in buy_lots):
            continue
        if matched_buy_amount <= 0:
            continue

        profit = matched_sell_amount - matched_buy_amount
        summaries.append(
            {
                "name": name or symbol,
                "symbol": symbol,
                "volume": matched_quantity,
                "buy_amount": matched_buy_amount,
                "sell_amount": matched_sell_amount,
                "buy_price": matched_buy_amount / matched_quantity,
                "sell_price": matched_sell_amount / matched_quantity,
                "profit": profit,
                "profit_ratio": profit / matched_buy_amount,
                "opened_at": first_buy_time,
                "closed_at": last_exit_time,
            }
        )

    summaries.sort(
        key=lambda item: str(item.get("closed_at") or ""),
        reverse=True,
    )
    return summaries


def build_account_overview(
    today: date,
    balance_payload: dict[str, Any] | None,
    positions_payload: dict[str, Any] | None,
) -> dict[str, Any]:
    balance = balance_payload.get("data") if isinstance(balance_payload, dict) else {}
    positions_source = (
        positions_payload.get("data") if isinstance(positions_payload, dict) else []
    )
    if isinstance(positions_source, dict):
        rows = (
            positions_source.get("data")
            or positions_source.get("rows")
            or positions_source.get("list")
            or positions_source.get("posList")
            or []
        )
    else:
        rows = positions_source or []

    total_assets = None
    total_market_value = None
    holding_profit = None
    daily_profit = None
    daily_profit_trade_date = None
    open_date = None
    operating_days = None
    initial_capital = None
    cash_balance = None
    total_position_ratio = None
    nav = None
    if isinstance(balance, dict):
        open_date = _format_open_date(balance.get("openDate"))
        operating_days = int(_parse_float(balance.get("oprDays")) or 0) or None
        initial_capital = _parse_float(balance.get("initMoney"))
        total_assets = _parse_float(
            balance.get("totalAsset")
            or balance.get("totalAssets")
            or balance.get("asset")
            or balance.get("totalMoney")
            or (
                (balance.get("result") or {}).get("totalAssets")
                if isinstance(balance.get("result"), dict)
                else None
            )
        )
        total_market_value = _parse_float(
            balance.get("marketValue")
            or balance.get("stockMarketValue")
            or balance.get("positionValue")
            or balance.get("totalPosValue")
        )
        cash_balance = _parse_float(
            balance.get("balanceActual")
            or balance.get("availBalance")
            or balance.get("cashBalance")
        )
        total_position_ratio = _normalize_percent(
            _parse_float(balance.get("totalPosPct"))
        )
        holding_profit = _parse_float(
            balance.get("holdingProfit")
            or balance.get("positionProfit")
            or balance.get("floatProfit")
            or balance.get("totalProfit")
        )
        nav = _parse_float(balance.get("nav"))
        daily_profit = _parse_float(
            balance.get("todayProfit")
            or balance.get("dailyProfit")
            or balance.get("profitToday")
        )
        raw_trade_date = (
            balance.get("tradeDate")
            or balance.get("tradingDate")
            or balance.get("date")
            or balance.get("profitDate")
        )
        if raw_trade_date:
            text = str(raw_trade_date).strip()
            if len(text) == 8 and text.isdigit():
                daily_profit_trade_date = f"{text[:4]}-{text[4:6]}-{text[6:8]}"
            elif len(text) >= 10:
                daily_profit_trade_date = text[:10]

    if holding_profit is None and isinstance(positions_source, dict):
        holding_profit = _parse_float(positions_source.get("totalProfit"))

    if daily_profit is None:
        daily_profit = sum(
            _parse_float(row.get("dayProfit")) or 0.0
            for row in rows
            if isinstance(row, dict)
        )

    total_return_ratio = None
    if nav is not None:
        total_return_ratio = nav - 1
    elif total_assets is not None and initial_capital not in (None, 0):
        total_return_ratio = total_assets / initial_capital - 1

    daily_return_ratio = None
    if daily_profit is not None and total_assets is not None:
        previous_assets = total_assets - daily_profit
        if previous_assets > 0:
            daily_return_ratio = daily_profit / previous_assets

    if daily_profit_trade_date is None:
        if trading_calendar_service.is_trading_day(today):
            daily_profit_trade_date = today.isoformat()
        else:
            probe = today - timedelta(days=1)
            for _ in range(30):
                if trading_calendar_service.is_trading_day(probe):
                    break
                probe -= timedelta(days=1)
            daily_profit_trade_date = probe.isoformat()

    normalized_positions: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        amount = (
            _parse_float(
                row.get("marketValue")
                or row.get("market_amount")
                or row.get("amount")
                or row.get("positionValue")
                or row.get("value")
            )
            or 0.0
        )
        profit_value = _parse_float(
            row.get("profitRatio")
            or row.get("profit_rate")
            or row.get("yieldRate")
            or row.get("profitPercent")
            or row.get("profitPct")
        )
        profit_ratio = _normalize_percent(profit_value)
        day_profit_ratio = _normalize_percent(_parse_float(row.get("dayProfitPct")))
        position_ratio = None
        if total_assets and total_assets > 0:
            position_ratio = max(0.0, min(1.0, amount / total_assets))
        if position_ratio is None:
            position_ratio = _normalize_percent(_parse_float(row.get("posPct")))

        raw_symbol = str(
            row.get("stockCode")
            or row.get("code")
            or row.get("SECURITY_CODE")
            or row.get("secCode")
            or ""
        ).strip()
        market_code = row.get("secMkt")
        if market_code is None:
            market_code = row.get("market")
        suffix = _market_suffix(market_code)
        symbol = f"{raw_symbol}.{suffix}" if raw_symbol and suffix else raw_symbol

        normalized_positions.append(
            {
                "name": str(
                    row.get("stockName")
                    or row.get("name")
                    or row.get("SECURITY_SHORT_NAME")
                    or row.get("secName")
                    or ""
                ).strip(),
                "symbol": symbol,
                "amount": amount,
                "volume": int(_parse_float(row.get("count")) or 0),
                "available_volume": int(_parse_float(row.get("availCount")) or 0),
                "day_profit": _parse_float(row.get("dayProfit")),
                "day_profit_ratio": day_profit_ratio,
                "profit": _parse_float(row.get("profit")),
                "profit_ratio": profit_ratio,
                "profit_text": format_profit_text(profit_ratio),
                "current_price": _scaled_decimal(
                    _coalesce(row.get("price"), row.get("currentPrice")),
                    _coalesce(row.get("priceDec"), row.get("priceDecimal")),
                ),
                "cost_price": _scaled_decimal(
                    _coalesce(row.get("costPrice"), row.get("cost_price")),
                    _coalesce(row.get("costPriceDec"), row.get("costPriceDecimal")),
                ),
                "position_ratio": position_ratio,
            }
        )

    normalized_positions.sort(key=lambda item: item["amount"], reverse=True)
    return {
        "open_date": open_date,
        "daily_profit_trade_date": daily_profit_trade_date,
        "operating_days": operating_days,
        "initial_capital": initial_capital,
        "total_assets": total_assets,
        "total_market_value": total_market_value,
        "cash_balance": cash_balance,
        "total_position_ratio": total_position_ratio,
        "holding_profit": holding_profit
        if holding_profit is not None
        else _parse_float((positions_payload or {}).get("data", {}).get("totalProfit"))
        if isinstance((positions_payload or {}).get("data"), dict)
        else None,
        "daily_profit": daily_profit,
        "total_return_ratio": total_return_ratio,
        "nav": nav,
        "daily_return_ratio": daily_return_ratio,
        "positions": normalized_positions,
        "trade_summaries": [],
    }


def format_profit_text(profit_ratio: float | None) -> str:
    if profit_ratio is None:
        return "--"
    return f"{profit_ratio * 100:.2f}%"
