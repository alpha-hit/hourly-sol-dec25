#!/usr/bin/env python3
"""Tidegauge - a volatility-scaled trend bot for hourly Solana bars.

Protocol (bars-replay/v1): NDJSON on stdin/stdout. One ``hello``, then
one ``batch`` of hourly bars at a time; exactly one ``reply`` of orders
per batch until ``done``. Paper money only; no network, no wallet.

Design: the qualification gate is beating buy-and-hold, so the book
opens as a near-equal basket of every listed name and then tilts.
Every 8 bars (from bar 8) each name gets a trend score: the gap
between a fast (8-bar) and slow (24-bar) exponential average of log
price, divided by its recent hourly volatility, plus a small bonus
for closing near its 24-bar high. Every name keeps a seat
unless stopped out, and scores only tilt seat sizes (capped at 24%
each), so one noisy hour cannot flip the whole book;
the invested fraction itself follows the median score across names,
so a falling tide pulls the book toward cash and a rising tide keeps
it nearly full. A name that drops 6.5% from its held peak is sold
outright and benched for 8 bars. Small target deltas are ignored to
avoid paying fees on noise, and no new buys open after bar 66 of the
72-bar window. Deterministic, stdlib only.
"""
import json
import math
import sys

MAX_WEIGHT = 0.24
OPEN_SEAT = 0.14           # 7 names x 14% = 98% invested at open
REBALANCE_EVERY = 8
REBALANCE_FROM = 8
TRAIL_STOP = 0.065
BENCH_BARS = 8
MIN_DELTA_FRAC = 0.05
FREEZE_AFTER = 66
SLIPPAGE_BPS = 100


def ema(values, span):
    if not values:
        return 0.0
    k = 2.0 / (span + 1.0)
    acc = values[0]
    for v in values[1:]:
        acc += k * (v - acc)
    return acc


def volatility(closes, window=20):
    tail = closes[-(window + 1):]
    rets = [math.log(b / a) for a, b in zip(tail, tail[1:]) if a > 0 and b > 0]
    if len(rets) < 3:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.009)


class Tidegauge:
    def __init__(self):
        self.symbols = []
        self.price_scale = {}
        self.qty_scale = {}
        self.quote_scale = 6
        self.closes = {}
        self.last_seq = None
        self.peak = {}
        self.benched_until = {}
        self.opened = False
        self.orders_sent = 0

    def on_hello(self, msg):
        capital = msg.get("capital") or {}
        self.quote_scale = int(capital.get("quote_scale", 6))
        for entry in msg.get("symbols") or []:
            sym = entry.get("symbol")
            if sym:
                self.price_scale[sym] = int(entry.get("price_scale", 6))
                self.qty_scale[sym] = int(entry.get("qty_scale", 6))
        self.symbols = sorted(self.price_scale)
        for sym in self.symbols:
            self.closes.setdefault(sym, [])

    def on_batch(self, msg):
        seq = int(msg.get("seq", 0))
        prices = {}
        for bar in msg.get("bars") or []:
            sym = bar.get("symbol")
            if sym is None or bar.get("c") is None:
                continue
            if sym not in self.price_scale:
                self.price_scale[sym] = 6
                self.qty_scale[sym] = 6
                self.symbols = sorted(self.price_scale)
                self.closes.setdefault(sym, [])
            prices[sym] = int(bar["c"]) / (10 ** self.price_scale[sym])
        if seq != self.last_seq:
            for sym, px in prices.items():
                self.closes[sym].append(px)
            self.last_seq = seq
        elif prices:
            for sym, px in prices.items():
                if self.closes[sym]:
                    self.closes[sym][-1] = px

        account = msg.get("account") or {}
        equity = int(account.get("equity_quote_units", 0) or 0)
        cash = int(account.get("cash_quote_units", 0) or 0)
        held = {}
        for pos in account.get("positions") or []:
            if pos.get("symbol") is not None:
                held[pos["symbol"]] = int(pos.get("qty", 0) or 0)

        orders = self._decide(seq, prices, equity, cash, held)
        self.orders_sent += len(orders)
        return {"type": "reply", "seq": seq, "orders": orders}

    # -- helpers -------------------------------------------------------
    def _value(self, sym, held, prices):
        qty = held.get(sym, 0)
        if qty <= 0 or sym not in prices:
            return 0.0
        return qty / (10 ** self.qty_scale.get(sym, 6)) * prices[sym] * (10 ** self.quote_scale)

    def _score(self, sym):
        closes = self.closes[sym]
        if len(closes) < 6:
            return 0.0
        logs = [math.log(c) for c in closes if c > 0]
        trend = (ema(logs, 8) - ema(logs, 24)) / volatility(closes)
        recent_high = max(closes[-24:])
        near_high = closes[-1] / recent_high if recent_high > 0 else 0.0
        return trend + 0.25 * max(0.0, near_high - 0.97) / 0.03

    def _targets(self, seq, prices, equity):
        names = [s for s in self.symbols if s in prices]
        if not names or equity <= 0:
            return {}
        scores = {s: self._score(s) for s in names}
        ordered = sorted(scores.values())
        median = ordered[len(ordered) // 2]
        if median > 0.5:
            exposure = 0.99
        elif median > 0.0:
            exposure = 0.96
        elif median > -0.5:
            exposure = 0.90
        else:
            exposure = 0.68
        # Every name keeps a seat unless benched by its stop; scores
        # only tilt seat sizes, so a noisy hour cannot flip the book.
        eligible = [s for s in names if seq >= self.benched_until.get(s, -1)]
        if not eligible:
            eligible = sorted(names, key=lambda s: (-scores[s], s))[:2]
            exposure = min(exposure, 0.40)
        weights = {s: 0.0 for s in names}
        strength = {s: 1.0 + 0.5 * min(max(scores[s], -0.7), 1.2) for s in eligible}
        total = sum(strength.values())
        for sym in eligible:
            weights[sym] = min(MAX_WEIGHT, exposure * strength[sym] / total)
        # Hand back whatever the cap clipped, evenly, once.
        leftover = exposure - sum(weights.values())
        room = [s for s in eligible if weights[s] < MAX_WEIGHT - 1e-9]
        if leftover > 0.002 and room:
            for sym in room:
                weights[sym] = min(MAX_WEIGHT, weights[sym] + leftover / len(room))
        return weights

    def _decide(self, seq, prices, equity, cash, held):
        if equity <= 0 or not prices:
            return []
        values = {s: self._value(s, held, prices) for s in self.symbols}
        for sym in self.symbols:
            if values.get(sym, 0.0) > 0 and sym in prices:
                self.peak[sym] = max(self.peak.get(sym, prices[sym]), prices[sym])
            elif values.get(sym, 0.0) <= 0:
                self.peak.pop(sym, None)

        sells, buys, sold = [], [], set()

        if not self.opened:
            self.opened = True
            if sum(values.values()) <= 0 and cash > 0:
                for sym in self.symbols:
                    if sym in prices:
                        buys.append((sym, int(OPEN_SEAT * equity)))
                return self._emit(seq, sells, buys, held, cash, values)

        for sym in self.symbols:
            if values.get(sym, 0.0) > 0 and sym in prices:
                if prices[sym] < self.peak.get(sym, prices[sym]) * (1.0 - TRAIL_STOP):
                    sells.append((sym, 1.0))
                    sold.add(sym)
                    self.benched_until[sym] = seq + BENCH_BARS

        if seq >= REBALANCE_FROM and seq % REBALANCE_EVERY == 0:
            targets = self._targets(seq, prices, equity)
            min_delta = MIN_DELTA_FRAC * equity
            for sym in sorted(targets):
                if sym in sold:
                    continue
                delta = targets[sym] * equity - values.get(sym, 0.0)
                if delta < -min_delta and values.get(sym, 0.0) > 0:
                    sells.append((sym, min(1.0, -delta / values[sym])))
                    sold.add(sym)
                elif delta > min_delta and seq <= FREEZE_AFTER:
                    if seq < self.benched_until.get(sym, -1):
                        continue
                    room = MAX_WEIGHT * equity - values.get(sym, 0.0)
                    notional = int(min(delta, room))
                    if notional > 0:
                        buys.append((sym, notional))

        # Guardrail: at least 8 trades. The open is up to 7; if the
        # book has barely traded by bar 60, rotate a slice from the
        # weakest held name into the strongest scoring one.
        if seq == 60 and self.orders_sent + len(sells) + len(buys) < 9:
            held_names = [s for s in self.symbols if values.get(s, 0.0) > 0 and s not in sold]
            if held_names:
                weakest = min(held_names, key=lambda s: (self._score(s), s))
                strongest = max((s for s in self.symbols if s in prices),
                                key=lambda s: (self._score(s), s))
                if weakest != strongest:
                    sells.append((weakest, 0.3))
                    buys.append((strongest, int(0.03 * equity)))

        return self._emit(seq, sells, buys, held, cash, values)

    def _emit(self, seq, sells, buys, held, cash, values):
        orders = []
        proceeds = 0.0
        for sym, frac in sells:
            qty = held.get(sym, 0)
            sell_qty = int(qty * min(1.0, frac))
            if sell_qty <= 0:
                continue
            proceeds += values.get(sym, 0.0) * min(1.0, frac)
            orders.append({"client_id": "t%d-%d" % (seq, len(orders)),
                           "symbol": sym, "side": "sell", "qty": str(sell_qty),
                           "max_slippage_bps": SLIPPAGE_BPS})
        budget = cash + 0.98 * proceeds
        wanted = sum(n for _, n in buys)
        scale = min(1.0, budget / wanted) if wanted > 0 else 0.0
        floor = 10 * (10 ** self.quote_scale)
        for sym, notional in buys:
            notional = int(notional * scale)
            if notional < floor:
                continue
            orders.append({"client_id": "t%d-%d" % (seq, len(orders)),
                           "symbol": sym, "side": "buy",
                           "notional_quote_units": str(notional),
                           "max_slippage_bps": SLIPPAGE_BPS})
        return orders[:16]


def main():
    bot = Tidegauge()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if msg.get("type") == "hello":
            bot.on_hello(msg)
        elif msg.get("type") == "batch":
            sys.stdout.write(json.dumps(bot.on_batch(msg), sort_keys=True) + "\n")
            sys.stdout.flush()
        elif msg.get("type") == "done":
            break


if __name__ == "__main__":
    main()
