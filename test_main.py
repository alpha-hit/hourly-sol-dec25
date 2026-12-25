"""Synthetic harness checks for Tidegauge (no network, deterministic)."""
import math, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from main import Tidegauge

SYMS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
SCALE = 6
CAPITAL = 10_000 * 10 ** SCALE


def run_tape(drifts, bars=72):
    """Feed hourly bars with per-symbol drift; apply fills at close,
    15 bps/side cost, 1-bar latency ignored for simplicity of shape."""
    bot = Tidegauge()
    bot.on_hello({"type": "hello",
                  "capital": {"quote_scale": SCALE},
                  "symbols": [{"symbol": s, "price_scale": SCALE, "qty_scale": SCALE}
                              for s in SYMS]})
    prices = {s: 100.0 for s in SYMS}
    cash = float(CAPITAL)
    qty = {s: 0.0 for s in SYMS}          # in whole units
    trades = 0
    max_weight = 0.0
    for seq in range(bars):
        for s in SYMS:
            prices[s] *= math.exp(drifts[s] + 0.004 * math.sin(seq / 3.0 + len(s)))
        equity = cash + sum(qty[s] * prices[s] * 10 ** SCALE for s in SYMS)
        msg = {"type": "batch", "seq": seq,
               "bars": [{"symbol": s, "c": str(int(prices[s] * 10 ** SCALE))} for s in SYMS],
               "account": {"equity_quote_units": str(int(equity)),
                           "cash_quote_units": str(int(cash)),
                           "positions": [{"symbol": s, "qty": str(int(qty[s] * 10 ** SCALE))}
                                         for s in SYMS if qty[s] > 0]}}
        reply = bot.on_batch(msg)
        assert reply["type"] == "reply" and reply["seq"] == seq
        assert len(reply["orders"]) <= 16
        for order in reply["orders"]:
            trades += 1
            sym = order["symbol"]
            if order["side"] == "buy":
                notional = int(order["notional_quote_units"])
                spend = min(notional, cash)
                qty[sym] += spend * 0.9985 / (prices[sym] * 10 ** SCALE)
                cash -= spend
            else:
                sell_units = int(order["qty"]) / 10 ** SCALE
                sell_units = min(sell_units, qty[sym])
                qty[sym] -= sell_units
                cash += sell_units * prices[sym] * 10 ** SCALE * 0.9985
        equity = cash + sum(qty[s] * prices[s] * 10 ** SCALE for s in SYMS)
        for s in SYMS:
            if equity > 0:
                max_weight = max(max_weight, qty[s] * prices[s] * 10 ** SCALE / equity)
    equity = cash + sum(qty[s] * prices[s] * 10 ** SCALE for s in SYMS)
    # Equal-weight buy-and-hold on the same tape (prices started at 100).
    basket = sum(prices[s] / 100.0 for s in SYMS) / len(SYMS)
    return equity / CAPITAL - 1.0, basket - 1.0, trades, max_weight


def test_uptrend_beats_or_tracks_basket():
    drifts = {s: 0.001 + 0.0006 * i for i, s in enumerate(SYMS)}
    ret, basket, trades, mw = run_tape(drifts)
    assert trades >= 8, trades
    assert mw <= 0.26, mw
    assert ret > basket - 0.02, (ret, basket)
    print("uptrend", round(ret, 4), "basket", round(basket, 4), "trades", trades)


def test_crash_loses_less_than_basket():
    drifts = {s: -0.004 - 0.0005 * i for i, s in enumerate(SYMS)}
    ret, basket, trades, mw = run_tape(drifts)
    assert trades >= 8, trades
    assert ret > basket, (ret, basket)
    print("crash", round(ret, 4), "basket", round(basket, 4), "trades", trades)


def test_flat_stays_near_zero():
    drifts = {s: 0.0 for s in SYMS}
    ret, basket, trades, mw = run_tape(drifts)
    assert abs(ret) < 0.03, ret
    print("flat", round(ret, 4), "trades", trades)


def test_deterministic():
    drifts = {s: 0.001 * (i - 3) for i, s in enumerate(SYMS)}
    assert run_tape(drifts) == run_tape(drifts)
    print("deterministic OK")


if __name__ == "__main__":
    test_uptrend_beats_or_tracks_basket()
    test_crash_loses_less_than_basket()
    test_flat_stays_near_zero()
    test_deterministic()
    print("OK")
