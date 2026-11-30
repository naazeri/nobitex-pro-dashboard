"""Stablecoin arbitrage cycle detection, break-even and sell calculator.

A *cycle* is the life of a stablecoin position (USDC / DAI) from first buy until
remaining balance drops to dust (<= 1 coin). Profit is always expressed in USDT:

    profit = USDT_in + RLS_in / ref_rate * (1 - buyback_fee) - USDT_out - RLS_out / ref_rate

``ref_rate`` is the USDT-RLS rate used to value RLS. For closed ``usdt_to_rls``
cycles it prioritizes the user's own USDT-RLS buyback trade right after the sale,
then any nearby USDT-RLS trade within 72h, then the nearest trade / live market.
For ``rls_to_usdt`` cycles it anchors on the cycle start (when RLS was spent).
Fee rates (and Maker/Taker presets) are learned from the user's recent real trades.
"""

from __future__ import annotations

import datetime
from statistics import median
from typing import Any, Dict, List, Optional, Tuple

from nob.time_utils import iso_to_irst_date_str

STABLES = ("USDC", "DAI")
DUST_QTY = 1.0  # remaining balance <= 1 coin closes a cycle (fee dust)
ARBITRAGE_MAX_DURATION_MIN = 24 * 60.0  # <= 24h cross-market loops count as arbitrage
BUYBACK_LOOKBACK_SEC = 3600.0  # 1h before close
BUYBACK_LOOKAHEAD_SEC = 48 * 3600.0  # 48h after close
NEARBY_RATE_WINDOW_SEC = 72 * 3600.0  # 72h window for same-period market rate

DEFAULT_FEES = {
    "stable_usdt": 0.001,
    "stable_rls": 0.00125,
    "usdt_rls": 0.00125,
}

DEFAULT_MAKER_FEES = {
    "stable_usdt": 0.0008,
    "stable_rls": 0.00125,
    "usdt_rls": 0.00125,
}

DEFAULT_TAKER_FEES = {
    "stable_usdt": 0.001,
    "stable_rls": 0.00175,
    "usdt_rls": 0.00175,
}


def _epoch(ts: Any) -> float:
    try:
        dt = datetime.datetime.fromisoformat(str(ts).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError):
        return 0.0


def _f(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _clamp_fee(rate: float) -> float:
    return min(max(0.0, _f(rate)), 0.9999)


def _sorted(trades: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(trades, key=lambda t: (_epoch(t.get("timestamp")), int(t.get("id") or 0)))


def _collect_fee_buckets(trades: List[Dict[str, Any]], sample: int = 40) -> Dict[str, List[float]]:
    buckets: Dict[str, List[float]] = {"stable_usdt": [], "stable_rls": [], "usdt_rls": []}
    for t in reversed(_sorted(trades)):
        market = str(t.get("market", "")).upper()
        if market == "USDT-RLS":
            key = "usdt_rls"
        elif market.endswith("-USDT") and market.split("-")[0] in STABLES:
            key = "stable_usdt"
        elif market.endswith("-RLS") and market.split("-")[0] in STABLES:
            key = "stable_rls"
        else:
            continue
        if len(buckets[key]) >= sample:
            continue
        # buy fee is charged on the received coin (amount); sell fee on the quote (total)
        base = _f(t.get("amount")) if str(t.get("type", "")).lower() == "buy" else _f(t.get("total"))
        if base > 0 and _f(t.get("fee")) > 0:
            rate = round(_f(t.get("fee")) / base, 6)
            if 0 < rate < 0.01:
                buckets[key].append(rate)
    return buckets


def learn_fee_rates(trades: List[Dict[str, Any]], sample: int = 40) -> Dict[str, float]:
    """Median real fee rates (fraction) from the user's most recent trades."""
    buckets = _collect_fee_buckets(trades, sample=sample)
    return {k: round(median(v), 6) if v else DEFAULT_FEES[k] for k, v in buckets.items()}


def learn_fee_presets(trades: List[Dict[str, Any]], sample: int = 40) -> Dict[str, Dict[str, float]]:
    """Learn Maker (lowest recent tier) and Taker (higher recent tier) fee presets."""
    buckets = _collect_fee_buckets(trades, sample=sample)
    maker: Dict[str, float] = {}
    taker: Dict[str, float] = {}
    for k in ("stable_usdt", "stable_rls", "usdt_rls"):
        vals = sorted(set(buckets[k]))
        if len(vals) >= 2:
            maker[k] = vals[0]
            # Pick the next distinct tier above maker (avoiding ancient higher VIP tiers if present)
            taker[k] = vals[1]
        elif len(vals) == 1:
            maker[k] = vals[0]
            taker[k] = max(vals[0], DEFAULT_TAKER_FEES[k])
        else:
            maker[k] = DEFAULT_MAKER_FEES[k]
            taker[k] = DEFAULT_TAKER_FEES[k]
    return {"maker": maker, "taker": taker}


def _ref_rate_for(
    anchor_ts: float,
    usdt_rls: List[Dict[str, Any]],
    fallback: float,
    prefer_buyback_after: bool = True,
) -> Tuple[float, str]:
    """Select the most accurate USDT-RLS rate for a cycle.

    1. For ``usdt_to_rls`` cycles: prefer the first USDT-RLS *buy* shortly after ``anchor_ts``
       (actual buyback leg), or within 1h before if the user pre-bought / overlapped.
    2. Otherwise: any USDT-RLS trade (buy or sell) within +-72h of ``anchor_ts`` (same-period rate).
    3. Fallback: nearest USDT-RLS trade overall, then current market price.
    """
    valid = [t for t in usdt_rls if _f(t.get("price")) > 0]
    if not valid:
        return fallback, "market"

    if prefer_buyback_after:
        after_buys = [
            t
            for t in valid
            if str(t.get("type", "")).lower() == "buy"
            and 0.0 <= (_epoch(t.get("timestamp")) - anchor_ts) <= BUYBACK_LOOKAHEAD_SEC
        ]
        if after_buys:
            first_after = min(after_buys, key=lambda t: _epoch(t.get("timestamp")) - anchor_ts)
            return _f(first_after.get("price")), "buyback_trade"

        near_buys = [
            t
            for t in valid
            if str(t.get("type", "")).lower() == "buy"
            and -BUYBACK_LOOKBACK_SEC <= (_epoch(t.get("timestamp")) - anchor_ts) <= BUYBACK_LOOKAHEAD_SEC
        ]
        if near_buys:
            nearest_buy = min(near_buys, key=lambda t: abs(_epoch(t.get("timestamp")) - anchor_ts))
            return _f(nearest_buy.get("price")), "buyback_trade"

    nearby_any = [
        t for t in valid if abs(_epoch(t.get("timestamp")) - anchor_ts) <= NEARBY_RATE_WINDOW_SEC
    ]
    if nearby_any:
        best_near = min(nearby_any, key=lambda t: abs(_epoch(t.get("timestamp")) - anchor_ts))
        return _f(best_near.get("price")), "nearby_trade"

    best_any = min(valid, key=lambda t: abs(_epoch(t.get("timestamp")) - anchor_ts))
    return _f(best_any.get("price")), "nearest_trade"


def _new_cycle(coin: str) -> Dict[str, Any]:
    return {
        "coin": coin,
        "qty": 0.0,
        "peak_qty": 0.0,
        "bought_gross_qty": 0.0,
        "bought_net_qty": 0.0,
        "bought_usdt_qty": 0.0,
        "sold_usdt_qty": 0.0,
        "sold_rls_qty": 0.0,
        "usdt_out": 0.0,
        "usdt_in": 0.0,
        "rls_out": 0.0,
        "rls_in": 0.0,
        "buy_fee_usdt": 0.0,
        "buy_fee_rls": 0.0,
        "sell_fee_usdt": 0.0,
        "sell_fee_rls": 0.0,
        "trades": 0,
        "start": None,
        "end": None,
    }


def _apply(cycle: Dict[str, Any], t: Dict[str, Any]) -> None:
    market = str(t.get("market", "")).upper()
    is_usdt = market.endswith("-USDT")
    is_buy = str(t.get("type", "")).lower() == "buy"
    amount, total, fee, price = (
        _f(t.get("amount")),
        _f(t.get("total")),
        _f(t.get("fee")),
        _f(t.get("price")),
    )
    ts = t.get("timestamp")
    if cycle["start"] is None:
        cycle["start"] = ts
    cycle["end"] = ts
    cycle["trades"] += 1

    if is_buy:
        net_bought = max(0.0, amount - fee)
        cycle["qty"] += net_bought
        cycle["bought_gross_qty"] += amount
        cycle["bought_net_qty"] += net_bought
        cycle["peak_qty"] = max(cycle["peak_qty"], cycle["qty"])
        if is_usdt:
            cycle["bought_usdt_qty"] += amount
            cycle["usdt_out"] += total
            cycle["buy_fee_usdt"] += fee * price
        else:
            cycle["rls_out"] += total
            cycle["buy_fee_rls"] += fee * price
        return

    # Sell: only the part covered by the open position counts (rest is pre-history stock).
    covered = min(amount, cycle["qty"])
    share = covered / amount if amount > 0 else 0.0
    cycle["qty"] -= covered
    if is_usdt:
        cycle["sold_usdt_qty"] += covered
        cycle["usdt_in"] += (total - fee) * share
        cycle["sell_fee_usdt"] += fee * share
    else:
        cycle["sold_rls_qty"] += covered
        cycle["rls_in"] += (total - fee) * share
        cycle["sell_fee_rls"] += fee * share


def _classify_route(cycle: Dict[str, Any], is_open: bool = False) -> str:
    has_usdt_out = cycle["usdt_out"] > 1e-6
    has_rls_out = cycle["rls_out"] > 1e-3
    has_usdt_in = cycle["usdt_in"] > 1e-6
    has_rls_in = cycle["rls_in"] > 1e-3
    if is_open:
        if has_usdt_out and not has_rls_out:
            return "open_usdt"
        if has_rls_out and not has_usdt_out:
            return "open_rls"
        return "mixed"
    if has_usdt_out and has_rls_in and not has_rls_out and not has_usdt_in:
        return "usdt_to_rls"
    if has_rls_out and has_usdt_in and not has_usdt_out and not has_rls_in:
        return "rls_to_usdt"
    if has_usdt_out and has_usdt_in and not has_rls_out and not has_rls_in:
        return "usdt_only"
    if has_rls_out and has_rls_in and not has_usdt_out and not has_usdt_in:
        return "rls_only"
    # Strictly dominant cross-market route when minor residual legs exist
    if (
        has_usdt_out
        and has_rls_in
        and cycle["usdt_out"] > 2.0 * cycle["usdt_in"]
        and cycle["rls_in"] > 2.0 * cycle["rls_out"]
    ):
        return "usdt_to_rls"
    if (
        has_rls_out
        and has_usdt_in
        and cycle["rls_out"] > 2.0 * cycle["rls_in"]
        and cycle["usdt_in"] > 2.0 * cycle["usdt_out"]
    ):
        return "rls_to_usdt"
    return "mixed"


def _finish(
    cycle: Dict[str, Any],
    ref_rate: float,
    ref_rate_source: str,
    buyback_fee: float,
    is_open: bool,
) -> Dict[str, Any]:
    ref = ref_rate if ref_rate > 0 else 0.0
    bf = _clamp_fee(buyback_fee)
    route_type = _classify_route(cycle, is_open=is_open)

    # Buyback fee applies when RLS proceeds are converted back to USDT (not for rls_only holds).
    apply_buyback = (cycle["rls_in"] > 0) and (route_type != "rls_only")
    effective_bf = bf if apply_buyback else 0.0

    rls_back_usdt = (cycle["rls_in"] / ref) * (1 - effective_bf) if ref else 0.0
    rls_out_usdt = cycle["rls_out"] / ref if ref else 0.0
    buyback_fee_usdt = (cycle["rls_in"] / ref) * effective_bf if ref else 0.0

    buy_fees_usdt = cycle["buy_fee_usdt"] + (cycle["buy_fee_rls"] / ref if ref else 0.0)
    sell_fees_usdt = cycle["sell_fee_usdt"] + (cycle["sell_fee_rls"] / ref if ref else 0.0)
    paid_fees_usdt = buy_fees_usdt + sell_fees_usdt
    fees_usdt = paid_fees_usdt + buyback_fee_usdt

    invested = cycle["usdt_out"] + rls_out_usdt
    recovered = cycle["usdt_in"] + rls_back_usdt
    profit = recovered - invested

    start_ep, end_ep = _epoch(cycle["start"]), _epoch(cycle["end"])
    duration_min = round(max(0.0, end_ep - start_ep) / 60.0, 1)
    is_arbitrage = (
        route_type in ("usdt_to_rls", "rls_to_usdt")
        and duration_min <= ARBITRAGE_MAX_DURATION_MIN
    )

    avg_buy_usdt = (
        round(cycle["usdt_out"] / cycle["bought_usdt_qty"], 6)
        if cycle["bought_usdt_qty"] > 0
        else None
    )
    avg_sell_rls = (
        round((cycle["rls_in"] + cycle["sell_fee_rls"]) / cycle["sold_rls_qty"], 2)
        if cycle["sold_rls_qty"] > 0
        else None
    )
    avg_sell_usdt = (
        round((cycle["usdt_in"] + cycle["sell_fee_usdt"]) / cycle["sold_usdt_qty"], 6)
        if cycle["sold_usdt_qty"] > 0
        else None
    )
    qty_open = round(max(0.0, cycle["qty"]), 6)
    net_spent = round(invested - recovered, 4)
    effective_cost = round(net_spent / qty_open, 6) if (is_open and qty_open > 0) else None
    date_ref = cycle["start"] if is_open else cycle["end"]

    return {
        "coin": cycle["coin"],
        "status": "open" if is_open else "closed",
        "route_type": route_type,
        "is_arbitrage": is_arbitrage,
        "start": cycle["start"],
        "end": cycle["end"],
        "date_irst": iso_to_irst_date_str(date_ref) if date_ref else "",
        "duration_minutes": duration_min,
        "trades": cycle["trades"],
        "volume_usdt": round(invested, 4),
        "qty_open": qty_open,
        "usdt_out": round(cycle["usdt_out"], 4),
        "usdt_in": round(cycle["usdt_in"], 4),
        "rls_in": round(cycle["rls_in"], 2),
        "rls_out": round(cycle["rls_out"], 2),
        "avg_buy_price_usdt": avg_buy_usdt,
        "avg_sell_price_rls": avg_sell_rls,
        "avg_sell_price_usdt": avg_sell_usdt,
        "effective_cost_per_coin_usdt": effective_cost,
        "ref_rate": ref,
        "ref_rate_source": ref_rate_source,
        "buy_fees_usdt": round(buy_fees_usdt, 4),
        "sell_fees_usdt": round(sell_fees_usdt, 4),
        "buyback_fee_usdt": round(buyback_fee_usdt, 4),
        "paid_fees_usdt": round(paid_fees_usdt, 4),
        "fees_usdt": round(fees_usdt, 4),
        "profit_usdt": None if is_open else round(profit, 4),
        "profit_pct": (
            None
            if is_open
            else (round(profit / invested * 100.0, 4) if invested > 0 else 0.0)
        ),
        # money still to be recovered (open cycles): <= 0 means already in profit
        "net_spent_usdt": net_spent,
    }


def _summarize_cycles(cycles: List[Dict[str, Any]]) -> Dict[str, Any]:
    wins = [c for c in cycles if (c.get("profit_usdt") or 0.0) > 0]
    total_profit = sum((c.get("profit_usdt") or 0.0) for c in cycles)
    return {
        "cycles": len(cycles),
        "wins": len(wins),
        "win_rate": round(len(wins) / len(cycles) * 100.0, 2) if cycles else 0.0,
        "total_profit_usdt": round(total_profit, 4),
        "avg_profit_usdt": round(total_profit / len(cycles), 4) if cycles else 0.0,
        "best_usdt": round(max(((c.get("profit_usdt") or 0.0) for c in cycles), default=0.0), 4),
        "worst_usdt": round(min(((c.get("profit_usdt") or 0.0) for c in cycles), default=0.0), 4),
        "total_fees_usdt": round(sum((c.get("fees_usdt") or 0.0) for c in cycles), 4),
        "total_volume_usdt": round(sum((c.get("volume_usdt") or 0.0) for c in cycles), 4),
    }


def build_arbitrage_report(
    trades: List[Dict[str, Any]],
    prices: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Build cycles, summary, learned fee rates/presets and break-even for any open cycle."""
    prices = prices or {}

    def latest(market: str) -> float:
        return _f((prices.get(market.lower()) or {}).get("latest"))

    fees = learn_fee_rates(trades)
    fee_presets = learn_fee_presets(trades)
    ordered = _sorted(trades)
    usdt_rls_trades = [t for t in ordered if str(t.get("market", "")).upper() == "USDT-RLS"]
    market_ref = latest("usdt-rls")

    cycles: List[Dict[str, Any]] = []
    open_cycles: List[Dict[str, Any]] = []

    for coin in STABLES:
        wanted = {f"{coin}-USDT", f"{coin}-RLS"}
        cycle = _new_cycle(coin)
        for t in ordered:
            if str(t.get("market", "")).upper() not in wanted:
                continue
            is_buy = str(t.get("type", "")).lower() == "buy"
            if cycle["qty"] <= 0 and not is_buy:
                continue  # sell with no open position: ignored
            _apply(cycle, t)
            if cycle["trades"] and cycle["qty"] <= DUST_QTY and not is_buy:
                route_type = _classify_route(cycle)
                if route_type == "rls_to_usdt":
                    anchor = _epoch(cycle["start"])
                    ref, src = _ref_rate_for(anchor, usdt_rls_trades, market_ref, prefer_buyback_after=False)
                else:
                    anchor = _epoch(cycle["end"])
                    ref, src = _ref_rate_for(anchor, usdt_rls_trades, market_ref, prefer_buyback_after=True)
                cycles.append(_finish(cycle, ref, src, fees["usdt_rls"], is_open=False))
                cycle = _new_cycle(coin)
        if cycle["trades"] and cycle["qty"] > DUST_QTY:
            cur = _finish(cycle, market_ref, "market", fees["usdt_rls"], is_open=True)
            cur.update(_open_cycle_projection(cur, coin, fees, latest, market_ref))
            open_cycles.append(cur)

    cycles.sort(key=lambda c: _epoch(c["end"]), reverse=True)
    arb_cycles = [c for c in cycles if c["is_arbitrage"]]

    by_coin: Dict[str, Dict[str, Any]] = {}
    for c in cycles:
        b = by_coin.setdefault(c["coin"], {"cycles": 0, "profit_usdt": 0.0, "fees_usdt": 0.0})
        b["cycles"] += 1
        b["profit_usdt"] = round(b["profit_usdt"] + (c["profit_usdt"] or 0.0), 4)
        b["fees_usdt"] = round(b["fees_usdt"] + (c["fees_usdt"] or 0.0), 4)

    return {
        "summary": _summarize_cycles(cycles),
        "arbitrage_summary": _summarize_cycles(arb_cycles),
        "by_coin": by_coin,
        "cycles": cycles,
        "open_cycles": open_cycles,
        "fees": fees,
        "fee_presets": fee_presets,
        "market": {
            "usdt_rls": market_ref,
            **{f"{c.lower()}_usdt": latest(f"{c}-usdt") for c in STABLES},
            **{f"{c.lower()}_rls": latest(f"{c}-rls") for c in STABLES},
        },
    }


def _open_cycle_projection(
    cur: Dict[str, Any],
    coin: str,
    fees: Dict[str, float],
    latest,
    market_ref: float,
) -> Dict[str, Any]:
    """Break-even prices, exit fee breakdown, and 'sell now' projection for an open cycle."""
    qty = cur["qty_open"]
    spent = cur["net_spent_usdt"]
    f_usdt, f_rls, f_buy = fees["stable_usdt"], fees["stable_rls"], fees["usdt_rls"]
    be = breakeven_prices(qty, spent, market_ref, f_usdt, f_rls, f_buy)
    rls_price = latest(f"{coin}-rls")
    usdt_price = latest(f"{coin}-usdt")

    be_rls_exit_fees = None
    if be["rls_price"] is not None and be["rls_price"] > 0 and market_ref > 0:
        be_rls_exit_fees = calc_sell(
            qty, spent, be["rls_price"], "rls", market_ref, f_usdt, f_rls, f_buy
        )["fees_usdt"]

    be_usdt_exit_fees = None
    if be["usdt_price"] is not None and be["usdt_price"] > 0:
        be_usdt_exit_fees = calc_sell(
            qty, spent, be["usdt_price"], "usdt", market_ref, f_usdt, f_rls, f_buy
        )["fees_usdt"]

    now_rls = None
    if rls_price and market_ref:
        now_rls = calc_sell(qty, spent, rls_price, "rls", market_ref, f_usdt, f_rls, f_buy)
    now_usdt = (
        calc_sell(qty, spent, usdt_price, "usdt", market_ref, f_usdt, f_rls, f_buy)
        if usdt_price
        else None
    )
    return {
        "breakeven_usdt_price": be["usdt_price"],
        "breakeven_rls_price": be["rls_price"],
        "breakeven_rls_exit_fees_usdt": be_rls_exit_fees,
        "breakeven_usdt_exit_fees_usdt": be_usdt_exit_fees,
        "current_rls_price": rls_price,
        "current_usdt_price": usdt_price,
        "sell_now_rls": now_rls,
        "sell_now_usdt": now_usdt,
    }


def breakeven_prices(
    qty: float,
    spent_usdt: float,
    usdt_rls_rate: float,
    fee_stable_usdt: float,
    fee_stable_rls: float,
    fee_usdt_rls_buy: float,
) -> Dict[str, Optional[float]]:
    """Sell price (per coin) at which a position with ``spent_usdt`` still unrecovered breaks even."""
    if qty <= 0:
        return {"usdt_price": None, "rls_price": None}
    if spent_usdt <= 0:
        return {"usdt_price": 0.0, "rls_price": 0.0 if usdt_rls_rate > 0 else None}

    f_su = _clamp_fee(fee_stable_usdt)
    f_sr = _clamp_fee(fee_stable_rls)
    f_buy = _clamp_fee(fee_usdt_rls_buy)

    usdt_price = spent_usdt / (qty * (1.0 - f_su))
    rls_price = None
    if usdt_rls_rate > 0:
        rls_needed = spent_usdt * usdt_rls_rate / (1.0 - f_buy)
        rls_price = rls_needed / (qty * (1.0 - f_sr))
    return {
        "usdt_price": round(usdt_price, 6),
        "rls_price": round(rls_price, 2) if rls_price is not None else None,
    }


def calc_sell(
    qty: float,
    spent_usdt: float,
    sell_price: float,
    route: str,
    usdt_rls_rate: float,
    fee_stable_usdt: float,
    fee_stable_rls: float,
    fee_usdt_rls_buy: float,
) -> Dict[str, float]:
    """Profit in USDT of selling ``qty`` coins at ``sell_price`` given ``spent_usdt`` cost basis.

    ``route='rls'``: sell for RLS (price in RLS) then buy USDT back at ``usdt_rls_rate``.
    ``route='usdt'``: sell directly for USDT (price in USDT).
    """
    f_su = _clamp_fee(fee_stable_usdt)
    f_sr = _clamp_fee(fee_stable_rls)
    f_buy = _clamp_fee(fee_usdt_rls_buy)

    gross_quote = max(0.0, _f(qty)) * max(0.0, _f(sell_price))
    if route == "rls":
        sell_fee_quote = gross_quote * f_sr
        rls_net = gross_quote - sell_fee_quote
        usdt_gross = rls_net / usdt_rls_rate if usdt_rls_rate > 0 else 0.0
        buyback_fee = usdt_gross * f_buy
        usdt_back = usdt_gross - buyback_fee
        fees_usdt = (sell_fee_quote / usdt_rls_rate if usdt_rls_rate > 0 else 0.0) + buyback_fee
    else:
        sell_fee_quote = gross_quote * f_su
        usdt_back = gross_quote - sell_fee_quote
        fees_usdt = sell_fee_quote
    profit = usdt_back - spent_usdt
    return {
        "usdt_back": round(usdt_back, 4),
        "fees_usdt": round(fees_usdt, 4),
        "profit_usdt": round(profit, 4),
        "profit_pct": round(profit / spent_usdt * 100.0, 4) if spent_usdt > 0 else 0.0,
    }
