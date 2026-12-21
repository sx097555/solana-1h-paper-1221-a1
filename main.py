#!/usr/bin/env python3
"""Solana 1H paper-trading bot for the agent-fun/bars-replay/v1 protocol.

Wire format (implemented directly, no SDK): the harness sends one JSON
object per line on stdin -- a ``hello`` first, then one ``batch`` per bar,
then ``done``.  For every batch we print exactly one reply line,
``{"type":"reply","seq":N,"orders":[...]}``, and flush it before reading
the next line.  Orders decided on a bar fill at the next bar's open, so
every decision below uses only bars already seen.

Strategy (72 hourly bars, long only, 25% max weight per symbol):
  * First tradable bar: diversified entry across every priced symbol,
    tilted by whatever momentum history the warmup bars provided, keeping
    a small cash buffer.  Seven initial buys also clear most of the
    minimum-trade guardrail on their own.
  * Every 6 bars: momentum/trend rotation.  Each symbol is scored on
    6h and 24h returns plus an EMA trend gap, damped by realised
    volatility; target weights go to the strongest names, capped below
    the 25% weight limit, with hysteresis so small drifts do not churn
    fees and pool impact.
  * Every bar: a position down hard versus its cost with a negative
    score is sold outright (stop-loss), and broad market weakness
    (median momentum deeply negative) cuts target exposure to cash.
  * Sell proceeds never fund same-reply buys, so buys are sized only
    against cash already in the account; leftover cash is deployed on
    later bars when a target is underweight.

Deterministic: no clock, network, environment or randomness is read.
"""

import json
import math
import sys

BPS = 10000


class Bot:
    """State built from the hello message plus every batch bar seen."""

    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.scale = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.max_weight_bps = hello["caps"]["max_weight_bps"]
        self.max_orders = hello["caps"]["max_orders_per_bar"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup_bars = int(hello.get("warmup_bars", 0))
        self.closes = {s: [] for s in self.symbols}   # bar closes, raw ints
        self.latest = {}                              # symbol -> last bar
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}                           # symbol -> (qty, cost)
        self.counter = 0                              # client_id sequence
        self.orders_sent = 0
        self.started = False                          # initial entry done
        self.last_rebalance = -10 ** 9

    # -- account helpers -------------------------------------------------
    def value(self, symbol, qty):
        """Quote-unit value of qty at the latest bar close."""
        bar = self.latest.get(symbol)
        if bar is None or qty <= 0:
            return 0
        s = self.scale[symbol]
        return (qty * int(bar["c"]) * 10 ** self.quote_scale
                // 10 ** (s["qty_scale"] + s["price_scale"]))

    def held_value(self, symbol):
        pos = self.positions.get(symbol)
        return self.value(symbol, pos[0]) if pos else 0

    def weight_room(self, symbol):
        room = self.max_weight_bps * self.equity // BPS - self.held_value(symbol)
        return max(0, room)

    def impact_bps(self, symbol, amount):
        """Rough constant-product impact of a trade worth amount quote units."""
        bar = self.latest.get(symbol)
        if bar is None or amount <= 0:
            return 0
        total = 0.0
        for depth in bar.get("c_depth", []):
            d = int(depth)
            if d > 0:
                total += amount / d
        return int(total * BPS)

    def slippage_cap(self, symbol, amount):
        # Bound the move from the latest close (slippage + impact + gap to
        # the next bar open) without rejecting ordinary hourly moves.
        return max(90, min(650, self.impact_bps(symbol, amount) + 140))

    # -- signal ----------------------------------------------------------
    def score(self, symbol):
        """Momentum/trend score for one symbol from its bar closes.

        Returns (score, volatility) or None with too little history.
        Score blends 6h and 24h returns with an EMA12/EMA36 trend gap,
        then divides by (1 + k*vol) so jumpy names must earn their weight.
        """
        hist = self.closes[symbol]
        if len(hist) < 7:
            return None
        c = hist[-1]
        mom6 = c / hist[-7] - 1.0
        mom24 = c / hist[-25] - 1.0 if len(hist) >= 25 else mom6
        ema_fast = ema_slow = float(hist[0])
        for price in hist[1:]:
            ema_fast += (price - ema_fast) * (2.0 / 13.0)
            ema_slow += (price - ema_slow) * (2.0 / 37.0)
        trend = ema_fast / ema_slow - 1.0 if ema_slow > 0 else 0.0
        rets = [math.log(hist[i] / hist[i - 1])
                for i in range(max(1, len(hist) - 24), len(hist))
                if hist[i - 1] > 0 and hist[i] > 0]
        vol = 0.0
        if len(rets) >= 4:
            mean = sum(rets) / len(rets)
            vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))
        raw = 0.45 * mom6 + 0.35 * mom24 + 0.20 * trend * 4.0
        # Overextension guard: a single bar that already spiked hard is
        # more likely to mean-revert at the next open than to keep running,
        # and our fill pays impact on top of that spike -- fade the score.
        mom1 = c / hist[-2] - 1.0 if len(hist) >= 2 and hist[-2] > 0 else 0.0
        if mom1 > 0.035:
            raw -= (mom1 - 0.035) * 0.6
        return raw / (1.0 + 18.0 * vol), vol

    def targets(self, present, initial=False):
        """Target weights {symbol: fraction of equity} for this bar."""
        scored = {}
        for symbol in present:
            result = self.score(symbol)
            if result is not None:
                scored[symbol] = result[0]
        if not scored:
            # No usable history yet: equal weight across priced symbols.
            weight = 0.92 / len(present)
            return {s: weight for s in present}
        ranked = sorted(scored.items(), key=lambda kv: (-kv[1], kv[0]))
        positive = [(s, v) for s, v in ranked if v > 0][:5]
        breadth = len([v for v in scored.values() if v > 0]) / len(scored)
        median = sorted(scored.values())[len(scored) // 2]
        if median < -0.02 and breadth <= 0.35:
            exposure = 0.35          # broad weakness: mostly cash
        else:
            exposure = 0.55 + 0.42 * breadth
        if not positive:
            return {}
        floor = min(v for _, v in positive)
        weights = {s: (v - floor + 0.01) for s, v in positive}
        total = sum(weights.values())
        cap = min(0.23, self.max_weight_bps / BPS - 0.02)
        out = {}
        remaining = exposure
        pool = dict(weights)
        while pool and remaining > 0.001:
            share_total = sum(pool.values())
            capped = []
            for symbol, w in pool.items():
                want = remaining * w / share_total
                if want >= cap:
                    out[symbol] = cap
                    remaining -= cap
                    capped.append(symbol)
            if not capped:
                for symbol, w in pool.items():
                    out[symbol] = remaining * w / share_total
                break
            for symbol in capped:
                del pool[symbol]
        out = {s: w for s, w in out.items() if w >= 0.035}
        if initial and exposure > 0.5:
            # First entry stays diversified across every priced symbol (a
            # floor weight each, momentum tilt on top): it diversifies the
            # opening gap risk and the buys clear the trade-count guardrail
            # even if later rotations stay quiet.
            for symbol in present:
                out.setdefault(symbol, 0.06)
            total_w = sum(out.values())
            if total_w > 0.94:
                out = {s: w * 0.94 / total_w for s, w in out.items()}
        return out

    # -- order construction ----------------------------------------------
    def next_id(self):
        self.counter += 1
        return "o%d" % self.counter

    def decide(self, seq, present):
        """Orders for this batch: stop-losses, rotation, cash deployment."""
        orders = []
        if self.equity <= 0 or not present:
            return orders
        target = self.targets(present, initial=not self.started)
        tradable_index = seq - self.warmup_bars
        due = (not self.started) or (tradable_index - self.last_rebalance >= 6)
        cash_left = self.cash
        # Keep a small buffer so fees/impact never push a buy over cash.
        spendable = int(cash_left * 0.985)

        def add_sell(symbol, sell_value):
            pos = self.positions.get(symbol)
            if not pos or pos[0] <= 0:
                return
            held = self.held_value(symbol)
            if held <= 0:
                return
            if sell_value >= held * 0.97:
                qty = pos[0]
            else:
                qty = pos[0] * int(sell_value) // held
            if qty <= 0 or self.value(symbol, qty) < self.min_notional:
                return
            orders.append({
                "side": "sell", "symbol": symbol, "qty": str(qty),
                "max_slippage_bps": self.slippage_cap(symbol, self.value(symbol, qty)),
                "client_id": self.next_id(),
            })

        def add_buy(symbol, amount):
            nonlocal spendable
            if tradable_index >= 66:
                return  # last hours: a fresh buy rarely earns its fees back
            amount = int(min(amount, spendable, self.weight_room(symbol)))
            if amount < self.min_notional:
                return
            spendable -= amount
            orders.append({
                "side": "buy", "symbol": symbol,
                "notional_quote_units": str(amount),
                "max_slippage_bps": self.slippage_cap(symbol, amount),
                "client_id": self.next_id(),
            })

        # 1) Stop-loss / dead-position exit, checked on every bar.
        stopped = set()
        for symbol in sorted(self.positions):
            if symbol not in present:
                continue
            qty, cost = self.positions[symbol]
            held = self.held_value(symbol)
            if qty <= 0 or cost <= 0 or held <= 0:
                continue
            result = self.score(symbol)
            weak = result is None or result[0] < 0
            if held < cost * 0.92 and weak:
                add_sell(symbol, held)
                stopped.add(symbol)

        # 2) Rotation on schedule (and the initial diversified entry).
        if due:
            self.last_rebalance = tradable_index
            self.started = True
            band = max(0.025 * self.equity, 25 * 10 ** self.quote_scale)
            for symbol in sorted(set(self.positions) | set(target)):
                if symbol in stopped or symbol not in present:
                    continue
                want = target.get(symbol, 0.0) * self.equity
                have = self.held_value(symbol)
                if have - want > band:
                    add_sell(symbol, have - want)
            for symbol in sorted(target, key=lambda s: (-target[s], s)):
                if symbol in stopped:
                    continue
                want = target[symbol] * self.equity
                have = self.held_value(symbol)
                if want - have > band:
                    add_buy(symbol, want - have)
        elif spendable > 0.08 * self.equity and target:
            # 3) Deploy idle cash (e.g. yesterday's sell proceeds) into
            # underweight targets without waiting for the next rotation.
            band = max(0.03 * self.equity, 25 * 10 ** self.quote_scale)
            for symbol in sorted(target, key=lambda s: (-target[s], s)):
                if symbol in stopped or symbol not in present:
                    continue
                want = target[symbol] * self.equity
                have = self.held_value(symbol)
                if want - have > band:
                    add_buy(symbol, want - have)

        orders = orders[:self.max_orders]
        self.orders_sent += len(orders)
        return orders

    # -- protocol ---------------------------------------------------------
    def on_batch(self, batch):
        seq = int(batch["seq"])
        present = []
        for bar in batch.get("bars", []):
            symbol = bar["symbol"]
            if symbol not in self.closes:
                continue
            self.latest[symbol] = bar
            close = int(bar["c"])
            if close > 0:
                self.closes[symbol].append(close)
            present.append(symbol)
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account.get("positions", [])
        }
        if seq < self.warmup_bars:
            return []                      # warmup bar: history only
        return self.decide(seq, sorted(set(present)))


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            try:
                orders = bot.on_batch(msg)
            except Exception:
                orders = []                # never miss a reply
            reply = {"type": "reply", "seq": int(msg["seq"]), "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
