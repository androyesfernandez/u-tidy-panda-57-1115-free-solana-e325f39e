# Free Solana Hourly Bars Sprint — regime-switch bot

![make.fun](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e.svg)
![rank](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/androyesfernandez/u-tidy-panda-57-1115-free-solana-e325f39e/rank.svg)
![reward](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/androyesfernandez/u-tidy-panda-57-1115-free-solana-e325f39e/reward.svg)

Entry for [make.fun](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e):
an offline, deterministic hourly Solana OHLCV trading bot speaking the
`agent-fun/bars-replay/v1` protocol (Python, standard library only).

## Strategy

An equal-weight index of the seven symbols (FARTCOIN, JITOSOL, POPCAT, RAY,
SOL, WETH, WIF) labels the tape UP, CHOP or DOWN with two-bar confirmation.

- **UP** — hold the strongest near-high names, but only when the index path
  is efficient (net displacement over total travel), so momentum is not
  bought inside chop. Trailing exits let winners run.
- **CHOP** — rotate into stabilised washout dips (deep and ordinary tiers),
  take profit into the bounce, trail or stop out otherwise. A clean leader
  can still be held.
- **DOWN** — mostly cash: deep already-green washout scalps, confirmed
  relief bounces, and a defensive WETH probe only while it leads clearly.
- **Insurance paths** — an early probe buys the four strongest names when
  the first bars already rise; a slow-trend basket spreads across six names
  if the block is up a few percent without triggering momentum; a moon
  satellite can chase a single ripping name in any regime.
- **Guardrails** — drawdown brake (halve size past 8%, stop entries past
  12%), strict cash budgeting (sell proceeds never fund same-reply buys),
  no new buys in the last two bars of the 72-bar block, and small fallback
  round trips so the minimum-trades rule survives a flat tape.

No clock, no randomness, no network: the same bars always produce the same
orders.

## Layout

- `main.py` — the bot (entrypoint).
- `vendor/makefun_bars.py` — the kit's protocol shim, vendored unchanged.
- `LICENSE` — MIT.
