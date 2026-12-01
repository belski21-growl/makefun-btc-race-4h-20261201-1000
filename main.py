# SPDX-License-Identifier: MIT
"""BTC 1-minute scalp bot for make.fun btc-race-4h-20261201-1000.

A long-only trend rider with a mean-reversion sleeve, written from the
kit's dev window (1,440 one-minute cbBTC bars) and the fill model in
RULES.txt.  Every decision uses only closed bars; time is bar time, never
the wall clock; no randomness, so two runs give byte-identical replies.

Core: buy $1,000 on an EMA(8) cross above EMA(21), hold until the close
falls 100 bps below the peak close since entry (trailing stop).  The core
rides the drift; it never exits on a cross back, because exits on the
cross gave the move back in the dev window.

Sleeve: while the core is held, sell one $120 slice whenever the 5-bar
return tops +25 bps (a spike), up to 7 slices out, and buy a slice back
whenever the 5-bar return turns negative while the close is above
EMA(60) (a dip in an uptrend).  The sleeve is what makes the 20-trade
race guardrail reachable in a 240-bar window; each slice is small, so a
whipsaw costs cents, while the core keeps the bot invested.

Costs per full-size round trip are about 26 bps (4 bps fee + 2 bps
slippage + ~14 bps impact each way at the dev depths), so the core only
enters on a real trend signal and the sleeve only trades spikes and dips
bigger than the round-trip cost.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

SYMBOL = "CBBTC"
CORE_NOTIONAL = 1_000_000_000  # $1,000 in quote units (USDC, 6 decimals)
SLICE_NOTIONAL = 120_000_000  # $120 in quote units
MIN_NOTIONAL = 100_000_000  # $100: the harness minimum for a buy
MAX_SLICES_OUT = 7  # at most 7 sleeve slices sold and not yet rebought
SLICE_MAX_FRACTION_BPS = 7000  # one sleeve sell takes at most 70% of the position
TRAIL_BPS = 100  # core trailing stop, in bps below the peak close
SPIKE_BPS = 25  # 5-bar return that triggers a sleeve sell
LOOKBACK_BARS = 5  # the window of the spike/dip return
FAST_SPAN = 8
SLOW_SPAN = 21
TREND_SPAN = 60
MIN_BARS = SLOW_SPAN + 2  # bars needed before a cross can be trusted
MAX_SLIPPAGE_BPS = 100  # 1%: fills run ~20 bps past the close, far inside this


def _ema_update(value, span, close):
    """One EMA step; seeds with the first close, like the kit baselines."""
    if value is None:
        return float(close)
    return value + (2.0 / (span + 1)) * (close - value)


class ScalpBot:
    """State for one run: closes, EMAs, the peak close, and sleeve slices out."""

    def __init__(self):
        self.closes = []
        self.fast_ema = None
        self.slow_ema = None
        self.trend_ema = None
        self.prev_gap = None
        self.peak_close = None
        self.slices_out = 0
        self.next_id = 1

    def _fresh_id(self, prefix):
        cid = "%s%d" % (prefix, self.next_id)
        self.next_id += 1
        return cid

    def _buy(self, notional, prefix="c"):
        return {
            "side": "buy",
            "client_id": self._fresh_id(prefix),
            "symbol": SYMBOL,
            "notional_quote_units": int(notional),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def _sell(self, qty, prefix):
        return {
            "side": "sell",
            "client_id": self._fresh_id(prefix),
            "symbol": SYMBOL,
            "qty": int(qty),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def _apply_fills(self, batch):
        """Count sleeve slices from what the harness actually filled.

        A sent order can be rejected (max slippage on a wild minute, a
        slice under the minimum), and counting sends would then corrupt
        slices_out for the rest of the run.  Fills carry the client_id
        and the status, so only filled sleeve sells open a slice, only
        filled sleeve buys close one, and a filled core exit clears all.
        """
        for fill in batch.get("fills", []):
            if fill.get("status") != "filled":
                continue
            cid = fill.get("client_id", "")
            if cid.startswith("x"):
                self.slices_out = 0
            elif cid.startswith("s"):
                self.slices_out = min(self.slices_out + 1, MAX_SLICES_OUT)
            elif cid.startswith("b"):
                self.slices_out = max(self.slices_out - 1, 0)

    def on_batch(self, state, batch):
        self._apply_fills(batch)
        bar = None
        for candidate in batch.get("bars", []):
            if candidate.get("symbol") == SYMBOL:
                bar = candidate
                break
        if bar is None:
            return []
        close = int(bar["c"])
        self.closes.append(close)
        self.fast_ema = _ema_update(self.fast_ema, FAST_SPAN, close)
        self.slow_ema = _ema_update(self.slow_ema, SLOW_SPAN, close)
        self.trend_ema = _ema_update(self.trend_ema, TREND_SPAN, close)
        gap = self.fast_ema - self.slow_ema
        cross_up = (
            self.prev_gap is not None
            and gap > 0
            and self.prev_gap <= 0
            and len(self.closes) >= MIN_BARS
        )
        self.prev_gap = gap
        if state.warming_up:
            return []

        held = state.positions.get(SYMBOL)
        qty = held.qty if held is not None else 0
        if qty == 0:
            self.peak_close = None
            self.slices_out = 0
            if not cross_up:
                return []
            notional = min(state.cash, CORE_NOTIONAL)
            if notional < MIN_NOTIONAL:
                return []
            self.peak_close = close
            return [self._buy(notional)]

        if self.peak_close is None:
            self.peak_close = close
        elif close > self.peak_close:
            self.peak_close = close

        # Trailing stop: the whole position goes when the close falls
        # TRAIL_BPS below the best close since entry.  slices_out is
        # cleared by the exit's fill (see _apply_fills), not here.
        if close * 10000 <= self.peak_close * (10000 - TRAIL_BPS):
            return [self._sell(qty, "x")]

        # Sleeve: sell a slice into a spike, buy one back on a dip.
        if len(self.closes) > LOOKBACK_BARS:
            ret_bps = (close / self.closes[-1 - LOOKBACK_BARS] - 1.0) * 10000.0
        else:
            ret_bps = 0.0
        if ret_bps > SPIKE_BPS and self.slices_out < MAX_SLICES_OUT:
            slice_qty = SLICE_NOTIONAL * 10**7 // close
            slice_qty = min(slice_qty, qty * SLICE_MAX_FRACTION_BPS // 10000)
            value = slice_qty * close * 10**6 // 10**13
            if slice_qty > 0 and value >= MIN_NOTIONAL:
                return [self._sell(slice_qty, "s")]
        if (
            self.slices_out > 0
            and ret_bps < 0
            and close > self.trend_ema
            and state.cash >= SLICE_NOTIONAL
        ):
            return [self._buy(SLICE_NOTIONAL, "b")]
        return []


BOT = ScalpBot()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


makefun_bars.run(on_batch)
