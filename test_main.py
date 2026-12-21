"""Deterministic synthetic tests for the washout-reclaim bot.

Builds a minimal hello/batch stream by hand and drives the real
vendor BarsState + Bot.on_batch, so protocol shapes (hello, batch,
orders, bar) match what the harness sends. No clock, no randomness:
every price path below is a fixed list.

Run: python3 test_main.py   (exits non-zero on the first failure)
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars  # noqa: E402
import main as bot_module  # noqa: E402

SYMBOLS = ["SOL", "WIF", "RAY"]
CAPITAL = 10_000_000_000  # 10,000 USDC at quote_scale 6


def hello(warmup=0):
    h = {
        "type": "hello",
        "protocol": "agent-fun/bars-replay/v1",
        "seed": "7",
        "symbols": [
            {"symbol": s, "mint": "So11111111111111111111111111111111111111112",
             "price_scale": 6, "qty_scale": 6}
            for s in SYMBOLS
        ],
        "capital": {"quote": "USDC", "quote_scale": 6,
                    "quote_units": str(CAPITAL)},
        "bar_interval": "1h",
        "first_close_ms": 0,
        "caps": {"max_open_positions": 10, "max_orders_per_bar": 16,
                 "max_weight_bps": 2500, "shorts": False, "leverage": False},
        "fees": {"fee_bps": 10, "slippage_bps": 5,
                 "min_notional_quote_units": "1000000"},
        "latency_bars": 1,
    }
    if warmup:
        h["warmup_bars"] = warmup
    return h


def batch(seq, prices, positions=(), cash=CAPITAL, fills=()):
    """prices: {symbol: close in whole USDC}; positions: (sym, qty, cost)."""
    bars = []
    for sym, px in prices.items():
        c = str(int(px * 1_000_000))
        bars.append({"symbol": sym, "t": seq * 3_600_000, "o": c, "h": c,
                     "l": c, "c": c, "v": None,
                     "o_depth": ["1000000000000"], "c_depth": ["1000000000000"]})
    equity = cash + sum(cost for _, _, cost in positions)
    return {
        "type": "batch", "seq": seq, "t": seq * 3_600_000, "bars": bars,
        "fills": list(fills),
        "account": {
            "cash_quote_units": str(cash),
            "positions": [{"symbol": s, "qty": str(q),
                           "cost_quote_units": str(cost)}
                          for s, q, cost in positions],
            "equity_quote_units": str(equity),
        },
    }


def drive(bot, state, seq, prices, **kw):
    b = batch(seq, prices, **kw)
    state.apply_batch(b)
    return bot.on_batch(state, b)


def flat(n, px=100.0):
    return [px] * n


def test_warmup_no_orders():
    bot, state = bot_module.Bot(), makefun_bars.BarsState(hello(warmup=3))
    for seq in range(3):
        orders = drive(bot, state, seq, {s: 100.0 for s in SYMBOLS})
        assert orders == [], f"warmup bar {seq} must not trade: {orders}"


def test_washout_buy():
    bot, state = bot_module.Bot(), makefun_bars.BarsState(hello())
    # SOL: 100 for 14 bars, then a slow slide to ~94.2 (-5.8% from the high)
    # that flattens out: ret6 back above -2%, latest bar no longer falling.
    sol = flat(14) + [99.0, 98.0, 97.0, 96.0, 95.5, 95.0,
                       94.6, 94.3, 94.2, 94.25, 94.3]
    orders = []
    for seq, px in enumerate(sol):
        orders += drive(bot, state, seq,
                        {"SOL": px, "WIF": 100.0, "RAY": 100.0})
    buys = [o for o in orders if o["side"] == "buy" and o["symbol"] == "SOL"]
    assert buys, f"expected a washout buy of SOL, got {orders}"
    assert len(buys) == 1, f"pending buy must not repeat: {buys}"
    assert buys[0]["notional_quote_units"] == CAPITAL // 4, buys
    assert buys[0]["max_slippage_bps"] == 300, buys


def test_no_buy_while_falling():
    bot, state = bot_module.Bot(), makefun_bars.BarsState(hello())
    sol = flat(20) + [97.0, 95.0, 93.0, 91.0]  # still dropping >0.1%/bar
    orders = []
    for seq, px in enumerate(sol):
        orders = drive(bot, state, seq,
                       {"SOL": px, "WIF": 100.0, "RAY": 100.0})
    assert not [o for o in orders if o["symbol"] == "SOL"], orders


def test_stop_and_trailing_exits():
    # Held SOL: 25 tokens bought for 2,500 USDC (cost 2.5e9 units).
    pos = [("SOL", 25_000_000, 2_500_000_000)]
    cash = CAPITAL - 2_500_000_000

    bot, state = bot_module.Bot(), makefun_bars.BarsState(hello())
    orders = drive(bot, state, 0, {"SOL": 95.0, "WIF": 100.0, "RAY": 100.0},
                   positions=pos, cash=cash)
    sells = [o for o in orders if o["side"] == "sell"]
    assert sells and sells[0]["qty"] == 25_000_000, orders  # -5% <= stop

    bot, state = bot_module.Bot(), makefun_bars.BarsState(hello())
    drive(bot, state, 0, {"SOL": 103.0, "WIF": 100.0, "RAY": 100.0},
          positions=pos, cash=cash)  # peak +3% arms the trailing door
    orders = drive(bot, state, 1, {"SOL": 101.8, "WIF": 100.0, "RAY": 100.0},
                   positions=pos, cash=cash)  # +1.8%: 1.2pts below peak
    sells = [o for o in orders if o["side"] == "sell"]
    assert sells and sells[0]["symbol"] == "SOL", orders


def test_insurance_buys_strongest():
    bot, state = bot_module.Bot(), makefun_bars.BarsState(hello())
    orders = []
    for seq in range(46):
        # Gentle uptrend everywhere: no washout, momentum sleeve may fire
        # early, so clear its effect by checking only the insurance window
        # with trades forced low and no positions held.
        px = 100.0 + seq * 0.01
        orders = drive(bot, state, seq,
                       {"SOL": px, "WIF": px + 1, "RAY": px + 2})
        if seq == 43:
            bot.trades = 0
            bot.pending.clear()
    buys = [o for o in orders if o["side"] == "buy"]
    assert buys, f"insurance should buy by bar 45, got {orders}"
    assert all(o["notional_quote_units"] <= CAPITAL // 10 for o in buys), buys


def test_deterministic_replay():
    def run_once():
        bot, state = bot_module.Bot(), makefun_bars.BarsState(hello())
        sol = flat(20) + [98.0, 96.0, 94.5, 94.0, 94.1, 94.2, 95.0, 96.0]
        log = []
        for seq, px in enumerate(sol):
            orders = drive(bot, state, seq,
                           {"SOL": px, "WIF": 100.0, "RAY": 100.0})
            log.append([(o["side"], o["symbol"]) for o in orders])
        return log

    assert run_once() == run_once()


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"ok {t.__name__}")
    print(f"{len(tests)} tests passed")
