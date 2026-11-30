from nob.arbitrage import (
    breakeven_prices,
    build_arbitrage_report,
    calc_sell,
    learn_fee_presets,
)


def _t(i, market, typ, price, amount, fee, ts):
    return {
        "id": i,
        "market": market,
        "type": typ,
        "price": price,
        "amount": amount,
        "total": price * amount,
        "fee": fee,
        "timestamp": ts,
    }


PRICES = {
    "usdt-rls": {"latest": 3_000_000.0},
    "usdc-rls": {"latest": 3_050_000.0},
    "usdc-usdt": {"latest": 1.0},
}


def test_closed_cycle_profit_prioritizes_buyback_after_close_and_learns_fees():
    trades = [
        _t(1, "USDT-RLS", "buy", 2_900_000.0, 100.0, 0.125, "2026-11-01T09:00:00+00:00"),
        _t(2, "USDC-USDT", "buy", 1.0, 100.0, 0.1, "2026-11-01T10:00:00+00:00"),
        _t(3, "USDC-RLS", "sell", 3_050_000.0, 99.9, 380_000.0, "2026-11-01T10:05:00+00:00"),
        # Actual buyback leg right after close at 3,000,000 (should be preferred over earlier 2,900,000)
        _t(4, "USDT-RLS", "buy", 3_000_000.0, 101.0, 0.12625, "2026-11-01T10:15:00+00:00"),
    ]
    r = build_arbitrage_report(trades, PRICES)
    assert r["summary"]["cycles"] == 1
    assert r["arbitrage_summary"]["cycles"] == 1
    assert not r["open_cycles"]
    c = r["cycles"][0]
    assert c["is_arbitrage"] is True
    assert c["route_type"] == "usdt_to_rls"
    assert c["ref_rate"] == 3_000_000.0
    assert c["ref_rate_source"] == "buyback_trade"
    rls_net = 99.9 * 3_050_000.0 - 380_000.0
    expected = rls_net / 3_000_000.0 * (1 - r["fees"]["usdt_rls"]) - 100.0
    assert abs(c["profit_usdt"] - expected) < 1e-3
    assert r["fees"]["stable_usdt"] == 0.001


def test_rls_to_usdt_uses_nearby_rate_at_start_not_distant_buy():
    trades = [
        # Nearby USDT-RLS sell around cycle start (actual market rate ~2,725,000)
        _t(1, "USDT-RLS", "sell", 2_725_000.0, 50.0, 170_312.5, "2026-10-31T10:00:00+00:00"),
        # Reverse arbitrage: buy DAI with RLS at 2,700,000 -> sell DAI for USDT at 1.001
        _t(2, "DAI-RLS", "buy", 2_700_000.0, 100.0, 0.125, "2026-11-01T08:00:00+00:00"),
        _t(3, "DAI-USDT", "sell", 1.001, 99.875, 0.08, "2026-11-01T10:00:00+00:00"),
        # Distant USDT-RLS buy 7 days later at crashed rate (must NOT distort cycle #2-3)
        _t(4, "USDT-RLS", "buy", 2_600_000.0, 30.0, 0.0375, "2026-11-08T10:00:00+00:00"),
    ]
    r = build_arbitrage_report(trades, PRICES)
    assert r["arbitrage_summary"]["cycles"] == 1
    c = r["cycles"][0]
    assert c["route_type"] == "rls_to_usdt"
    assert c["ref_rate"] == 2_725_000.0
    assert c["ref_rate_source"] == "nearby_trade"
    assert c["profit_usdt"] > 0


def test_long_hold_and_same_quote_rls_excluded_from_arbitrage_only_summary():
    trades = [
        _t(1, "USDT-RLS", "buy", 3_000_000.0, 100.0, 0.125, "2026-11-05T10:00:00+00:00"),
        # 5-day same-quote RLS hold (not arbitrage)
        _t(2, "DAI-RLS", "buy", 2_950_000.0, 100.0, 0.125, "2026-11-01T10:00:00+00:00"),
        _t(3, "DAI-RLS", "sell", 3_050_000.0, 99.875, 380_000.0, "2026-11-06T10:00:00+00:00"),
    ]
    r = build_arbitrage_report(trades, PRICES)
    assert r["summary"]["cycles"] == 1
    assert r["arbitrage_summary"]["cycles"] == 0
    assert r["cycles"][0]["is_arbitrage"] is False
    assert r["cycles"][0]["route_type"] == "rls_only"


def test_open_cycle_breakeven_fee_breakdown_and_unmatched_sell_ignored():
    trades = [
        # Sell with no open position: ignored
        _t(1, "USDC-RLS", "sell", 3_000_000.0, 50.0, 1.0, "2026-10-01T10:00:00+00:00"),
        _t(2, "USDC-USDT", "buy", 1.002, 200.0, 0.2, "2026-11-01T10:00:00+00:00"),
    ]
    r = build_arbitrage_report(trades, PRICES)
    assert r["summary"]["cycles"] == 0
    oc = r["open_cycles"][0]
    assert oc["profit_usdt"] is None
    assert abs(oc["qty_open"] - 199.8) < 1e-6
    assert abs(oc["avg_buy_price_usdt"] - 1.002) < 1e-6
    assert oc["effective_cost_per_coin_usdt"] > oc["avg_buy_price_usdt"]
    assert abs(oc["paid_fees_usdt"] - 0.2004) < 1e-4
    assert oc["breakeven_rls_exit_fees_usdt"] > 0
    assert oc["breakeven_usdt_exit_fees_usdt"] > 0

    # Selling exactly at the break-even RLS price must yield ~0 profit
    be = oc["breakeven_rls_price"]
    f = r["fees"]
    res = calc_sell(
        oc["qty_open"],
        oc["net_spent_usdt"],
        be,
        "rls",
        3_000_000.0,
        f["stable_usdt"],
        f["stable_rls"],
        f["usdt_rls"],
    )
    assert abs(res["profit_usdt"]) < 0.01


def test_breakeven_and_calc_sell_edge_cases():
    be = breakeven_prices(100.0, 100.0, 3_000_000.0, 0.001, 0.00125, 0.001)
    assert abs(be["usdt_price"] - 100.0 / (100.0 * 0.999)) < 1e-5
    assert breakeven_prices(0, 10, 1, 0, 0, 0) == {"usdt_price": None, "rls_price": None}

    # Already recovered investment (spent <= 0) must return 0.0, never negative
    be_recovered = breakeven_prices(50.0, -10.0, 3_000_000.0, 0.001, 0.00125, 0.00125)
    assert be_recovered == {"usdt_price": 0.0, "rls_price": 0.0}

    # Extreme fees >= 100% must never divide by zero
    be_extreme = breakeven_prices(100.0, 100.0, 3_000_000.0, 1.5, 1.0, 2.0)
    assert be_extreme["usdt_price"] is not None and be_extreme["usdt_price"] > 0
    assert be_extreme["rls_price"] is not None and be_extreme["rls_price"] > 0

    r = calc_sell(100.0, 100.0, 1.01, "usdt", 3_000_000.0, 0.001, 0.00125, 0.001)
    assert abs(r["profit_usdt"] - (101.0 * 0.999 - 100.0)) < 1e-3


def test_learn_fee_presets_separates_maker_and_taker():
    trades = [
        _t(1, "USDC-USDT", "buy", 1.0, 100.0, 0.08, "2026-11-01T10:00:00+00:00"),
        _t(2, "USDC-USDT", "buy", 1.0, 100.0, 0.10, "2026-11-01T10:01:00+00:00"),
        _t(3, "USDC-RLS", "sell", 3_000_000.0, 100.0, 375_000.0, "2026-11-01T10:02:00+00:00"),
        _t(4, "USDC-RLS", "sell", 3_000_000.0, 100.0, 525_000.0, "2026-11-01T10:03:00+00:00"),
        _t(5, "USDT-RLS", "buy", 3_000_000.0, 100.0, 0.125, "2026-11-01T10:04:00+00:00"),
        _t(6, "USDT-RLS", "buy", 3_000_000.0, 100.0, 0.175, "2026-11-01T10:05:00+00:00"),
    ]
    presets = learn_fee_presets(trades)
    assert presets["maker"] == {"stable_usdt": 0.0008, "stable_rls": 0.00125, "usdt_rls": 0.00125}
    assert presets["taker"] == {"stable_usdt": 0.001, "stable_rls": 0.00175, "usdt_rls": 0.00175}
