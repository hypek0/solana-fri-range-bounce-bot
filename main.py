# Causal hourly Solana washout entries hold capped long sleeves for 24 bars.
"""A stdlib-only paper-trading bot for the bars-replay/v1 JSON-lines protocol."""

import json
import math
import sys


LOOKBACK = 24
DIP_THRESHOLD = 0.05
HOLD_BARS = 24
SLEEVE_WEIGHT = 0.24
TRADE_THRESHOLD = 0.01
MAX_ASSET_WEIGHT = 0.24


class Bot:
    """Tracks bar closes and overlapping event-driven washout sleeves."""

    def __init__(self, hello):
        self.hello = hello
        self.symbols = [item["symbol"] for item in hello.get("symbols", [])]
        self.symbol_info = {item["symbol"]: item for item in hello.get("symbols", [])}
        self.price_scales = {
            symbol: int(self.symbol_info[symbol].get("price_scale", 0))
            for symbol in self.symbols
        }
        self.qty_scales = {
            symbol: int(self.symbol_info[symbol].get("qty_scale", 0))
            for symbol in self.symbols
        }
        self.quote_scale = int(hello.get("capital", {}).get("quote_scale", 0))
        self.caps = hello.get("caps", {})
        self.max_orders = max(0, int(self.caps.get("max_orders_per_bar", 0)))
        self.warmup_bars = int(hello.get("warmup_bars", 0))
        self.min_notional = int(
            hello.get("fees", {}).get("min_notional_quote_units", 0)
        )
        self.closes = {symbol: [] for symbol in self.symbols}
        self.raw_closes = {symbol: [] for symbol in self.symbols}
        self.active_sleeves = []
        self.client_counter = 0

    def record_bars(self, bars):
        """Append each supplied close in hello symbol order where available."""
        latest_raw = {}
        for bar in bars:
            symbol = bar.get("symbol")
            if symbol not in self.raw_closes:
                continue
            raw = int(bar["c"])
            scale = self.price_scales[symbol]
            self.raw_closes[symbol].append(raw)
            self.closes[symbol].append(raw / (10 ** scale))
            latest_raw[symbol] = raw
        return latest_raw

    @staticmethod
    def dip_score(values, newest_offset=0):
        """Return the lookback log-fall score, or None before enough bars."""
        needed = LOOKBACK + 1 + newest_offset
        if len(values) < needed:
            return None
        latest = values[-1 - newest_offset]
        earlier = values[-(LOOKBACK + 1) - newest_offset]
        if latest <= 0 or earlier <= 0:
            return None
        return -math.log(latest / earlier)

    def update_sleeves(self, seq):
        """Expire old sleeves, then add only fresh threshold crossings."""
        self.active_sleeves = [
            sleeve for sleeve in self.active_sleeves if sleeve[1] > seq
        ]
        for symbol in self.symbols:
            values = self.closes[symbol]
            score = self.dip_score(values)
            if score is None or score < DIP_THRESHOLD:
                continue
            previous = self.dip_score(values, newest_offset=1)
            if previous is None or previous < DIP_THRESHOLD:
                self.active_sleeves.append(
                    (symbol, seq + HOLD_BARS, SLEEVE_WEIGHT)
                )

    def target_weights(self):
        weights = {symbol: 0.0 for symbol in self.symbols}
        for symbol, _exit_seq, weight in self.active_sleeves:
            weights[symbol] += weight
        for symbol in self.symbols:
            weights[symbol] = min(weights[symbol], MAX_ASSET_WEIGHT)
        total = sum(weights.values())
        if total > 0.95:
            factor = 0.95 / total
            weights = {symbol: weight * factor for symbol, weight in weights.items()}
        return weights

    def position_map(self, account):
        return {
            item.get("symbol"): int(item.get("qty", "0"))
            for item in account.get("positions", [])
        }

    def position_value(self, symbol, qty_raw, latest_raw):
        if qty_raw <= 0 or symbol not in latest_raw:
            return 0
        numerator = qty_raw * latest_raw[symbol] * (10 ** self.quote_scale)
        denominator = 10 ** (self.qty_scales[symbol] + self.price_scales[symbol])
        return numerator // denominator

    def new_client_id(self):
        self.client_counter += 1
        return "washout-{}".format(self.client_counter)

    def trade(self, seq, account, latest_raw):
        if seq < self.warmup_bars or not latest_raw:
            return []
        equity = int(account.get("equity_quote_units", 0))
        cash_budget = int(account.get("cash_quote_units", 0))
        if equity <= 0:
            return []
        weights = self.target_weights()
        quantities = self.position_map(account)
        diffs = {}
        values = {}
        for symbol in self.symbols:
            value = self.position_value(
                symbol, quantities.get(symbol, 0), latest_raw
            )
            values[symbol] = value
            target_value = int(weights[symbol] * equity)
            diffs[symbol] = target_value - value

        orders = []
        threshold = TRADE_THRESHOLD * equity
        for symbol in self.symbols:
            if len(orders) >= self.max_orders:
                break
            diff = diffs[symbol]
            held = quantities.get(symbol, 0)
            if diff >= 0 or diff >= -threshold or held <= 0:
                continue
            if weights[symbol] == 0:
                sell_qty = held
            else:
                price_raw = latest_raw[symbol]
                numerator = int(-diff) * (10 ** (
                    self.qty_scales[symbol] + self.price_scales[symbol]
                ))
                denominator = price_raw * (10 ** self.quote_scale)
                sell_qty = min(held, numerator // denominator) if denominator else 0
            notional = self.position_value(symbol, sell_qty, latest_raw)
            if sell_qty <= 0 or notional < self.min_notional:
                continue
            orders.append({
                "side": "sell",
                "client_id": self.new_client_id(),
                "symbol": symbol,
                "qty": str(sell_qty),
                "max_slippage_bps": 10000,
            })

        for symbol in self.symbols:
            if len(orders) >= self.max_orders:
                break
            diff = diffs[symbol]
            if diff <= threshold:
                continue
            notional = diff
            position_cap = int(0.245 * equity)
            remaining_capacity = max(0, position_cap - values[symbol])
            notional = min(notional, remaining_capacity)
            if notional < self.min_notional or notional > cash_budget:
                continue
            orders.append({
                "side": "buy",
                "client_id": self.new_client_id(),
                "symbol": symbol,
                "notional_quote_units": str(notional),
                "max_slippage_bps": 10000,
            })
            cash_budget -= notional
        return orders

    def handle_batch(self, message):
        seq = message.get("seq")
        try:
            latest_raw = self.record_bars(message.get("bars", []))
            self.update_sleeves(int(seq))
            orders = self.trade(int(seq), message.get("account", {}), latest_raw)
        except Exception:
            orders = []
        return {"type": "reply", "seq": seq, "orders": orders}


def emit(message):
    sys.stdout.write(json.dumps(message, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def main():
    bot = None
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        kind = message.get("type")
        if kind == "hello":
            bot = Bot(message)
        elif kind == "batch":
            if bot is None:
                emit({"type": "reply", "seq": message.get("seq"), "orders": []})
            else:
                emit(bot.handle_batch(message))
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
