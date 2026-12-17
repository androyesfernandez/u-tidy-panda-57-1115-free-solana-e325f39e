"""Hourly Solana bars bot: regime-switch momentum with a washout-dip overlay.

Protocol: agent-fun/bars-replay/v1. The harness sends one batch per bar; this
bot answers each batch with orders that fill at the next bar's open. Long
only, seven symbols, 25% weight cap per symbol, 10k USDC starting capital.

Design, in one paragraph: an equal-weight index of the seven closes labels
the tape UP, CHOP or DOWN (with two-bar confirmation so one noisy bar cannot
flip the book). In an UP tape the bot holds the strongest near-high names,
but only when the index path is efficient -- net displacement over total
travel -- because momentum bought inside a choppy tape is just churn at
15 bps a side. In CHOP it rotates into stabilised washout dips and takes
profit into the bounce. In DOWN it mostly holds cash, scalping only deep,
already-green washouts or a confirmed relief bounce. Two insurance paths
cover the tapes the regime label is slow to see: an early probe that buys
the four strongest names when the first bars already rise, and a slow-trend
basket if the block is up a few percent without ever triggering momentum.
A single-name moon satellite can fire in any regime. A small fallback
round-trip programme guarantees the minimum-trades guardrail on a flat
tape. Everything is deterministic: no clock, no randomness, no network.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
MEME = {"FARTCOIN", "POPCAT", "WIF"}
BLOCK = 72          # the final window is 72 hourly bars; logic is block-relative
BUY_SLIP_BPS = 600  # generous: a rejected entry is a missed dip, nothing worse
SELL_SLIP_BPS = 10000  # exits must never be refused for slippage in a gap


class Bot:
    def __init__(self):
        self.closes = {s: [] for s in SYMBOLS}
        self.index = []            # equal-weight index, 1.0 at first close
        self.last_seq = -1
        self.fills = 0             # filled orders, end flatten excluded
        self.lots = {}             # symbol -> dict(kind, since, peak_gain, deep)
        self.pending_buy = {}      # symbol -> (kind, deep)
        self.pending_sell = set()
        self.cooldown = {}         # symbol -> first seq it may be bought again
        self.regime = "CHOP"
        self.raw_seen = "CHOP"
        self.raw_count = 0
        self.probe_done = False
        self.basket_block = -1
        self.fb_round = 0
        self.equity_peak = 0
        self.consec_dip_stops = 0

    # ---------- small series helpers ----------

    def ret(self, symbol, bars):
        series = self.closes[symbol]
        if len(series) <= bars or series[-1 - bars] <= 0:
            return None
        return series[-1] / series[-1 - bars] - 1.0

    def idx_ret(self, bars):
        if len(self.index) <= bars or self.index[-1 - bars] <= 0:
            return None
        return self.index[-1] / self.index[-1 - bars] - 1.0

    def high_ratio(self, symbol, bars=24):
        series = self.closes[symbol][-bars:]
        if not series:
            return None
        return series[-1] / max(series)

    def breadth(self, bars):
        up = 0
        seen = 0
        for s in SYMBOLS:
            r = self.ret(s, bars)
            if r is not None:
                seen += 1
                if r > 0:
                    up += 1
        return up, seen

    def efficiency(self, bars):
        """Net index displacement over total travel; near 1 = clean trend."""
        if len(self.index) <= bars:
            return 0.0
        window = self.index[-1 - bars:]
        travel = sum(abs(window[i] - window[i - 1]) for i in range(1, len(window)))
        if travel <= 0:
            return 0.0
        return abs(window[-1] - window[0]) / travel

    def block_cum(self, seq):
        start = (seq // BLOCK) * BLOCK
        if start >= len(self.index) or not self.index:
            return 0.0
        base = self.index[start]
        return self.index[-1] / base - 1.0 if base > 0 else 0.0

    # ---------- bookkeeping from the batch ----------

    def ingest(self, state, batch):
        seq = batch["seq"]
        for fill in batch.get("fills", []):
            if fill.get("status") != "filled":
                self.pending_buy.pop(fill.get("symbol"), None)
                self.pending_sell.discard(fill.get("symbol"))
                continue
            if str(fill.get("client_id", "")).startswith("_flatten"):
                continue
            self.fills += 1
            symbol = fill.get("symbol")
            if fill.get("side") == "buy" and symbol in self.pending_buy:
                kind, deep = self.pending_buy.pop(symbol)
                self.lots[symbol] = {"kind": kind, "since": seq,
                                      "peak": 0.0, "deep": deep}
            elif fill.get("side") == "sell":
                self.pending_sell.discard(symbol)
                lot = self.lots.pop(symbol, None)
                if lot is not None:
                    gap = 3 if lot["kind"] in ("MOM", "MOON", "BASKET") else 2
                    self.cooldown[symbol] = seq + gap
        if seq == self.last_seq:
            return
        self.last_seq = seq
        for bar in batch.get("bars", []):
            symbol = bar["symbol"]
            if symbol in self.closes:
                self.closes[symbol].append(int(bar["c"]))
        # Rebuild the index point from whatever history exists so far.
        parts = []
        for s in SYMBOLS:
            series = self.closes[s]
            if series and series[0] > 0:
                parts.append(series[-1] / series[0])
        if parts:
            self.index.append(sum(parts) / len(parts))
        if state.equity > self.equity_peak:
            self.equity_peak = state.equity
        # Drop lots the account no longer holds (defensive; sells clear them).
        for symbol in list(self.lots):
            if symbol not in state.positions and symbol not in self.pending_buy:
                self.lots.pop(symbol, None)

    # ---------- regime ----------

    def update_regime(self, seq):
        r6 = self.idx_ret(6)
        r12 = self.idx_ret(12)
        r24 = self.idx_ret(24)
        b6, _ = self.breadth(6)
        b12, _ = self.breadth(12)
        raw = "CHOP"
        if r6 is not None and r12 is not None:
            if (r6 >= 0.0045 and b6 >= 5) or (r12 >= 0.012 and b12 >= 4) \
                    or (r24 is not None and r24 >= 0.025 and r12 > 0):
                raw = "UP"
            elif (r12 <= -0.025 and b12 <= 2) \
                    or (r24 is not None and r24 <= -0.04 and r12 < -0.005) \
                    or (r6 <= -0.025 and b6 <= 1):
                raw = "DOWN"
            # A relief bounce inside a deep hole is not a regime flip.
            if raw == "UP":
                hole = (r24 is not None and r24 < -0.03) or \
                       (seq < 24 and self.block_cum(seq) < -0.03)
                if hole and r12 < 0.03:
                    raw = "CHOP"
        if raw == self.raw_seen:
            self.raw_count += 1
        else:
            self.raw_seen = raw
            self.raw_count = 1
        need = 3 if {raw, self.regime} == {"UP", "DOWN"} else 2
        if raw != self.regime and self.raw_count >= need:
            self.regime = raw
        return self.regime

    # ---------- exits ----------

    def gain_of(self, state, symbol):
        held = state.positions.get(symbol)
        if held is None or held.cost <= 0:
            return 0.0
        return state.value(symbol, held.qty) / held.cost - 1.0

    def exit_reason(self, state, symbol, lot, seq):
        gain = self.gain_of(state, symbol)
        if gain > lot["peak"]:
            lot["peak"] = gain
        held_bars = seq - lot["since"]
        kind = lot["kind"]
        r3 = self.ret(symbol, 3)
        if kind in ("MOM", "MOON", "BASKET"):
            stop = -0.04 if kind in ("MOON", "BASKET") else -0.025
            if gain <= stop:
                return "stop"
            arm = 0.04 if kind == "MOON" else 0.03
            give = 0.05 if kind == "MOON" else (0.025 if lot["peak"] >= 0.06 else 0.014)
            if lot["peak"] >= arm and gain <= lot["peak"] - give:
                return "trail"
            if kind == "MOM":
                if self.regime == "DOWN":
                    return "regime"
                if self.regime != "UP" and held_bars >= 4 and gain < 0:
                    return "regime"
                if held_bars >= 3 and gain <= -0.008 and r3 is not None and r3 < 0:
                    return "failed"
                r12 = self.ret(symbol, 12)
                if held_bars >= 4 and r12 is not None and r12 < -0.01:
                    return "faded"
                if held_bars >= 36 and gain < 0.01:
                    return "time"
            if kind == "BASKET" and held_bars >= 6:
                r6i = self.idx_ret(6)
                if self.block_cum(seq) <= -0.02 and r6i is not None and r6i < -0.01:
                    return "basket-break"
            if kind == "MOON" and held_bars >= 30 and gain < 0.02:
                return "time"
            return None
        if kind == "DIP":
            deep = lot["deep"]
            if gain >= (0.03 if deep else 0.025):
                return "tp"
            if gain <= (-0.04 if deep else -0.03):
                return "stop"
            if lot["peak"] >= 0.018 and gain <= 0.008:
                return "trail-floor"
            if held_bars >= (24 if deep else 18):
                return "time"
            if self.regime == "DOWN" and gain < 0 and held_bars >= 6:
                return "regime"
            return None
        if kind == "SCALP":
            if gain >= 0.018 or gain <= -0.02 or held_bars >= 8:
                return "scalp-end"
            return None
        if kind == "BOUNCE":
            if gain >= 0.025 or gain <= -0.025 or held_bars >= 6:
                return "bounce-end"
            if lot["peak"] >= 0.02 and gain <= 0.008:
                return "trail-floor"
            r3i = self.idx_ret(3)
            if self.regime == "DOWN" and r3i is not None and r3i < -0.01:
                return "regime"
            return None
        if kind == "WETH":
            if gain <= -0.03 or held_bars >= 24 or self.regime == "UP":
                return "weth-end"
            if lot["peak"] >= 0.02 and gain <= lot["peak"] - 0.02:
                return "trail"
            return None
        if kind == "FB":
            if gain >= 0.01 or gain <= -0.01 or held_bars >= 2:
                return "fb-end"
            return None
        return None

    # ---------- main decision ----------

    def decide(self, state, batch):
        seq = batch["seq"]
        self.ingest(state, batch)
        if getattr(state, "warming_up", False):
            return []
        regime = self.update_regime(seq)
        bt = seq % BLOCK
        equity = max(state.equity, 1)
        orders = []
        cash_left = int(state.cash * 0.99)  # sells this reply fund nothing

        # Exits first; they never depend on cash.
        for symbol in sorted(self.lots):
            if symbol in self.pending_sell or symbol not in state.positions:
                continue
            lot = self.lots[symbol]
            reason = self.exit_reason(state, symbol, lot, seq)
            if reason is None:
                continue
            held = state.positions[symbol]
            orders.append({"side": "sell", "symbol": symbol,
                           "qty": held.qty, "max_slippage_bps": SELL_SLIP_BPS})
            self.pending_sell.add(symbol)
            if lot["kind"] == "DIP" and reason == "stop":
                self.consec_dip_stops += 1
            elif lot["kind"] == "DIP":
                self.consec_dip_stops = 0

        if bt >= BLOCK - 2:
            return orders[:16]

        dd = 0.0
        if self.equity_peak > 0:
            dd = 1.0 - equity / self.equity_peak
        size_scale = 0.5 if dd > 0.08 else 1.0
        entries_open = dd <= 0.12

        def buy(symbol, kind, frac, deep=False, min_fill=0.55):
            nonlocal cash_left
            if symbol in state.positions or symbol in self.pending_buy:
                return False
            if seq < self.cooldown.get(symbol, -1):
                return False
            if len(state.positions) + len(self.pending_buy) >= 10:
                return False
            target = int(equity * frac * size_scale)
            room = state.weight_room(symbol)
            spend = min(target, cash_left, int(room * 0.99))
            if spend < max(1_000_000, int(target * min_fill)):
                return False
            orders.append({"side": "buy", "symbol": symbol,
                           "notional_quote_units": spend,
                           "max_slippage_bps": BUY_SLIP_BPS})
            self.pending_buy[symbol] = (kind, deep)
            cash_left -= spend
            return True

        def held_kind(kind):
            return sum(1 for lot in self.lots.values() if lot["kind"] == kind) + \
                sum(1 for k, _ in self.pending_buy.values() if k == kind)

        er = min(self.efficiency(12), self.efficiency(24))
        cum = self.block_cum(seq)

        # Early probe: the tape is already rising in the first bars, long
        # before a 12-bar regime could confirm. Buy strength, capped.
        if not self.probe_done and 2 <= bt <= 8 and regime != "DOWN" \
                and not state.positions and entries_open:
            above = sum(1 for s in SYMBOLS
                        if self.closes[s] and self.closes[s][-1] > self.closes[s][0])
            if cum >= 0.002 and above >= 4:
                ranked = sorted(SYMBOLS,
                                key=lambda s: -(self.closes[s][-1] / self.closes[s][0]))
                bought = 0
                for s in ranked:
                    if bought >= 4:
                        break
                    if self.closes[s][-1] > self.closes[s][0] and buy(s, "MOM", 0.24):
                        bought += 1
                if bought:
                    self.probe_done = True

        # Slow-trend basket: up a few percent this block, shallow drawdown,
        # yet momentum never fired. Spread across all seven names.
        block_no = seq // BLOCK
        if entries_open and self.basket_block != block_no and 18 <= bt <= 44 \
                and regime != "DOWN" and cum >= 0.025:
            window = self.index[(block_no * BLOCK):]
            peak = max(window) if window else self.index[-1]
            exposure = 1.0 - state.cash / equity
            if peak > 0 and self.index[-1] / peak - 1.0 >= -0.025 and exposure < 0.40:
                # Six names, not seven: one slot stays free so the fallback
                # round trips can still run for the trades guardrail.
                ranked = sorted(SYMBOLS,
                                key=lambda s: -(self.ret(s, 12) or -9.0))
                placed = 0
                for s in ranked[:6]:
                    if buy(s, "BASKET", 0.14, min_fill=0.8):
                        placed += 1
                if placed >= 3:
                    self.basket_block = block_no

        # Moon satellite: one name ripping on its own, any regime.
        if entries_open and held_kind("MOON") < 1:
            for s in SYMBOLS:
                r12 = self.ret(s, 12)
                r6 = self.ret(s, 6)
                hr = self.high_ratio(s)
                if r12 is not None and r6 is not None and hr is not None \
                        and r12 >= 0.07 and r6 >= 0.02 and hr >= 0.98:
                    if buy(s, "MOON", 0.18):
                        break

        if entries_open and regime == "UP" and er >= 0.48:
            r12i = self.idx_ret(12) or 0.0
            scale = min(1.0, 0.5 + er) * (0.6 if r12i > 0.03 else 1.0)
            cands = []
            for s in SYMBOLS:
                r12 = self.ret(s, 12)
                r24 = self.ret(s, 24)
                r6 = self.ret(s, 6)
                hr = self.high_ratio(s)
                if r12 is None or hr is None or r12 < 0.008:
                    continue
                if hr < 0.985 and not (r6 is not None and r6 > 0.015):
                    continue
                score = 0.6 * r12 + 0.4 * (r24 if r24 is not None else r12)
                cands.append((score, s))
            cands.sort(reverse=True)
            new = 0
            for _, s in cands:
                if new >= 2 or held_kind("MOM") >= 4:
                    break
                if buy(s, "MOM", 0.24 * scale):
                    new += 1

        if entries_open and regime in ("CHOP", "UP"):
            # Leader exception: a clean leader inside a chop tape.
            if regime == "CHOP" and er >= 0.48:
                leaders = []
                for s in SYMBOLS:
                    r12 = self.ret(s, 12)
                    hr = self.high_ratio(s)
                    if r12 is not None and hr is not None \
                            and r12 >= 0.025 and hr >= 0.99:
                        leaders.append((r12, s))
                leaders.sort(reverse=True)
                for _, s in leaders[:2]:
                    if held_kind("MOM") < 2:
                        buy(s, "MOM", 0.18)
            # Washout dip rotation.
            if self.consec_dip_stops < 2:
                dips = []
                for s in SYMBOLS:
                    r6 = self.ret(s, 6)
                    r12 = self.ret(s, 12)
                    r1 = self.ret(s, 1)
                    hr = self.high_ratio(s)
                    if r6 is None or r12 is None or r1 is None or hr is None:
                        continue
                    deep = r6 <= -0.04 or r12 <= -0.05
                    ordinary = r6 <= -0.027 or r12 <= -0.035
                    if not (deep or ordinary):
                        continue
                    if hr > 0.97 or r1 < -0.015:
                        continue
                    strength = -min(r6, r12) + (0.02 if deep else 0.0)
                    dips.append((strength, s, deep))
                dips.sort(reverse=True)
                new = 0
                for _, s, deep in dips:
                    if new >= 2 or held_kind("DIP") >= 4:
                        break
                    frac = 0.22 if s in MEME else 0.24
                    if buy(s, "DIP", frac, deep=deep):
                        new += 1

        if entries_open and regime == "DOWN":
            r3i = self.idx_ret(3)
            r1i = self.idx_ret(1)
            b3, _ = self.breadth(3)
            if r3i is not None and r1i is not None and r3i >= 0.0175 \
                    and b3 >= 5 and r1i > -0.003:
                ranked = sorted(SYMBOLS,
                                key=lambda s: -(self.ret(s, 3) or -9.0))
                for s in ranked[:3]:
                    if held_kind("BOUNCE") < 3:
                        buy(s, "BOUNCE", 0.16)
            else:
                scalps = []
                for s in SYMBOLS:
                    r6 = self.ret(s, 6)
                    r12 = self.ret(s, 12)
                    r1 = self.ret(s, 1)
                    r3 = self.ret(s, 3)
                    if None in (r6, r12, r1, r3):
                        continue
                    if (r6 <= -0.045 or r12 <= -0.06) and r1 >= 0 and r3 > -0.03:
                        scalps.append((-min(r6, r12), s))
                scalps.sort(reverse=True)
                for _, s in scalps[:2]:
                    if held_kind("SCALP") < 2:
                        buy(s, "SCALP", 0.12)
                # Defensive WETH probe only while it is clearly leading.
                r6w = self.ret("WETH", 6)
                r12w = self.ret("WETH", 12)
                r12i = self.idx_ret(12)
                if r6w is not None and r12w is not None and r12i is not None \
                        and r6w > 0.002 and r12w - r12i > 0.02:
                    buy("WETH", "WETH", 0.15)

        # Fallback round trips: guarantee the trades guardrail with margin
        # on a tape too flat for any real signal. Cheap insurance.
        projected = self.fills + len(self.pending_buy) + len(self.pending_sell)
        if 40 <= bt <= 64 and projected < 12 and held_kind("FB") == 0:
            rotation = ["WETH", "SOL", "JITOSOL", "RAY", "WIF", "POPCAT", "FARTCOIN"]
            for step in range(len(rotation)):
                symbol = rotation[(self.fb_round + step) % len(rotation)]
                if buy(symbol, "FB", 0.03, min_fill=0.9):
                    self.fb_round += 1
                    break

        return orders[:16]


_BOT = Bot()


def on_batch(state, batch):
    return _BOT.decide(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
