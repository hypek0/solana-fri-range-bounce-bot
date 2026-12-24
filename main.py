# Favor low-in-range bounces, and clear sells before placing buys.
"""Paper-trading range-position bounce over the bars-replay/v1 JSONL protocol.

The strategy ranks symbols by their position in a trailing high-low range,
with lower positions preferred, and applies a mild uptrend filter. If no
scored symbol passes that filter, it ranks all scored symbols so it can still
trade. Rebalances target a small set of long positions. Sells are sent before
buys; when sells are required, buys wait until the following batch and use its
fresh account state. A peak-equity drawdown guard exits positions and halts
future trading.
"""

import json
import sys

STRATEGY_NAME = "range-position-bounce"
RANGE_WINDOW = 72
TOP_K = 2
TARGET_BPS = 2200
REBALANCE_EVERY = 12
MIN_BARS = 12
DRAWDOWN_STOP_BPS = 8200
MAX_SLIPPAGE_BPS = 1000
HISTORY_LIMIT = 200; ORDER_SEQ = [0]  # unique client_id counter across the run


def as_int(value, default=0):
    """Parse protocol integer values, including decimal strings, safely."""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def as_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return default


def positive_int(value, default=1):
    parsed = as_int(value, default)
    return parsed if parsed > 0 else default


def parse_symbol_specs(message):
    specs = {}
    symbols = message.get("symbols", [])
    if not isinstance(symbols, list):
        return specs
    for item in symbols:
        if not isinstance(item, dict):
            continue
        symbol = item.get("symbol")
        if not isinstance(symbol, str) or not symbol:
            continue
        specs[symbol] = {
            "price_scale": max(0, as_int(item.get("price_scale"), 0)),
            "qty_scale": max(0, as_int(item.get("qty_scale"), 0)),
        }
    return specs


def record_bars(history, specs, bars):
    if not isinstance(bars, list):
        return
    for bar in bars:
        if not isinstance(bar, dict):
            continue
        symbol = bar.get("symbol")
        if not isinstance(symbol, str) or not symbol:
            continue
        scale = specs.get(symbol, {}).get("price_scale", 0)
        factor = 10 ** scale
        close_raw = as_int(bar.get("c"), 0)
        high_raw = as_int(bar.get("h"), close_raw)
        low_raw = as_int(bar.get("l"), close_raw)
        close = close_raw / factor
        high = high_raw / factor
        low = low_raw / factor
        item = {"high": high, "low": low, "close": close}
        history.setdefault(symbol, []).append(item)
        if len(history[symbol]) > HISTORY_LIMIT:
            del history[symbol][:-HISTORY_LIMIT]


def parse_positions(account):
    positions = {}
    raw = account.get("positions", []) if isinstance(account, dict) else []
    if not isinstance(raw, list):
        return positions
    for position in raw:
        if not isinstance(position, dict):
            continue
        symbol = position.get("symbol")
        if not isinstance(symbol, str) or not symbol:
            continue
        qty = as_int(position.get("qty"), 0)
        if qty:
            positions[symbol] = qty
    return positions


def position_value(qty, close_raw, price_scale, qty_scale, quote_scale):
    denominator = 10 ** (max(0, qty_scale) + max(0, price_scale))
    if denominator <= 0:
        return 0
    return qty * close_raw * (10 ** max(0, quote_scale)) // denominator


def score_symbol(symbol, rows):
    """Return range position for an adequately warmed-up symbol, else None."""
    if len(rows) < MIN_BARS:
        return None
    window = rows[-min(RANGE_WINDOW, len(rows)):]
    lows = [row["low"] for row in window]
    highs = [row["high"] for row in window]
    closes = [row["close"] for row in window]
    low = min(lows)
    high = max(highs)
    close = closes[-1]
    span = high - low
    range_pos = (close - low) / span if span else 0.5
    first_close = closes[0]
    window_return = close / first_close - 1.0 if first_close else 0.0
    mean_close = sum(closes) / len(closes) if closes else close
    passes = window_return > -0.10 or close > mean_close * 0.97
    return {"symbol": symbol, "range_pos": range_pos, "passes": passes}


def choose_targets(history):
    scored = []
    for symbol in sorted(history):
        score = score_symbol(symbol, history[symbol])
        if score is not None:
            scored.append(score)
    passing = [score for score in scored if score["passes"]]
    # If the filter rejects every symbol, rank the full scored universe.
    candidates = passing if passing else scored
    candidates.sort(key=lambda item: (item["range_pos"], item["symbol"]))
    return [item["symbol"] for item in candidates[:TOP_K]]


def buy_order(client_number, symbol, notional):
    return {
        "side": "buy",
        "client_id": "o" + str(ORDER_SEQ.__setitem__(0, ORDER_SEQ[0] + 1) or ORDER_SEQ[0]),
        "symbol": symbol,
        "notional_quote_units": str(int(notional)),
        "max_slippage_bps": MAX_SLIPPAGE_BPS,
    }


def sell_order(client_number, symbol, qty):
    return {
        "side": "sell",
        "client_id": "o" + str(ORDER_SEQ.__setitem__(0, ORDER_SEQ[0] + 1) or ORDER_SEQ[0]),
        "symbol": symbol,
        "qty": str(int(qty)),
        "max_slippage_bps": MAX_SLIPPAGE_BPS,
    }


def latest_raw_close(history, symbol, scale):
    rows = history.get(symbol, [])
    if not rows:
        return 0
    return int(round(rows[-1]["close"] * (10 ** max(0, scale))))


def make_sells(targets, positions, history, specs, quote_scale, min_notional):
    target_set = set(targets)
    sells = []
    for symbol in sorted(positions):
        qty = positions[symbol]
        if qty <= 0:
            continue
        spec = specs.get(symbol, {})
        price_scale = spec.get("price_scale", 0)
        qty_scale = spec.get("qty_scale", 0)
        close_raw = latest_raw_close(history, symbol, price_scale)
        value = position_value(qty, close_raw, price_scale, qty_scale, quote_scale)
        if symbol not in target_set:
            if value >= min_notional:
                sells.append((symbol, qty))
            continue
        desired_placeholder = 0
        # Trimming is completed by make_rebalance_sells, which knows equity.
        if desired_placeholder:
            sells.append((symbol, qty))
    return sells


def rebalance_sells(targets, positions, history, specs, equity, quote_scale,
                    target_bps, min_notional, order_cap):
    target_set = set(targets)
    sells = []
    for symbol in sorted(positions):
        qty = positions[symbol]
        if qty <= 0:
            continue
        spec = specs.get(symbol, {})
        price_scale = spec.get("price_scale", 0)
        qty_scale = spec.get("qty_scale", 0)
        close_raw = latest_raw_close(history, symbol, price_scale)
        if close_raw <= 0:
            continue
        value = position_value(qty, close_raw, price_scale, qty_scale, quote_scale)
        full_exit = symbol not in target_set
        desired = equity * target_bps // 10000
        should_trim = symbol in target_set and value > desired * 115 // 100
        if full_exit:
            if value >= min_notional:
                sells.append((symbol, qty))
        elif should_trim:
            excess = value - desired
            sell_qty = min(qty, excess * qty // value if value else 0)
            if sell_qty > 0 and position_value(sell_qty, close_raw, price_scale,
                                                qty_scale, quote_scale) >= min_notional:
                sells.append((symbol, sell_qty))
    return sells[:order_cap]


def make_buys(targets, positions, history, specs, equity, cash, quote_scale,
              target_bps, max_weight_bps, min_notional, order_cap, start_id):
    orders = []
    available = max(0, cash)
    for symbol in sorted(targets):
        if len(orders) >= order_cap:
            break
        spec = specs.get(symbol, {})
        price_scale = spec.get("price_scale", 0)
        qty_scale = spec.get("qty_scale", 0)
        close_raw = latest_raw_close(history, symbol, price_scale)
        if close_raw <= 0:
            continue
        qty = positions.get(symbol, 0)
        current = position_value(qty, close_raw, price_scale, qty_scale, quote_scale)
        desired = equity * target_bps // 10000
        weight_limit = equity * max_weight_bps // 10000
        weight_room = max(0, weight_limit - current)
        shortfall = max(0, desired - current)
        notional = min(shortfall, available, weight_room)
        if notional < min_notional:
            continue
        orders.append(buy_order(start_id + len(orders), symbol, notional))
        available -= notional
    return orders


def process_batch(message, state):
    seq = as_int(message.get("seq"), 0)
    orders = []
    try:
        record_bars(state["history"], state["specs"], message.get("bars", []))
        account = message.get("account", {})
        if not isinstance(account, dict):
            account = {}
        cash = as_int(account.get("cash_quote_units"), 0)
        equity = as_int(account.get("equity_quote_units"), cash)
        positions = parse_positions(account)
        state["peak_equity"] = max(state["peak_equity"], equity)
        if state["halted"]:
            return {"type": "reply", "seq": seq, "orders": []}
        if state["warmup_bars"] is not None and seq < state["warmup_bars"]:
            return {"type": "reply", "seq": seq, "orders": []}
        state["tradable_batches"] += 1
        caps = state["caps"]
        order_cap = max(0, as_int(caps.get("max_orders_per_bar"), 0))
        if (state["peak_equity"] > 0 and positions and
                equity * 10000 < state["peak_equity"] * DRAWDOWN_STOP_BPS):
            for symbol in sorted(positions):
                if len(orders) >= order_cap:
                    break
                if positions[symbol] > 0:
                    orders.append(sell_order(len(orders) + 1, symbol, positions[symbol]))
            state["halted"] = True
            return {"type": "reply", "seq": seq, "orders": orders}
        if state["pending_targets"] is not None:
            targets = state["pending_targets"]
            state["pending_targets"] = None
            orders = make_buys(targets, positions, state["history"], state["specs"],
                               equity, cash, state["quote_scale"], state["target_bps"],
                               state["effective_weight_bps"], state["min_notional"],
                               order_cap, 1)
            return {"type": "reply", "seq": seq, "orders": orders}
        if (state["tradable_batches"] - 1) % REBALANCE_EVERY != 0:
            return {"type": "reply", "seq": seq, "orders": []}
        targets = choose_targets(state["history"])
        if not targets:
            return {"type": "reply", "seq": seq, "orders": []}
        sells = rebalance_sells(targets, positions, state["history"], state["specs"],
                                equity, state["quote_scale"], state["target_bps"],
                                state["min_notional"], order_cap)
        for symbol, qty in sells:
            orders.append(sell_order(len(orders) + 1, symbol, qty))
        if orders:
            state["pending_targets"] = targets
        else:
            orders = make_buys(targets, positions, state["history"], state["specs"],
                               equity, cash, state["quote_scale"], state["target_bps"],
                               state["effective_weight_bps"], state["min_notional"],
                               order_cap, 1)
    except Exception:
        orders = []
    return {"type": "reply", "seq": seq, "orders": orders}


def new_state(hello):
    capital = hello.get("capital", {})
    if not isinstance(capital, dict):
        capital = {}
    caps = hello.get("caps", {})
    if not isinstance(caps, dict):
        caps = {}
    fees = hello.get("fees", {})
    if not isinstance(fees, dict):
        fees = {}
    max_weight = max(0, as_int(caps.get("max_weight_bps"), 0))
    return {
        "specs": parse_symbol_specs(hello),
        "history": {},
        "quote_scale": max(0, as_int(capital.get("quote_scale"), 0)),
        "caps": caps,
        "target_bps": TARGET_BPS,
        "effective_weight_bps": max(0, min(TARGET_BPS, max_weight - 100)),
        "min_notional": max(0, as_int(fees.get("min_notional_quote_units"), 1000000)),
        "warmup_bars": (as_int(hello.get("warmup_bars"), 0)
                         if "warmup_bars" in hello else None),
        "peak_equity": 0,
        "halted": False,
        "tradable_batches": 0,
        "pending_targets": None,
    }


def main():
    state = None
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(message, dict):
            continue
        message_type = message.get("type")
        if message_type == "hello":
            state = new_state(message)
        elif message_type == "done":
            return
        elif message_type == "batch":
            if state is None:
                state = new_state({})
            reply = process_batch(message, state)
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
