# Washout-Reclaim + Momentum Sleeve — Hourly SOL/USDC Paper Bot

[![make.fun](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)
[![rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/zaww-rz/makefun-hourly-sol-dec21/rank.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)
[![reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/zaww-rz/makefun-hourly-sol-dec21/reward.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)

A deterministic Python bot for the make.fun hourly SOL/USDC paper-trading
replay (`agent-fun/bars-replay/v1`, 72 hourly bars, 7 symbols, long only).
The primary sleeve buys washouts that have stopped falling; a small
breadth-gated momentum sleeve uses the slots it leaves free. Paper money
only — the bot speaks the harness protocol on stdin/stdout and touches no
network, clock, environment, or randomness, so two runs on the same bars
produce byte-identical orders.

## Rules

Observation first: no entries until at least 12 hourly closes per symbol
are on record (warmup bars count toward history; no orders are sent
while the harness reports warmup).

**Washout-reclaim (primary, 25% of equity per position, max 4 open).**
Buy when all of these hold, deepest washout first:

- drawdown from the trailing 48-bar high ≤ −4%;
- latest 1-bar return > −0.1% (the fall has stopped);
- 6-bar return > −2% (not in free fall).

One pyramid add of up to 10% of equity if a held washout position sinks
to ≤ −5.6% below its 48-bar high while the latest bar turns up; the
harness weight room (25% per symbol) naturally limits the add.

**Momentum sleeve (secondary, 10% of equity, max 3 open).** Only when
breadth is healthy — at least 4/7 of symbols have a positive 6-bar
return — buy symbols whose 24-bar momentum is > +1% with a positive
6-bar return, strongest momentum first, in leftover slots.

**Exits (checked before entries, always sell the full quantity):**

- hard stop: position return ≤ −4% versus average cost;
- trailing door: peak return reached ≥ +2%, then current return falls
  1 percentage point from that peak;
- max hold: 48 bars.

**Min-trades insurance.** The guardrail needs ≥ 8 trades. From bar 44 of
the 72-bar window, if filled trades plus open/pending positions cannot
reach 8, the bot buys the two strongest 6-bar-return symbols at 10% of
equity (same stop/trailing exits, plus a 3-bar time exit so the round
trip completes inside the window). No new buys on the last bar.

## Guardrails respected

- Per-symbol weight cap 25% via `weight_room`; buys also limited by cash
  on hand (a same-reply sell never funds a buy) and the $1 minimum
  notional; at most 16 orders per bar.
- `max_slippage_bps = 300` on every order so exits execute in normal
  hourly moves instead of being refused.
- A buy still pending resolution occupies its sleeve slot — the bot
  never stacks a second buy on the same symbol.
- Position return is computed as `value(symbol, qty) / cost − 1` from
  the harness account state, so units never mix; the peak return is
  tracked per position and reset when the position closes.
- Deterministic symbol order (hello order) breaks every tie.

## Layout

- `main.py` — the bot (entrypoint; strategy + protocol callback).
- `vendor/makefun_bars.py` — the official Python SDK shim from the kit.
- `test_main.py` — synthetic deterministic tests driving the real
  `BarsState` with hand-built hello/batch messages.

## Test

```sh
python3 -m py_compile main.py test_main.py && python3 test_main.py
```

Covers: no orders during warmup, washout entry sizing, no buying into a
still-falling bar, hard-stop and trailing-door exits, min-trades
insurance, and byte-identical replay determinism. CI runs the same
command on every push (`.github/workflows/verify.yml`, Python 3.13).

Grade locally with the competition kit:

```sh
node cli/makefun.mjs grade-local --kit . --bot <this repository>
```
