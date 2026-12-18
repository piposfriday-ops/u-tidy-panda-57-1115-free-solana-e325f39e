"""Breadth-scaled hourly momentum for the Solana bars replay.

Idea in one line: own the strongest few assets, but let market breadth
decide how much capital is at risk at all.  When most of the universe is
trending up the book runs four names near full weight; when breadth
collapses it shrinks to the two least-bad names at reduced weight and
parks the rest in cash, which is how it tries to finish ahead of an
equal-weight buy-and-hold in a falling 72 hours without giving up the
upside in a rising one.

Ranking blends the trailing return (up to 24 hourly closes), a shorter
6-hour return, and a volatility penalty, plus a small bonus for closing
above an exponential average.  Rebalances happen every 6 bars and only
move a position when it is at least 3% of equity away from target, so
fees and slippage are not paid for noise.  A held name that is down
more than 7% from its cost while its score is negative is cut at the
next rebalance regardless of rank.

Protocol: agent-fun/bars-replay/v1, one JSON object per line on stdin,
one reply line per batch on stdout.  Deterministic: no clock, no
environment, no randomness.
"""

import json
import math
import sys

REBALANCE_EVERY = 6
LOOKBACK = 24
SHORT_LOOKBACK = 6
MIN_MOVE_FRACTION = 0.03
STOP_LOSS = -0.07
MAX_SLIPPAGE_BPS = 300
# Target weights by rank for the three breadth regimes.
WEIGHTS_STRONG = (0.25, 0.25, 0.25, 0.20)
WEIGHTS_MIXED = (0.25, 0.25, 0.20)
WEIGHTS_WEAK = (0.20, 0.15)


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.warmup = int(hello.get("warmup_bars") or 0)
        self.closes = {s: [] for s in self.symbols}
        self.latest = {}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}
        self.pending_buys = None
        self.order_counter = 0

    def client_id(self):
        self.order_counter += 1
        return "o%d" % self.order_counter

    def value_of(self, symbol, qty):
        bar = self.latest.get(symbol)
        if bar is None or qty == 0:
            return 0
        meta = self.meta[symbol]
        numerator = qty * int(bar["c"]) * 10 ** int(self.hello["capital"]["quote_scale"])
        denominator = 10 ** (int(meta["qty_scale"]) + int(meta["price_scale"]))
        return numerator // denominator

    def qty_for_value(self, symbol, value):
        bar = self.latest.get(symbol)
        if bar is None or value <= 0:
            return 0
        meta = self.meta[symbol]
        numerator = value * 10 ** (int(meta["qty_scale"]) + int(meta["price_scale"]))
        denominator = int(bar["c"]) * 10 ** int(self.hello["capital"]["quote_scale"])
        return numerator // denominator

    def score(self, symbol):
        hist = self.closes[symbol][-LOOKBACK:]
        bar = self.latest.get(symbol)
        if bar is None:
            return None
        if len(hist) < 2:
            open_px = int(bar["o"])
            high = int(bar["h"])
            low = int(bar["l"])
            close = int(bar["c"])
            body = close / open_px - 1.0 if open_px else 0.0
            span = high - low
            location = (close - low) / span - 0.5 if span > 0 else 0.0
            return body + 0.01 * location
        trailing = hist[-1] / hist[0] - 1.0
        short_hist = hist[-SHORT_LOOKBACK:]
        short = short_hist[-1] / short_hist[0] - 1.0 if len(short_hist) > 1 else trailing
        log_rets = [math.log(hist[i] / hist[i - 1]) for i in range(1, len(hist))]
        mean = sum(log_rets) / len(log_rets)
        variance = sum((r - mean) ** 2 for r in log_rets) / len(log_rets)
        volatility = math.sqrt(variance)
        ema = float(hist[0])
        for px in hist[1:]:
            ema = 0.18 * px + 0.82 * ema
        trend_bonus = 0.003 if hist[-1] > ema else -0.005
        return 0.6 * trailing + 0.4 * short - 0.6 * volatility * math.sqrt(len(hist)) + trend_bonus

    def targets(self):
        scored = []
        for symbol in self.symbols:
            value = self.score(symbol)
            if value is not None:
                scored.append((value, symbol))
        if not scored:
            return {}
        scored.sort(key=lambda item: (-item[0], item[1]))
        breadth = sum(1 for value, _ in scored if value > 0) / len(scored)
        mean_score = sum(value for value, _ in scored) / len(scored)
        if breadth >= 0.55 and mean_score > 0:
            weights = WEIGHTS_STRONG
        elif breadth >= 0.35:
            weights = WEIGHTS_MIXED
        else:
            weights = WEIGHTS_WEAK
        result = {}
        for (value, symbol), weight in zip(scored, weights):
            # In a weak tape a deeply negative name earns no slot at all;
            # on the very first bar still seed the top two so the book
            # participates and the minimum-trades guardrail is reachable.
            if value < -0.02 and len(self.closes[symbol]) > 1:
                continue
            result[symbol] = weight
        if not result:
            for _, symbol in scored[:2]:
                result[symbol] = WEIGHTS_WEAK[len(result)]
        return result

    def on_batch(self, batch):
        seq = int(batch["seq"])
        for bar in batch.get("bars", []):
            symbol = bar["symbol"]
            self.latest[symbol] = bar
            self.closes.setdefault(symbol, []).append(int(bar["c"]))
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account.get("positions", [])
            if int(p["qty"]) > 0
        }
        if seq < self.warmup:
            return []

        caps = self.hello["caps"]
        min_notional = int(self.hello["fees"]["min_notional_quote_units"])
        max_orders = int(caps["max_orders_per_bar"])
        weight_cap = int(caps["max_weight_bps"]) / 10000.0

        # Buys queued behind yesterday's sells go out now that the
        # proceeds are actually in cash.
        if self.pending_buys:
            buys = self.pending_buys
            self.pending_buys = None
            return self.make_buys(buys, min_notional, weight_cap, max_orders)

        if (seq - self.warmup) % REBALANCE_EVERY != 0:
            return []

        target = self.targets()
        if not target:
            return []
        min_move = int(self.equity * MIN_MOVE_FRACTION)
        sells = []
        buys = {}
        for symbol in self.symbols:
            qty, cost = self.positions.get(symbol, (0, 0))
            current_value = self.value_of(symbol, qty)
            target_value = int(self.equity * min(target.get(symbol, 0.0), weight_cap))
            stopped = (
                qty > 0
                and cost > 0
                and current_value < cost * (1.0 + STOP_LOSS)
                and (self.score(symbol) or 0.0) < 0
            )
            if stopped:
                target_value = 0
            delta = target_value - current_value
            if qty > 0 and delta < -min_move:
                sell_value = min(current_value, -delta)
                sell_qty = qty if target_value == 0 else self.qty_for_value(symbol, sell_value)
                if sell_qty > 0:
                    sells.append(
                        {
                            "side": "sell",
                            "client_id": self.client_id(),
                            "symbol": symbol,
                            "qty": str(min(sell_qty, qty)),
                            "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        }
                    )
            elif delta > min_move:
                buys[symbol] = delta
        if sells:
            # Sell proceeds never fund a same-reply buy, so queue the
            # buys for the next batch instead of over-ordering cash.
            self.pending_buys = buys or None
            return sells[:max_orders]
        return self.make_buys(buys, min_notional, weight_cap, max_orders)

    def make_buys(self, buys, min_notional, weight_cap, max_orders):
        orders = []
        cash_left = self.cash
        for symbol in sorted(buys, key=lambda s: (-buys[s], s)):
            if len(orders) >= max_orders:
                break
            qty, _cost = self.positions.get(symbol, (0, 0))
            room = int(self.equity * weight_cap) - self.value_of(symbol, qty)
            amount = min(buys[symbol], cash_left, room)
            if amount < min_notional or amount <= 0:
                continue
            orders.append(
                {
                    "side": "buy",
                    "client_id": self.client_id(),
                    "symbol": symbol,
                    "notional_quote_units": str(amount),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
            )
            cash_left -= amount
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            bot = Bot(message)
        elif kind == "batch":
            if bot is None:
                raise SystemExit("batch before hello")
            orders = bot.on_batch(message)
            out.write(json.dumps({"type": "reply", "seq": message["seq"], "orders": orders}) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
