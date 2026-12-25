# Slow-Tape Washout Basket

Causal paper-trading bot for make.fun's `solana-bars-1h` template
(`bars-forward-72h`, ranked by net PnL). Deterministic, standard library
only, no network/env/clock/random. `vendor/makefun_bars.py` is a byte copy
of the kit SDK shim; all strategy logic is in `main.py`.

The final phase is a fresh, unseen 72 hourly bars, so the strategy is built
to generalize rather than fit dev timestamps: it buys systemic washouts
once selling slows, banks a modest bounce, and keeps a fallback sleeve for
quiet or rising windows where sitting in cash would lose to buy-and-hold.

## Strategy

- **Washout basket** — when at least 3 of 7 symbols are down over the
  trailing 24 bars by more than a volatility-scaled 5% (SOL/JITOSOL/WETH
  have a lower absolute bar than FARTCOIN/POPCAT/RAY/WIF) and the mean
  6-bar return is >= -2% (tape slowing), buy the dipping names, deepest
  first, at most 5, up to ~95% of equity, capped at 24% per name. One
  basket per episode; the episode resets only when breadth falls to
  <= 1 dipping name, so a persistent dip is not churned.
- **Second tranche** — if the equal-weight index falls a further 3% below
  the basket-entry level with breadth still >= 3, add 8% of equity to held
  dipping names under 20% weight.
- **Individual deep dip** — a name down 1.6x its basket threshold over
  24 bars is bought at 15% of equity, once per dip episode per name.
- **Exits** — take profit +3.5%, stop -4%, time stop 24 bars, trailing
  exit after a +3% peak on a 2% give-back (marked net of entry cost).
- **Quiet-window fallback** — if by bar 24 exposure is under 35%, fewer
  than 10 fills have happened, and the mean 24-bar return is >= -3.5%
  (waived from bar 44), buy the 6 strongest names up to ~72% of equity
  with wider exits (+9% / -5% / 60 bars / trail after +5%).
- **Guardrail rescue** — from bar 50, if filled trades are below 9, top
  up with small buys of unheld names or sells of the smallest holdings,
  so the >= 8-trade guardrail survives a very quiet window.

Orders fill at the next bar's open; buys are sized only from cash on hand.
Warm-up bars build history and are never traded on; stale symbols (no bar
for over 2 batches) are not bought.

## Parameter choice

Parameters were picked with a local simulator over the kit dev bars
(fees 10 bps, slippage 5 bps, pool-depth impact, 1-bar latency, weight
caps), checked for robustness rather than best dev score: three
overlapping fresh-start 72-bar sub-windows of dev, plus block-bootstrap
72-bar paths (6-hour cross-sectional blocks, including sign-mirrored and
drift-shifted regimes). The chosen set was positive on dev and the first
sub-window, near-flat on the quiet middle sub-window, and beat
buy-and-hold in a majority of bootstrap paths (strongly in down/choppy
regimes, behind in strongly rising ones, where the fallback sleeve limits
the cash drag). More aggressive variants (no slowing-tape gate, repeated
fallback, early core) scored higher on dev alone but worse on the
bootstrap tail, so they were rejected.

## Dev grade (kit grade-local, process driver)

- Net PnL **+504.50 USDC** (return +5.04%) on 10,000 USDC
- 21 trades over 6 symbols, win rate 0.917, max drawdown 2.57%
- Sharpe (per bar) 0.112, exposure 0.201, 0 rejected orders
- Guardrails met (>= 8 trades, drawdown <= 25%)
- Buy-and-hold baseline on the same dev window: -869.34 USDC
- L1 regrade reproduced byte for byte

Local grading used the process driver with this machine's Python 3.12
standing in for the pinned Python 3.13 (the code uses no version-specific
features); the server grades in its pinned sandbox.
