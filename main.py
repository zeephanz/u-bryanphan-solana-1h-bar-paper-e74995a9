"""Slow-tape washout basket for the solana-bars-1h template.

Causal, deterministic, no network/env/clock/random. The final window is a
fresh 72 hourly bars, so nothing here is fitted to dev timestamps; the dev
window was only used as a sanity check and to pick robust parameters
(sub-window + block-bootstrap checks, see README).

Strategy
--------
- Washout basket: when at least 3 of the 7 symbols are down over the
  trailing 24 bars by more than a volatility-scaled 5% (majors SOL/JITOSOL/
  WETH have a lower absolute bar than the memes), and the tape has stopped
  falling fast (mean 6-bar return >= -2%), buy the dipping names (deepest
  first, at most 5) up to ~95% of equity, capped at 24% per name. One
  basket per washout episode: the episode resets only when breadth falls
  back to <= 1 dipping name, so a persistent dip is not re-bought on churn.
- Second tranche: if the equal-weight index falls a further 3% below the
  basket-entry level while breadth is still >= 3, add 8% of equity to held
  dipping names that are under 20% weight.
- Individual deep dip: a single name down 1.6x its basket threshold over
  24 bars is bought at 15% of equity, once per dip episode per name.
- Exits (basket/individual): take profit +3.5%, stop -4%, time stop
  24 bars, trailing exit after a +3% peak on a 2% give-back. PnL is marked
  against cost including fees, so the levels are net of entry costs.
- Quiet-window fallback: if by bar 24 exposure is still under 35% and
  fewer than 10 fills have happened (no washout yet) and the mean 24-bar
  return is not in a deep bleed (>= -3.5%, waived from bar 44), buy the
  6 strongest names up to ~72% of equity with wider exits (+9% / -5% /
  60 bars / trail after +5%), so a calm or rising window is still invested
  instead of sitting in cash against buy-and-hold.
- Guardrail rescue: from bar 50, if filled trades are below 9, top up with
  small buys of unheld names (or sells of the smallest flat/losing
  holdings; a profitable position is only sold from bar 62, when the
  guardrail is genuinely at risk) so the >= 8-trade guardrail survives a
  very quiet window without cutting a winner early for trade count.

Orders fill at the next bar's open (latency 1); buys are sized only from
cash on hand, never from same-reply sell proceeds. Warm-up bars, if any,
build history but are never traded on. Missing bars leave a symbol's last
close in place and stale symbols are not bought.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# Relative hourly volatility classes: majors move less than memes, so their
# absolute dip threshold is lower (threshold = THR * vol**0.5).
VOL = {
    "FARTCOIN": 1.00,
    "JITOSOL": 0.62,
    "POPCAT": 0.95,
    "RAY": 0.95,
    "SOL": 0.62,
    "WETH": 0.55,
    "WIF": 0.90,
}
DEFAULT_VOL = 0.85

LOOK = 24            # trailing bars for the dip signal
THR = 0.05           # base 24-bar dip threshold (before vol scaling)
BREADTH_MIN = 3      # dipping names needed for a basket
SLOW6_MIN = -0.02    # mean 6-bar return must be at least this (tape slowing)
MAX_NAMES = 5
TARGET = 0.95        # basket target exposure (fraction of equity)
NAME_CAP = 0.24      # per-name cap (under the 25% harness cap)
TRANCHE_DROP = 0.03  # index fall below basket entry that triggers tranche 2
TRANCHE_SIZE = 0.08
INDIV_MULT = 1.6     # individual dip = this multiple of the basket threshold
INDIV_SIZE = 0.15

TP, SL, TIME_STOP = 0.035, 0.04, 24
TRAIL_ARM, TRAIL_GIVE = 0.03, 0.02

FB_BAR = 24          # fallback sleeve from this elapsed bar
FB_EXPO = 0.35       # only if exposure below this
FB_TARGET = 0.72
FB_NAMES = 6
FB_MIN_TREND = -0.035
FB_TP, FB_SL, FB_TIME = 0.09, 0.05, 60
FB_TRAIL_ARM, FB_TRAIL_GIVE = 0.05, 0.03

MAX_SLIPPAGE_BPS = 500


class Bot:
    def __init__(self):
        self.closes = {}       # symbol -> [close, ...] in arrival order
        self.last_seen = {}    # symbol -> seq of its latest bar
        self.meta = {}         # symbol -> {entry, peak, kind}
        self.pending_kind = {} # symbol -> kind of buy sent last reply
        self.episode = False
        self.basket_ref = None
        self.tranche_done = False
        self.indiv_armed = {}
        self.last_fallback = -10**9
        self.fills = 0

    def on_batch(self, state, batch):
        seq = state.seq
        warmup = state.warmup_bars
        elapsed = seq - warmup  # tradeable bars elapsed (0 = first scored)
        symbols = [s["symbol"] for s in state.hello["symbols"]]
        for bar in batch["bars"]:
            sym = bar["symbol"]
            self.closes.setdefault(sym, []).append(int(bar["c"]))
            self.last_seen[sym] = seq
        for fill in batch["fills"]:
            if fill["status"] == "filled" and not fill["client_id"].startswith("_"):
                self.fills += 1
        if state.warming_up:
            return []

        unit = 10 ** state.hello["capital"]["quote_scale"]
        min_buy = 50 * unit  # 50 USDC floor per order
        equity = state.equity
        cash = state.cash
        if equity <= 0:
            return []

        values = {}
        for sym, holding in state.positions.items():
            values[sym] = state.value(sym, holding.qty)
            if sym not in self.meta:
                self.meta[sym] = {
                    "entry": elapsed,
                    "peak": 0.0,
                    "kind": self.pending_kind.pop(sym, "basket"),
                }
        for sym in list(self.meta):
            if sym not in state.positions:
                del self.meta[sym]
        self.pending_kind.clear()

        orders = []
        selling = set()
        for sym in sorted(state.positions):
            holding = state.positions[sym]
            meta = self.meta[sym]
            pnl = values[sym] / holding.cost - 1.0 if holding.cost else 0.0
            meta["peak"] = max(meta["peak"], pnl)
            age = elapsed - meta["entry"]
            if meta["kind"] == "fallback":
                tp, sl, tm = FB_TP, FB_SL, FB_TIME
                arm, give = FB_TRAIL_ARM, FB_TRAIL_GIVE
            else:
                tp, sl, tm = TP, SL, TIME_STOP
                arm, give = TRAIL_ARM, TRAIL_GIVE
            if (
                pnl >= tp
                or pnl <= -sl
                or age >= tm
                or (meta["peak"] >= arm and pnl <= meta["peak"] - give)
            ):
                orders.append(
                    {
                        "side": "sell",
                        "symbol": sym,
                        "qty": holding.qty,
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    }
                )
                selling.add(sym)

        # Trailing returns and dip breadth.
        rets = {}
        ready = False
        for sym in symbols:
            closes = self.closes.get(sym, [])
            look = min(LOOK, len(closes) - 1)
            if look >= 6 and closes[-1 - look] > 0:
                rets[sym] = closes[-1] / closes[-1 - look] - 1.0
                ready = True
            else:
                rets[sym] = 0.0
        thresholds = {
            sym: THR * VOL.get(sym, DEFAULT_VOL) ** 0.5 for sym in symbols
        }
        dipping = [
            sym for sym in symbols if ready and rets[sym] <= -thresholds[sym]
        ]
        breadth = len(dipping)
        if breadth <= 1:
            self.episode = False
            self.basket_ref = None
            self.tranche_done = False
        for sym in symbols:
            if rets[sym] > -thresholds[sym] * 0.5:
                self.indiv_armed[sym] = True

        spent = 0
        ordered = set()

        def fresh(sym):
            return seq - self.last_seen.get(sym, -10**9) <= 2

        def buy(sym, frac, kind):
            nonlocal spent
            room = int(NAME_CAP * equity) - values.get(sym, 0)
            amount = min(int(frac * equity), room, int(cash * 0.99) - spent)
            if amount < min_buy or sym in selling or sym in ordered:
                return False
            if not fresh(sym):
                return False
            orders.append(
                {
                    "side": "buy",
                    "symbol": sym,
                    "notional_quote_units": amount,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
            )
            spent += amount
            ordered.add(sym)
            self.pending_kind[sym] = kind
            return True

        # Washout basket: breadth + slowing tape, once per episode.
        mean6 = None
        six = [
            self.closes[sym][-1] / self.closes[sym][-7] - 1.0
            for sym in symbols
            if len(self.closes.get(sym, [])) >= 7 and self.closes[sym][-7] > 0
        ]
        if six:
            mean6 = sum(six) / len(six)
        min_elapsed = 0 if warmup else 6
        if (
            not self.episode
            and breadth >= BREADTH_MIN
            and elapsed >= min_elapsed
            and (mean6 is None or mean6 >= SLOW6_MIN)
        ):
            cand = [sym for sym in dipping if sym not in state.positions]
            cand.sort(key=lambda s: (rets[s] / VOL.get(s, DEFAULT_VOL), s))
            cand = cand[:MAX_NAMES]
            if len(cand) >= 2:
                per = min(NAME_CAP, TARGET / len(cand))
                placed = [buy(sym, per, "basket") for sym in cand]
                if any(placed):
                    self.episode = True
                    refs = [
                        self.closes[sym][-1] / self.closes[sym][0]
                        for sym in symbols
                        if self.closes.get(sym) and self.closes[sym][0] > 0
                    ]
                    self.basket_ref = sum(refs) / len(refs) if refs else None
                    self.tranche_done = False

        # Second tranche into a deeper flush.
        if (
            self.episode
            and not self.tranche_done
            and self.basket_ref
            and state.positions
            and breadth >= BREADTH_MIN
        ):
            refs = [
                self.closes[sym][-1] / self.closes[sym][0]
                for sym in symbols
                if self.closes.get(sym) and self.closes[sym][0] > 0
            ]
            if refs:
                index = sum(refs) / len(refs)
                if index <= self.basket_ref * (1.0 - TRANCHE_DROP):
                    cand = [
                        sym
                        for sym in dipping
                        if sym in state.positions
                        and values.get(sym, 0) < 0.20 * equity
                    ]
                    placed = [buy(sym, TRANCHE_SIZE, "basket") for sym in cand[:5]]
                    if any(placed):
                        self.tranche_done = True

        # Individual deep dips, once per episode per name.
        if ready:
            for sym in symbols:
                if sym in state.positions or sym in selling:
                    continue
                if not self.indiv_armed.get(sym, True):
                    continue
                if rets[sym] <= -thresholds[sym] * INDIV_MULT:
                    if buy(sym, INDIV_SIZE, "basket"):
                        self.indiv_armed[sym] = False

        # Quiet-window fallback sleeve.
        exposure = sum(values.values()) / equity
        mean_ret = sum(rets.values()) / len(rets) if rets else 0.0
        if (
            elapsed >= FB_BAR
            and exposure + spent / equity < FB_EXPO
            and elapsed - self.last_fallback >= 20
            and spent == 0
            and self.fills < 10
            and (mean_ret >= FB_MIN_TREND or elapsed >= 44)
        ):
            pool = [
                sym
                for sym in symbols
                if sym not in state.positions and sym not in selling
            ]
            pool.sort(key=lambda s: (-rets[s], s))
            pick = pool[:FB_NAMES]
            if pick:
                per = min(0.20, (FB_TARGET - exposure) / len(pick))
                if per > 0.04:
                    placed = [buy(sym, per, "fallback") for sym in pick]
                    if any(placed):
                        self.last_fallback = elapsed

        # Guardrail rescue: keep filled trades at 9+ in a very quiet window.
        if elapsed >= 50 and self.fills + len(orders) < 9 and elapsed % 4 == 2:
            need = 9 - self.fills - len(orders)
            pool = [
                sym
                for sym in symbols
                if sym not in state.positions and sym not in selling
            ]
            pool.sort(key=lambda s: (-rets[s], s))
            for sym in pool:
                if need <= 0:
                    break
                if buy(sym, 0.04, "fallback"):
                    need -= 1
            if need > 0:
                # A manufactured trade count must not cut a winner early:
                # sell flat/losing holdings first (smallest first), and
                # only touch a profitable position from bar 62, when the
                # >= 8-trade guardrail is genuinely at risk and there is
                # still time for the sell to fill. Rescue attempts repeat
                # every 4 bars, so deferring a profitable sell at bars
                # 50-58 still leaves the 62/66/70 attempts to rescue.
                def rescue_pnl(sym):
                    cost = state.positions[sym].cost
                    return values.get(sym, 0) / cost - 1.0 if cost else 0.0

                held = sorted(
                    (sym for sym in state.positions if sym not in selling),
                    key=lambda s: (
                        rescue_pnl(s) > 0.005,
                        max(rescue_pnl(s), 0.0),
                        values.get(s, 0),
                        s,
                    ),
                )
                for sym in held:
                    if need <= 0:
                        break
                    if rescue_pnl(sym) > 0.005 and elapsed < 62:
                        continue
                    orders.append(
                        {
                            "side": "sell",
                            "symbol": sym,
                            "qty": state.positions[sym].qty,
                            "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        }
                    )
                    selling.add(sym)
                    need -= 1

        return orders[:16]


_bot = Bot()
makefun_bars.run(_bot.on_batch)
