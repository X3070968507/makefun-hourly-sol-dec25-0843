"""Hourly Tide Guard: a deterministic bars-replay paper-trading bot.

Protocol: agent-fun/bars-replay/v1. The harness sends a hello line, then one
batch of hourly bars at a time; this bot answers each batch with orders.
Orders decided on one bar fill at the next bar's open, so every signal here
uses only bars already seen -- no lookahead, no clock, no randomness, and
the same input always produces byte-identical replies.

Strategy in one paragraph: rank every symbol by a blend of 3h/6h/12h/24h
momentum confirmed by an 8h-vs-21h EMA trend, hold only the strongest few
names, scale total exposure by the cross-sectional median trend (more cash
when the whole board is falling), cut any position down 4.5% from cost or
6% from its peak, and rebalance only past a dead-band so fees and pool
impact do not eat the edge. Early bars, before indicators exist, seed a
small diversified basket so the bot is never idle waiting for history.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- tunables (fractions, not percents) -------------------------------------
MAX_NAMES = 3            # strongest symbols held at once in the ranked phase
SEED_NAMES = 5           # diversified basket size before indicators exist
SEED_WEIGHT = 0.13       # per-name seed weight (65% invested, 35% cash)
WEIGHT_CAP = 0.24        # per-name cap, under the harness 25% max weight
STOP_LOSS = -0.045       # exit a position this far below its cost
TRAIL_STOP = 0.06        # exit a winner this far below its peak close
BUY_BAND = 0.05          # rebalance only if target-current exceeds this
SELL_BAND = 0.04         # trim only if current-target exceeds this
COOLDOWN_BARS = 6        # bars to wait before re-buying a traded symbol
REBALANCE_EVERY = 3      # ranked-phase rebalances at most every 3rd bar;
                         # stops and exits are never delayed by this
BUY_SLIPPAGE_BPS = 200   # max move from latest close accepted on a buy
SELL_SLIPPAGE_BPS = 300  # exits tolerate more: getting out matters more


class TideGuard:
    """Stateful strategy: price history, peaks, cooldowns, order count."""

    def __init__(self):
        self.history = {}       # symbol -> [close prices, oldest first]
        self.peak = {}          # symbol -> highest close since it was held
        self.cooldown_until = {}  # symbol -> first seq it may be bought again
        self.orders_sent = 0
        self.seeded = False
        self.fresh = set()      # symbols with a valid bar in the latest batch
        self.peak_equity = None  # highest scored-phase equity (drawdown guard)

    # -- indicator helpers ----------------------------------------------------
    @staticmethod
    def _ret(prices, bars):
        """Return over the last `bars` hours, or None without enough data."""
        if len(prices) <= bars or prices[-1 - bars] <= 0:
            return None
        return prices[-1] / prices[-1 - bars] - 1.0

    @staticmethod
    def _ema(prices, span):
        if not prices:
            return None
        k = 2.0 / (span + 1.0)
        value = prices[0]
        for price in prices[1:]:
            value += k * (price - value)
        return value

    @staticmethod
    def _volatility(prices, bars=24):
        """Stdev of hourly log returns over the recent window (0 if short)."""
        window = prices[-(bars + 1):]
        if len(window) < 4:
            return 0.0
        # Winsorise: one gap/bad print must not read as permanent volatility.
        rets = [max(-0.30, min(0.30, math.log(b / a)))
                for a, b in zip(window, window[1:]) if a > 0 and b > 0]
        if len(rets) < 3:
            return 0.0
        mean = sum(rets) / len(rets)
        return math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))

    def _score(self, symbol):
        """Momentum blend minus a volatility penalty; None if too little data."""
        prices = self.history.get(symbol, [])
        if len(prices) < 4:
            return None
        parts = []
        for bars, weight in ((3, 0.25), (6, 0.30), (12, 0.25), (24, 0.20)):
            r = self._ret(prices, bars)
            if r is not None:
                parts.append((r, weight))
        if not parts:
            return None
        total_weight = sum(w for _, w in parts)
        # Clip each horizon: a single extreme gap still counts as strong
        # momentum, but cannot outrank every steady trend by 5x and take
        # maximum weight on what may be one unrepeatable print.
        momentum = sum(max(-0.40, min(0.40, r)) * w for r, w in parts) / total_weight
        fast, slow = self._ema(prices, 8), self._ema(prices, 21)
        trend = max(-0.20, min(0.20, fast / slow - 1.0)) if fast and slow else 0.0
        return momentum + 0.5 * trend - 0.35 * self._volatility(prices)

    def _trend_ok(self, symbol):
        prices = self.history.get(symbol, [])
        fast, slow = self._ema(prices, 8), self._ema(prices, 21)
        r6 = self._ret(prices, 6)
        if fast is None or slow is None:
            return False
        return fast >= slow * 0.998 or (r6 is not None and r6 > 0.01)

    # -- target portfolio -------------------------------------------------------
    def _targets(self, state):
        """Map symbol -> target weight of equity for this batch."""
        # Only symbols with a valid bar in this batch may be bought or
        # ranked: a halted/gapping symbol's last close is not a signal,
        # and an order on it would fill at an unknown reopening price.
        symbols = sorted(s for s in state.symbols if s in self.fresh)
        if not symbols:
            return {}
        longest = max((len(p) for p in self.history.values()), default=0)

        # Seed phase: not enough history for indicators. Rank by whatever
        # drift exists so far and spread a modest basket; stops still apply.
        if longest < 7:
            def drift(sym):
                p = self.history.get(sym, [])
                return (p[-1] / p[0] - 1.0) if len(p) >= 2 and p[0] > 0 else 0.0
            ranked = sorted(symbols, key=lambda s: (-drift(s), s))
            return {s: SEED_WEIGHT for s in ranked[:SEED_NAMES]}

        scores = {s: self._score(s) for s in symbols}
        # Hysteresis: an incumbent needs a clearly worse score to be dropped
        # than a challenger needs to enter, and ranks with a small bonus.
        # Without this, near-tied symbols swap places every few bars and
        # the round-trip fees exceed any ranking edge in a ranging market.
        eligible = []
        for s in symbols:
            if scores[s] is None or not self._trend_ok(s):
                continue
            floor = 0.002 if s in state.positions else 0.004
            if scores[s] > floor:
                eligible.append(s)
        eligible.sort(key=lambda s: (-(scores[s] + (0.002 if s in state.positions else 0.0)), s))
        picks = eligible[:MAX_NAMES]

        if not picks:
            # Dip re-entry: a longer uptrend that just pulled back hard is
            # the one counter-trend buy allowed, and only at small size.
            dips = []
            for s in symbols:
                p = self.history.get(s, [])
                r24, r3 = self._ret(p, 24), self._ret(p, 3)
                slow = self._ema(p, 21)
                if (r24 is not None and r3 is not None and slow
                        and r24 > 0.03 and r3 < -0.02 and p[-1] > slow):
                    dips.append((r24, s))
            if dips:
                dips.sort(key=lambda x: (-x[0], x[1]))
                return {dips[0][1]: 0.15}
            return {}

        # Regime: median 12h return across the board sets total exposure.
        med_source = sorted(r for s in symbols
                              if (r := self._ret(self.history.get(s, []), 12)) is not None)
        if med_source:
            mid = len(med_source) // 2
            median12 = (med_source[mid] if len(med_source) % 2
                        else 0.5 * (med_source[mid - 1] + med_source[mid]))
        else:
            median12 = 0.0
        exposure = 0.75 if median12 > 0 else (0.55 if median12 > -0.02 else 0.30)

        # Weight by score, then cap each name and hand the excess to cash
        # rather than forcing it into the next name.
        raw = {s: max(scores[s], 0.0) + 0.01 for s in picks}
        total = sum(raw.values())
        targets = {}
        for s in picks:
            # Volatility-scaled cap: a name moving >2.5%/hour gets at most
            # 14% of equity, however strong its momentum, so one wild bar
            # cannot dominate drawdown.
            vol = self._volatility(self.history.get(s, []))
            cap = WEIGHT_CAP if vol <= 0.025 else max(0.10, WEIGHT_CAP * 0.025 / vol)
            targets[s] = min(cap, exposure * raw[s] / total)
        return targets

    # -- main callback ----------------------------------------------------------
    def on_batch(self, state, batch):
        # Fold this batch's bars into history. A symbol absent from a batch
        # (a gap) simply gets no new point; stale prices are never reused
        # as if they were fresh, and non-positive closes are ignored.
        self.fresh = set()
        for bar in batch.get("bars", []):
            symbol = bar.get("symbol")
            info = state.symbols.get(symbol)
            if info is None:
                continue
            try:
                close = int(bar["c"]) / (10 ** info["price_scale"])
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if close > 0 and math.isfinite(close):
                hist = self.history.setdefault(symbol, [])
                hist.append(close)
                # Indicators look back at most 24 bars (EMA21 converges far
                # sooner than 120), so cap history: a multi-thousand-bar
                # replay stays linear-time instead of rescanning everything.
                if len(hist) > 120:
                    del hist[:-120]
                self.fresh.add(symbol)
                if symbol in state.positions:
                    self.peak[symbol] = max(self.peak.get(symbol, close), close)

        if state.warming_up:
            return []  # warm-up orders are rejected; history is the point

        equity = max(state.equity, 1)
        min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        min_trade = max(min_notional, equity // 200)  # at least 0.5% of equity
        targets = self._targets(state)
        # Portfolio drawdown guard: per-name stops do not stop several
        # positions bleeding together. Past 8% from the scored-phase
        # equity peak, shrink every target (trims follow on rebalance
        # bars, stops stay immediate); past 12%, shrink harder. This
        # keeps a bad regime from compounding toward the 25% DD limit.
        self.peak_equity = max(self.peak_equity or equity, equity)
        drawdown = 1.0 - equity / self.peak_equity
        if drawdown > 0.08:
            scale = 0.55 if drawdown <= 0.12 else 0.30
            targets = {s: w * scale for s, w in targets.items()}
        orders = []
        effects = []  # (symbol, clear_peak, peak_price) per order, post-cap
        # Churn control, learned from ranging-market smoke tests: hourly
        # rank flips otherwise round-trip positions for fees. In the ranked
        # phase, ordinary rebalances happen every REBALANCE_EVERY bars;
        # stop-loss, trailing and broken-trend exits ignore the schedule.
        longest = max((len(p) for p in self.history.values()), default=0)
        rebalance_bar = longest < 7 or state.seq % REBALANCE_EVERY == 0

        # Exits and trims first: stops override every target.
        for symbol in sorted(state.positions):
            holding = state.positions[symbol]
            value = state.value(symbol, holding.qty)
            weight = value / equity
            pnl = (value / holding.cost - 1.0) if holding.cost > 0 else 0.0
            prices = self.history.get(symbol, [])
            peak = self.peak.get(symbol)
            trailing = (peak is not None and prices and pnl > 0
                        and prices[-1] < peak * (1.0 - TRAIL_STOP))
            score = self._score(symbol)
            broken = score is not None and score < -0.03 and len(prices) >= 7
            if symbol not in self.fresh and pnl > STOP_LOSS:
                continue  # stale bar: hold; one missing bar is not an exit
            if pnl <= STOP_LOSS or trailing or broken:
                target = 0.0
            else:
                target = targets.get(symbol, 0.0)
            if weight - target <= SELL_BAND and target > 0:
                continue
            if target > 0 and not rebalance_bar:
                continue  # a trim, not an exit: wait for a rebalance bar
            if target == 0.0:
                qty = holding.qty
            else:
                excess = int((weight - target) * equity)
                if excess < min_trade:
                    continue
                qty = holding.qty * excess // max(value, 1)
            if qty > 0:
                orders.append({"side": "sell", "symbol": symbol, "qty": qty,
                               "max_slippage_bps": SELL_SLIPPAGE_BPS})
                effects.append((symbol, target == 0.0, None))

        # Buys spend only cash already in hand: a sell in this same reply
        # does not fund a buy, per the harness market model.
        cash = state.cash
        for symbol in sorted(targets, key=lambda s: (-targets[s], s)):
            if not rebalance_bar and state.positions:
                continue  # buys wait for a rebalance bar unless fully in cash
            if state.seq < self.cooldown_until.get(symbol, -1):
                continue
            held = state.positions.get(symbol)
            current = state.value(symbol, held.qty) / equity if held else 0.0
            gap = targets[symbol] - current
            if gap <= BUY_BAND:
                continue
            depths = state.depth_at(symbol)
            if not depths or any(d <= 0 for d in depths):
                continue  # zero/absent pool depth: untradeable, and the
                          # impact model would divide by that zero
            amount = int(gap * equity)
            amount = min(amount, cash * 98 // 100, state.weight_room(symbol))
            # Pool-impact guard: if this size would move the pool more than
            # ~50 bps against us, shrink it toward that budget instead of
            # paying the impact (thin pools punish full-size entries).
            impact = state.impact_bps(symbol, amount)
            if impact is not None and impact > 50:
                amount = amount * 50 // impact
            if amount < min_trade:
                continue
            orders.append({"side": "buy", "symbol": symbol,
                           "notional_quote_units": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            cash -= amount
            prices = self.history.get(symbol, [])
            effects.append((symbol, False, prices[-1] if prices else None))

        # Guardrail insurance: the contest needs at least 8 trades. If the
        # market has been so quiet that few orders went out by bar 42 of
        # the scored window, rotate a small slice from the weakest holding
        # into cash (or open the strongest name from cash) every 6 bars
        # until the count is safely clear. Sizes stay small on purpose.
        scored_seq = state.seq - state.warmup_bars
        if not orders and scored_seq >= 42 and scored_seq % 6 == 0 and self.orders_sent < 12:
            if state.positions:
                weakest = min(sorted(state.positions),
                              key=lambda s: (self._score(s) is None, self._score(s) or 0.0, s))
                holding = state.positions[weakest]
                qty = holding.qty // 4
                if qty > 0 and state.value(weakest, qty) >= min_trade:
                    orders.append({"side": "sell", "symbol": weakest, "qty": qty,
                                   "max_slippage_bps": SELL_SLIPPAGE_BPS})
                    effects.append((weakest, False, None))
            elif targets and state.cash >= min_trade:
                best = max(sorted(targets), key=lambda s: targets[s])
                amount = min(state.cash // 10, state.weight_room(best))
                if amount >= min_trade:
                    orders.append({"side": "buy", "symbol": best,
                                   "notional_quote_units": amount,
                                   "max_slippage_bps": BUY_SLIPPAGE_BPS})
                    effects.append((best, False, None))

        cap = int(state.hello["caps"]["max_orders_per_bar"])
        orders = orders[:cap]
        # Cooldowns/peak-clearing only for orders actually sent: an order
        # dropped by the per-bar cap never traded, so it must not block
        # its symbol for COOLDOWN_BARS or erase its trailing-stop peak.
        for symbol, clear_peak, peak_price in effects[:cap]:
            self.cooldown_until[symbol] = state.seq + COOLDOWN_BARS
            if clear_peak:
                self.peak.pop(symbol, None)
            if peak_price is not None:
                self.peak[symbol] = max(self.peak.get(symbol, peak_price), peak_price)
        self.orders_sent += len(orders)
        return orders


_bot = TideGuard()


def on_batch(state, batch):
    return _bot.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
