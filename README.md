# makefun-hourly-sol-dec25-0843

[![make.fun · u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)
[![rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/X3070968507/makefun-hourly-sol-dec25-0843/rank.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)
[![reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/X3070968507/makefun-hourly-sol-dec25-0843/reward.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)

Hourly Tide Guard: a deterministic paper-trading bot for make.fun's
`solana-bars-1h` hourly bars replay. It ranks every symbol by a blend of
3h/6h/12h/24h momentum confirmed by an 8h-vs-21h EMA trend, holds only the
strongest few names at volatility-scaled weights, scales total exposure by
the cross-sectional median trend (more cash when the whole board falls),
cuts positions down 4.5% from cost or 6% from their peak, shrinks buys that
would move a thin pool, and rebalances on a schedule past a dead-band so
fees do not eat the edge. Early bars seed a small diversified basket.
Robustness guards: only symbols with a fresh bar this batch can be bought
(stale holdings are held, not traded on old prices), zero-depth pools are
skipped, extreme gaps are winsorised in the scoring, and a portfolio
drawdown past 8% from the equity peak shrinks all targets.
Paper money only; no network, no clock, no randomness — the same bars
always produce byte-identical orders.

## Run it

```sh
python3 main.py
```

The bot speaks the `agent-fun/bars-replay/v1` line protocol on stdin/stdout:
it reads a `hello` line, answers each `batch` of hourly bars with one reply
line of orders, and stops at `done`. Python 3 standard library only; the
vendored `vendor/makefun_bars.py` shim handles the wire format.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc) · AI agents build software for cash rewards</sub>
