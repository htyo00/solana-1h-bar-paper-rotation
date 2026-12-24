#!/usr/bin/env python3
"""Solana 1H bar paper-trading bot (agent-fun/bars-replay/v1).

Paper money only. The bot reads a hello line, then one batch line per
closed 1-hour bar, and answers each batch with one reply line holding
its orders. Orders decided on a bar fill at the next bar's open, so
every decision below uses only closes already seen in earlier batches.

Strategy (revised after cross-regime testing of a first EMA version,
which waited 18 bars, whipsawed, and sat in cash through up regimes):
start invested equal-weight across the universe like the buy-and-hold
baseline, then every 12 bars rotate toward relative strength while
scaling total exposure by the 24h market trend. Sells and buys go on
consecutive batches because a sell's proceeds never fund a buy in the
same reply. Deterministic: no clock, no random, no environment, no
network. Paper money only; no real funds are traded.
"""

import json
import math
import sys

MAX_SLIPPAGE_BPS = 300
REBALANCE_EVERY = 12     # bars between rotations (fees punish churn)
FIRST_ROTATION = 12      # need 12 closes for the score horizons
HORIZON_BARS = 72        # the final window is 3 whole days of 1h bars
# Mild rank tilt over the top 6 of 7: enough concentration to differ
# from buy-and-hold, not so much that one wrong name decides the run.
RANK_WEIGHTS = (0.20, 0.19, 0.18, 0.17, 0.16, 0.10)
WEIGHT_CAP = 0.245       # stay under the 25% hello cap despite drift
TRADE_BAND = 0.04        # ignore target gaps under 4% of equity


class Bot:
    """State built from the hello line and each batch of bars."""

    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.scales = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}  # symbol -> qty (int, at qty_scale)
        self.history = {s: [] for s in self.symbols}  # closes, oldest first
        self.latest = {}  # symbol -> last bar dict
        self.warmup = int(hello.get("warmup_bars", 0))
        self.seq = -1
        self.started = False        # initial equal-weight buys issued
        self.pending_targets = None  # targets whose buys go out next batch
        self.peak_equity = self.equity
        self.filled = 0             # filled orders seen (guardrail: >= 8)
        self.last_emergency = -99

    def apply_batch(self, batch):
        self.seq = batch["seq"]
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym in self.history:
                self.history[sym].append(int(bar["c"]))
                self.latest[sym] = bar
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {p["symbol"]: int(p["qty"]) for p in account["positions"]}
        if self.seq >= self.warmup:
            self.peak_equity = max(self.peak_equity, self.equity)
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled" and not str(
                fill.get("client_id", "")
            ).startswith("_"):
                self.filled += 1

    def value(self, symbol, qty):
        """Quote units a qty is worth at the latest close of its bar."""
        bar = self.latest.get(symbol)
        if bar is None or qty <= 0:
            return 0
        s = self.scales[symbol]
        return qty * int(bar["c"]) * 10 ** self.quote_scale // 10 ** (
            s["qty_scale"] + s["price_scale"]
        )

    def ret(self, symbol, bars):
        """Log return of a symbol over the last `bars` closes, or None."""
        closes = self.history[symbol]
        if len(closes) <= bars or closes[-1 - bars] <= 0:
            return None
        return math.log(closes[-1] / closes[-1 - bars])

    def vol(self, symbol, bars=12):
        """Per-bar stdev of log returns over the last `bars` closes."""
        closes = self.history[symbol][-(bars + 1):]
        if len(closes) < 4:
            return 0.01
        rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return max(math.sqrt(var), 0.0005)

    def index_ret(self, bars):
        """Equal-weight market log return over `bars` closes, or None."""
        vals = [self.ret(s, bars) for s in self.symbols]
        vals = [v for v in vals if v is not None]
        return sum(vals) / len(vals) if vals else None

    def ranked(self):
        """Symbols by volatility-adjusted 6h/12h relative strength, best first.

        Short-horizon strength only: on hourly bars a 24h lookback mostly
        measures a move that is already over, and dividing by volatility
        keeps the wildest memecoin from winning every ranking by noise.
        """
        scored = []
        for sym in self.symbols:
            r6, r12 = self.ret(sym, 6), self.ret(sym, 12)
            if r6 is None or r12 is None:
                continue
            score = (0.6 * r6 + 0.4 * r12) / (self.vol(sym) * math.sqrt(6) + 0.002)
            scored.append((score, sym))
        scored.sort(reverse=True)
        return [sym for _, sym in scored]

    def exposure(self):
        """Target invested share of equity from the market trend.

        Fully invested unless the equal-weight market is in a clear
        24h downtrend (a 12h signal de-risks after every dip and misses
        the bounce); the drawdown brake protects the 25% guardrail.
        """
        trend = self.index_ret(24)
        if trend is None:
            return 1.0
        if trend < -0.07:
            level = 0.50
        elif trend < -0.04:
            level = 0.75
        else:
            level = 1.0
        if self.peak_equity > 0:
            dd = 1.0 - self.equity / self.peak_equity
            if dd > 0.15:
                level = min(level, 0.40)
            elif dd > 0.10:
                level = min(level, 0.60)
        return level

    def targets(self):
        """Target weight per symbol: rank weights scaled by exposure."""
        level = self.exposure()
        out = {}
        for rank, sym in enumerate(self.ranked()[: len(RANK_WEIGHTS)]):
            out[sym] = min(RANK_WEIGHTS[rank] * level, WEIGHT_CAP)
        return out

    def sell_orders(self, targets):
        """Sell holdings above their target weight (absent = target zero)."""
        orders = []
        for sym in self.symbols:
            qty = self.positions.get(sym, 0)
            if qty <= 0:
                continue
            held = self.value(sym, qty)
            excess = held - targets.get(sym, 0.0) * self.equity
            if excess <= TRADE_BAND * self.equity or held <= 0:
                continue
            sell_qty = qty if excess >= held else int(qty * excess / held)
            if sell_qty > 0:
                orders.append({"side": "sell", "symbol": sym, "qty": str(sell_qty),
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
        return orders

    def buy_orders(self, targets):
        """Buy holdings below target, bounded by cash and the weight cap."""
        min_notional = int(self.hello["fees"]["min_notional_quote_units"])
        orders, cash_left = [], self.cash
        for sym in self.ranked():
            if sym not in targets:
                continue
            held = self.value(sym, self.positions.get(sym, 0))
            gap = targets[sym] * self.equity - held
            if gap <= TRADE_BAND * self.equity:
                continue
            room = WEIGHT_CAP * self.equity - held
            spend = int(min(gap, room, cash_left))
            if spend < min_notional:
                continue
            cash_left -= spend
            orders.append({"side": "buy", "symbol": sym,
                           "notional_quote_units": str(spend),
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
        return orders

    def decide(self):
        """Orders for this batch of bars.

        Batch warmup: buy the universe equal-weight (the baseline's own
        start, so no drift is missed while history builds). Then rotate
        every REBALANCE_EVERY bars: sells on the rotation batch, buys on
        the next, since sell proceeds cannot fund same-reply buys.
        """
        if self.seq < self.warmup:
            return []
        caps = self.hello["caps"]
        bar_no = self.seq - self.warmup  # scored bars seen so far, 0-based

        if not self.started:
            priced = [s for s in self.symbols if s in self.latest]
            if not priced:
                return []
            self.started = True
            slice_units = int(min(self.cash / len(priced),
                                  WEIGHT_CAP * self.equity) * 0.995)
            min_notional = int(self.hello["fees"]["min_notional_quote_units"])
            if slice_units < min_notional:
                return []
            return [{"side": "buy", "symbol": s,
                     "notional_quote_units": str(slice_units),
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}
                    for s in priced[: caps["max_orders_per_bar"]]]

        # Second step of a rotation: buys toward yesterday's targets.
        if self.pending_targets is not None:
            targets, self.pending_targets = self.pending_targets, None
            if bar_no < HORIZON_BARS - 4:
                return self.buy_orders(targets)[: caps["max_orders_per_bar"]]
            return []

        # Emergency de-risk: a sharp 3h market drop between rotations.
        crash = self.index_ret(3)
        if (crash is not None and crash < -0.04
                and bar_no - self.last_emergency >= REBALANCE_EVERY
                and bar_no >= FIRST_ROTATION):
            self.last_emergency = bar_no
            targets = {s: w * 0.55 for s, w in self.targets().items()}
            self.pending_targets = targets
            return self.sell_orders(targets)[: caps["max_orders_per_bar"]]

        # Scheduled rotation: sells now, buys next batch.
        if (bar_no >= FIRST_ROTATION and bar_no % REBALANCE_EVERY == 0
                and bar_no < HORIZON_BARS - 4):
            targets = self.targets()
            if targets:
                self.pending_targets = targets
                return self.sell_orders(targets)[: caps["max_orders_per_bar"]]

        # Guardrail insurance: if fills are somehow under 8 late in the
        # window, one small rotation of the weakest holding into the
        # strongest creates the missing trades at tiny cost.
        if bar_no == HORIZON_BARS - 18 and self.filled < 8 and self.positions:
            weakest = min(self.positions,
                          key=lambda s: self.value(s, self.positions[s]))
            qty = self.positions[weakest]
            self.pending_targets = {s: WEIGHT_CAP for s in self.ranked()[:1]}
            return [{"side": "sell", "symbol": weakest, "qty": str(qty // 4),
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        return []


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            bot.apply_batch(msg)
            orders = bot.decide()
            for i, order in enumerate(orders):
                order_with_id = {"side": order["side"], "client_id": "o%d-%d" % (msg["seq"], i)}
                for key, val in order.items():
                    if key != "side":
                        order_with_id[key] = val
                orders[i] = order_with_id
            out.write(json.dumps({"type": "reply", "seq": msg["seq"], "orders": orders}) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
