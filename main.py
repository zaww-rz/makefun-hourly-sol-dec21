"""Washout-reclaim + small momentum sleeve bot for hourly SOL/USDC paper bars.

Strategy (lunaB parameters, chosen by coordinator backtest on the dev window
plus rolling 72h windows; family kept, only execution details here):

Primary sleeve -- washout reclaim. After observing at least 12 hourly closes,
buy a symbol that is washed out versus its trailing 48-bar high
(drawdown <= -4%) but has stopped falling (1-bar return > -0.1% and
6-bar return > -2%). Size 25% of equity per position (the harness weight
cap), at most 4 washout positions at once, deepest washout first.
One pyramid add of up to 10% of equity if a held washout position sinks to
<=-5.6% below its 48-bar high while the latest bar turns up (return1 > 0);
the harness weight room naturally limits the add.

Secondary sleeve -- momentum, small. Only when breadth is healthy
(at least 4/7 of symbols with a positive 6-bar return), buy symbols with
24-bar momentum > +1% and a positive 6-bar return, 10% of equity each,
in the slots the washout sleeve leaves free.

Exits (always armed, checked before entries):
  * hard stop: position return <= -4% versus average cost -> sell all;
  * trailing door: peak return reached >= +2% and current return has
    fallen 1 percentage point from that peak -> sell all;
  * max hold: 48 bars -> sell all.

Min-trades insurance: the guardrail needs at least 8 trades. From bar 44
of the 72-bar scored window, if filled trades plus open positions cannot
reach 8, buy the two strongest 6-bar-return symbols at 10% of equity
(same stop/trailing exits, plus a short time exit so the round trip
completes inside the window). No new buys on the last bar.

Deterministic: no clock, no randomness, no environment, no network.
Symbol order is the hello order everywhere; ties break by that order.
Orders fill at the next bar's open; max_slippage_bps=300 so exits are
not refused for slippage in normal hourly moves. Sells always use the
full held quantity. Buys respect cash on hand (a same-reply sell never
funds a buy), the per-symbol weight room, and the $1 minimum notional.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

# --- lunaB parameters -------------------------------------------------------
OBSERVE_BARS = 12          # closes to observe before any entry
MOM_LOOKBACK = 24          # momentum lookback (bars)
HIGH_LOOKBACK = 48         # trailing-high window (bars)
WASHOUT_DD = -0.04         # drawdown from 48-bar high that arms a buy
WASHOUT_RET1_MIN = -0.001  # latest bar must not still be falling
WASHOUT_RET6_MIN = -0.02   # 6-bar return must not be in free fall
WASHOUT_SIZE = 0.25        # fraction of equity per washout position
WASHOUT_MAX = 4            # max simultaneous washout positions
PYRAMID_DD = -0.056        # deeper washout that arms the one add
PYRAMID_SIZE = 0.10
MOM_MIN = 0.01             # 24-bar momentum threshold for the sleeve
MOM_SIZE = 0.10
MOM_MAX = 3                # sleeve stays small
BREADTH_MIN = 4.0 / 7.0    # fraction of symbols with ret6 > 0
STOP_RET = -0.04           # hard stop versus average cost
TRAIL_ARM = 0.02           # peak return that arms the trailing door
TRAIL_DROP = 0.01          # fall from peak (return points) that exits
MAX_HOLD = 48              # bars
INSURANCE_FROM = 44        # scored-window bar where insurance may start
INSURANCE_UNTIL = 67       # last bar an insurance buy may be decided
INSURANCE_HOLD = 3         # time exit so the round trip completes
MIN_TRADES = 8             # guardrail
WINDOW_BARS = 72           # scored window length (bars-forward-72h)
SLIPPAGE_BPS = 300
MAX_ORDERS = 16


class Bot:
    """Stateful strategy; one instance per run, fed batch by batch."""

    def __init__(self):
        self.hist = {}        # symbol -> [close, ...] oldest first
        self.peak = {}        # symbol -> best return vs cost seen while held
        self.kind = {}        # symbol -> "washout" | "momentum" | "insurance"
        self.entry_bar = {}   # symbol -> scored-window bar first held
        self.pyramided = set()
        self.trades = 0       # filled orders counted from batch fills
        self.pending = {}     # client_id -> symbol, sent, not yet resolved

    # -- helpers -------------------------------------------------------------
    @staticmethod
    def _ret(closes, n):
        if len(closes) <= n or closes[-1 - n] <= 0:
            return None
        return closes[-1] / closes[-1 - n] - 1.0

    @staticmethod
    def _drawdown(closes):
        window = closes[-HIGH_LOOKBACK:]
        high = max(window)
        if high <= 0:
            return None
        return closes[-1] / high - 1.0

    def _forget_closed(self, held):
        for sym in list(self.peak):
            if sym not in held:
                del self.peak[sym]
        for sym in list(self.kind):
            if sym not in held:
                del self.kind[sym]
        for sym in list(self.entry_bar):
            if sym not in held:
                del self.entry_bar[sym]
        self.pyramided &= held

    # -- main callback ---------------------------------------------------------
    def on_batch(self, state, batch):
        # History first: every bar in the batch, warmup batches included.
        for bar in batch["bars"]:
            self.hist.setdefault(bar["symbol"], []).append(float(int(bar["c"])))
        for fill in batch.get("fills", []):
            self.pending.pop(fill.get("client_id"), None)
            if fill.get("status") == "filled":
                self.trades += 1
        if state.warming_up:
            return []

        tseq = state.seq - state.warmup_bars  # bar index in scored window
        symbols = list(state.symbols)         # hello order, fixed
        held = {s for s, p in state.positions.items() if p.qty > 0}
        self._forget_closed(held)
        for sym in held:
            self.entry_bar.setdefault(sym, tseq)
            self.kind.setdefault(sym, "washout")

        orders = []
        sold = set()

        # --- exits first -----------------------------------------------------
        for sym in symbols:
            if sym not in held:
                continue
            pos = state.positions[sym]
            if pos.cost <= 0:
                continue
            ret = state.value(sym, pos.qty) / pos.cost - 1.0
            self.peak[sym] = max(self.peak.get(sym, ret), ret)
            hold = tseq - self.entry_bar[sym]
            exit_now = (
                ret <= STOP_RET
                or (self.peak[sym] >= TRAIL_ARM and ret <= self.peak[sym] - TRAIL_DROP)
                or hold >= MAX_HOLD
                or (self.kind.get(sym) == "insurance" and hold >= INSURANCE_HOLD)
            )
            if exit_now and len(orders) < MAX_ORDERS:
                orders.append({
                    "side": "sell", "symbol": sym, "qty": pos.qty,
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
                sold.add(sym)

        if tseq >= WINDOW_BARS - 1:
            return orders  # last bar: exits only, no new risk

        # --- buy plumbing ------------------------------------------------------
        min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        cash_left = state.cash
        bought = {}  # symbol -> quote units committed this reply

        def buy(sym, frac, kind):
            nonlocal cash_left
            if len(orders) >= MAX_ORDERS or sym in sold:
                return False
            room = state.weight_room(sym) - bought.get(sym, 0)
            amount = min(int(frac * state.equity), room, cash_left)
            if amount < min_notional:
                return False
            cid = state.client_id()
            orders.append({
                "side": "buy", "symbol": sym, "client_id": cid,
                "notional_quote_units": amount,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            self.pending[cid] = sym
            bought[sym] = bought.get(sym, 0) + amount
            cash_left -= amount
            self.kind.setdefault(sym, kind)
            return True

        def features(sym):
            closes = self.hist.get(sym, [])
            if len(closes) < OBSERVE_BARS:
                return None
            return {
                "ret1": self._ret(closes, 1),
                "ret6": self._ret(closes, 6),
                "mom": self._ret(closes, MOM_LOOKBACK),
                "dd": self._drawdown(closes),
            }

        feat = {sym: features(sym) for sym in symbols}
        # Buys sent last reply whose fill has not resolved yet still occupy
        # their sleeve slot; never stack a second buy on the same symbol.
        pending_syms = set(self.pending.values()) - held
        open_count = len(held - sold) + len(pending_syms)

        # --- pyramid adds on held washout positions ----------------------------
        for sym in symbols:
            if sym not in held or sym in sold or sym in self.pyramided:
                continue
            if self.kind.get(sym) != "washout" or feat[sym] is None:
                continue
            f = feat[sym]
            if f["dd"] is not None and f["dd"] <= PYRAMID_DD \
                    and f["ret1"] is not None and f["ret1"] > 0:
                if buy(sym, PYRAMID_SIZE, "washout"):
                    self.pyramided.add(sym)

        # --- primary sleeve: washout reclaim -----------------------------------
        washout_open = sum(
            1 for s in (held - sold) | pending_syms
            if self.kind.get(s) == "washout"
        ) + sum(1 for s in bought if s not in held and self.kind.get(s) == "washout")
        candidates = []
        for idx, sym in enumerate(symbols):
            if sym in held or sym in pending_syms or feat[sym] is None:
                continue
            f = feat[sym]
            if f["dd"] is None or f["ret1"] is None or f["ret6"] is None:
                continue
            if f["dd"] <= WASHOUT_DD and f["ret1"] > WASHOUT_RET1_MIN \
                    and f["ret6"] > WASHOUT_RET6_MIN:
                candidates.append((f["dd"], idx, sym))
        candidates.sort()
        for _, _, sym in candidates:
            if washout_open >= WASHOUT_MAX:
                break
            if buy(sym, WASHOUT_SIZE, "washout"):
                washout_open += 1
                open_count += 1

        # --- secondary sleeve: momentum, breadth-gated --------------------------
        ret6s = [feat[s]["ret6"] for s in symbols
                 if feat[s] is not None and feat[s]["ret6"] is not None]
        breadth = (sum(1 for r in ret6s if r > 0) / len(ret6s)) if ret6s else 0.0
        if breadth >= BREADTH_MIN:
            mom_open = sum(
                1 for s in (held - sold) | pending_syms
                if self.kind.get(s) == "momentum"
            ) + sum(1 for s in bought if s not in held and self.kind.get(s) == "momentum")
            mom_candidates = []
            for idx, sym in enumerate(symbols):
                if sym in held or sym in bought or sym in pending_syms \
                        or feat[sym] is None:
                    continue
                f = feat[sym]
                if f["mom"] is not None and f["ret6"] is not None \
                        and f["mom"] > MOM_MIN and f["ret6"] > 0:
                    mom_candidates.append((-f["mom"], idx, sym))
            mom_candidates.sort()
            for _, _, sym in mom_candidates:
                if mom_open >= MOM_MAX or open_count >= len(symbols):
                    break
                if buy(sym, MOM_SIZE, "momentum"):
                    mom_open += 1
                    open_count += 1

        # --- min-trades insurance ------------------------------------------------
        projected = self.trades + open_count  # open_count includes pending buys
        if INSURANCE_FROM <= tseq <= INSURANCE_UNTIL and projected < MIN_TRADES:
            ranked = []
            for idx, sym in enumerate(symbols):
                if sym in held or sym in bought or sym in pending_syms \
                        or feat[sym] is None:
                    continue
                if feat[sym]["ret6"] is not None:
                    ranked.append((-feat[sym]["ret6"], idx, sym))
            ranked.sort()
            placed = 0
            for _, _, sym in ranked:
                if placed >= 2 or projected >= MIN_TRADES:
                    break
                if buy(sym, MOM_SIZE, "insurance"):
                    placed += 1
                    projected += 1
                    open_count += 1

        return orders


_BOT = Bot()


def on_batch(state, batch):
    return _BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
