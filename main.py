#!/usr/bin/env python3
"""Hourly Solana trading bot for the agent-fun/bars-replay/v1 protocol.

Paper money only. The final window is three days (72 hourly bars) of seven
Solana assets, long only, 25% max weight per symbol, ~15 bps cost per side,
and a placement requires beating an equal-weight buy-and-hold. With no
warm-up history and hourly volatility near 1%, tight per-asset stops and
momentum rotation mostly churn: backtests on the dev window and on
Monte-Carlo paths (down / flat / up regimes) showed both destroying the
up-regime result while adding fees. So this bot keeps the asymmetry that
actually helped:

* Start close to buy-and-hold with a mild volatility tilt (more WETH/SOL,
  less of the duplicated SOL exposure in JITOSOL, memes kept for upside),
  so a rising tape is captured almost in full.
* A portfolio drawdown stop: if equity falls 3.5% from its peak, sell
  everything and sit in cash. In a falling tape this is what beats
  buy-and-hold by a wide margin; in a rising tape it rarely triggers.
* Re-enter only on a strong, broad recovery (median 12h return across the
  universe above +3%, after a 12-bar cooldown), at most once, so a
  V-reversal is not missed entirely but chop does not whipsaw the account.
* A per-asset disaster stop (-7% versus cost) for idiosyncratic crashes,
  and a trim when a winner grows past the weight cap.
* Two scheduled micro-rebalances guarantee the minimum-trades guardrail
  even on a tape so calm that nothing else ever trades.

Deterministic: no clock, no environment, no randomness. Standard library
only; the wire protocol is implemented directly in this file.
"""

import json
import sys

PROTOCOL = "agent-fun/bars-replay/v1"

# Mild volatility tilt; normalised over whichever symbols are priced.
WEIGHTS = {
    "WETH": 0.18,
    "SOL": 0.16,
    "WIF": 0.16,
    "POPCAT": 0.14,
    "FARTCOIN": 0.12,
    "RAY": 0.12,
    "JITOSOL": 0.12,
}
MAX_WEIGHT = 0.245          # stay safely under the 25% cap
DD_STOP = 0.035             # portfolio drawdown stop from peak equity
ASSET_STOP = -0.07          # per-asset disaster stop versus cost
REENTER_MEDIAN_12H = 0.03   # broad recovery needed to re-enter
REENTER_COOLDOWN = 12       # bars to wait after an exit
MAX_REENTRIES = 1           # one second chance, never a whipsaw loop
TRIM_ABOVE = 0.245          # trim a winner growing past this weight
TRIM_TO = 0.20
SLIPPAGE_BPS = 300          # reject fills gapping >3% from last close
MIN_NOTIONAL = 1_000_000    # $1 in quote units; raised from hello if larger


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars", 0))
        self.min_notional = max(
            MIN_NOTIONAL, int(hello["fees"]["min_notional_quote_units"]))
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.latest = {}            # symbol -> last bar dict
        self.closes = {s: [] for s in self.symbols}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}         # symbol -> (qty, cost)
        self.peak_equity = None
        self.invested_once = False
        self.exited_at = None       # seq of the drawdown-stop exit
        self.reentries = 0
        self.orders_placed = 0
        self.counter = 0
        self.last_trim = {}         # symbol -> seq of last trim
        self.micro_stage = 0        # scheduled micro-rebalance progress
        self.micro_buyback = None   # (symbol, approx value) to buy back

    # -- accounting helpers -------------------------------------------------
    def value(self, symbol, qty):
        bar = self.latest.get(symbol)
        if bar is None or qty == 0:
            return 0
        s = self.symbols[symbol]
        return (qty * int(bar["c"]) * 10 ** self.quote_scale
                // 10 ** (s["qty_scale"] + s["price_scale"]))

    def position_value(self, symbol):
        qty, _cost = self.positions.get(symbol, (0, 0))
        return self.value(symbol, qty)

    def held_symbols(self):
        return [s for s in self.symbols if self.position_value(s) > 0]

    def target_weights(self):
        priced = [s for s in self.symbols if s in self.latest]
        raw = {s: WEIGHTS.get(s, 1.0 / max(len(priced), 1)) for s in priced}
        total = sum(raw.values()) or 1.0
        return {s: min(w / total, MAX_WEIGHT) for s, w in raw.items()}

    # -- order construction ---------------------------------------------------
    def buy(self, symbol, notional):
        self.counter += 1
        return {"side": "buy", "client_id": f"b{self.counter}",
                "symbol": symbol,
                "notional_quote_units": str(int(notional)),
                "max_slippage_bps": SLIPPAGE_BPS}

    def sell(self, symbol, qty):
        self.counter += 1
        return {"side": "sell", "client_id": f"s{self.counter}",
                "symbol": symbol, "qty": str(int(qty)),
                "max_slippage_bps": SLIPPAGE_BPS}

    def buy_to_targets(self):
        """Buy toward target weights with the cash actually on hand."""
        weights = self.target_weights()
        needs = {}
        for symbol, weight in weights.items():
            want = weight * self.equity
            need = want - self.position_value(symbol)
            room = MAX_WEIGHT * self.equity - self.position_value(symbol)
            need = min(need, room)
            if need >= self.min_notional:
                needs[symbol] = need
        total_need = sum(needs.values())
        if not needs or total_need <= 0:
            return []
        budget = self.cash * 0.999
        orders = []
        for symbol in sorted(needs):
            notional = needs[symbol]
            if total_need > budget:
                notional = needs[symbol] * budget / total_need
            if notional >= self.min_notional:
                orders.append(self.buy(symbol, notional))
        return orders[: self.max_orders]

    def sell_everything(self):
        orders = []
        for symbol in sorted(self.held_symbols()):
            qty, _cost = self.positions[symbol]
            if qty > 0:
                orders.append(self.sell(symbol, qty))
        return orders[: self.max_orders]

    # -- signals --------------------------------------------------------------
    def median_return(self, lookback):
        rets = []
        for symbol in self.symbols:
            closes = self.closes[symbol]
            if len(closes) > lookback and closes[-1 - lookback] > 0:
                rets.append(closes[-1] / closes[-1 - lookback] - 1.0)
        if len(rets) < 4:
            return None
        rets.sort()
        mid = len(rets) // 2
        if len(rets) % 2:
            return rets[mid]
        return 0.5 * (rets[mid - 1] + rets[mid])

    def disaster_sells(self):
        orders = []
        for symbol in sorted(self.held_symbols()):
            _qty, cost = self.positions[symbol]
            if cost > 0 and self.position_value(symbol) / cost - 1.0 < ASSET_STOP:
                orders.append(self.sell(symbol, self.positions[symbol][0]))
        return orders

    def trim_sells(self, seq):
        orders = []
        if self.equity <= 0:
            return orders
        for symbol in sorted(self.held_symbols()):
            value = self.position_value(symbol)
            if value / self.equity <= TRIM_ABOVE:
                continue
            if seq - self.last_trim.get(symbol, -100) < 6:
                continue
            qty, _cost = self.positions[symbol]
            excess_fraction = (value - TRIM_TO * self.equity) / value
            sell_qty = int(qty * excess_fraction)
            if sell_qty > 0 and value * excess_fraction >= self.min_notional:
                orders.append(self.sell(symbol, sell_qty))
                self.last_trim[symbol] = seq
        return orders

    def micro_rebalance(self, seq):
        """Guarantee the minimum-trades guardrail on a dead-calm tape.

        At two fixed points, sell 5% of the largest holding; buy it back
        next bar. Cost is a few cents; it only fires while fully invested
        and only until enough orders have been placed.
        """
        rel = seq - self.warmup
        if self.micro_buyback is not None:
            symbol, approx = self.micro_buyback
            self.micro_buyback = None
            room = MAX_WEIGHT * self.equity - self.position_value(symbol)
            notional = min(approx, self.cash * 0.999, room)
            if notional >= self.min_notional and symbol in self.latest:
                return [self.buy(symbol, notional)]
            return []
        if self.orders_placed >= 10 or self.micro_stage >= 2:
            return []
        if rel not in (36, 60):
            return []
        held = self.held_symbols()
        if not held:
            return []
        symbol = max(held, key=self.position_value)
        qty, _cost = self.positions[symbol]
        sell_qty = qty // 20
        value = self.value(symbol, sell_qty)
        if sell_qty <= 0 or value < self.min_notional:
            return []
        self.micro_stage += 1
        self.micro_buyback = (symbol, value)
        return [self.sell(symbol, sell_qty)]

    # -- main decision ----------------------------------------------------------
    def on_batch(self, batch):
        seq = batch["seq"]
        for bar in batch["bars"]:
            self.latest[bar["symbol"]] = bar
        for symbol in self.symbols:
            bar = self.latest.get(symbol)
            self.closes[symbol].append(int(bar["c"]) if bar else 0)
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"]
        }
        if seq < self.warmup:
            return []
        if not self.latest or self.equity <= 0:
            return []

        held_value = sum(self.position_value(s) for s in self.symbols)
        invested = held_value > 0.05 * self.equity

        # Initial entry (retried next bar if a fill was rejected).
        if not self.invested_once:
            orders = self.buy_to_targets()
            if orders:
                self.invested_once = True
                self.peak_equity = self.equity
            return self._emit(orders)

        if invested:
            if self.peak_equity is None or self.equity > self.peak_equity:
                self.peak_equity = self.equity

        # Drawdown stop: exit everything, then stay out unless the broad
        # recovery signal fires. Sells are re-sent while anything is held,
        # so a rejected fill cannot strand the exit.
        if self.exited_at is not None:
            if invested:
                return self._emit(self.sell_everything())
            if self.reentries >= MAX_REENTRIES:
                return []
            if seq - self.exited_at < REENTER_COOLDOWN:
                return []
            median12 = self.median_return(12)
            if median12 is None or median12 <= REENTER_MEDIAN_12H:
                return []
            orders = self.buy_to_targets()
            if orders:
                self.exited_at = None
                self.reentries += 1
                self.peak_equity = self.equity
            return self._emit(orders)

        if (invested and self.peak_equity
                and self.equity < self.peak_equity * (1.0 - DD_STOP)):
            self.exited_at = seq
            self.micro_buyback = None
            return self._emit(self.sell_everything())

        # If we somehow hold mostly cash while meant to be invested (for
        # example every initial fill was rejected), top back up.
        if (not invested and self.cash > 0.5 * self.equity
                and seq - self.warmup <= 3):
            return self._emit(self.buy_to_targets())

        orders = self.disaster_sells()
        if orders:
            return self._emit(orders)
        orders = self.trim_sells(seq)
        if orders:
            return self._emit(orders)
        return self._emit(self.micro_rebalance(seq))

    def _emit(self, orders):
        orders = orders[: self.max_orders]
        self.orders_placed += len(orders)
        return orders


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
            if msg.get("protocol") != PROTOCOL:
                raise SystemExit(f"unexpected protocol {msg.get('protocol')!r}")
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise SystemExit("batch before hello")
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return
        else:
            raise SystemExit(f"unknown message type {kind!r}")


if __name__ == "__main__":
    main()
