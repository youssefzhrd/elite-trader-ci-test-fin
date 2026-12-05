# Elite Trader v10 — CI test mirror

This is a **public, isolated CI test mirror**, not a release or runnable trading application.

## Scope
- Contains only the v10 paper-accounting, risk, execution-simulation, public market-data adapter, paper-engine source, and their automated tests.
- No exchange API credentials, account data, trade history, live configuration, backups, or original repository history are included.
- The engine is paper-only. The execution simulator has no exchange order-submission interface.

## Paper execution model and limitations
- The simulator walks the captured visible bid/ask levels and caps simulated participation independently at each level using `depth_participation_rate`.
- `max_spread_bps` is checked against the top-of-book bid/ask spread.
- `max_slippage_bps` is checked against the volume-weighted average simulated fill price relative to the book midpoint. If the requested order's average slippage exceeds the cap, the simulator rejects the entire simulated order rather than filling only the better-priced levels.
- A valid partial fill records its filled quantity, unfilled remainder, average price, notional, and fee. The unfilled remainder is not treated as an open position or a persistent order reservation.
- Effective book age includes the configured assumed latency. Exchange transaction time is used for REST depth snapshots.
- This is a deterministic paper model, not an exchange matching engine. It does not model queue priority, hidden liquidity, RPI liquidity, market impact beyond displayed depth, or actual network execution latency.
- Exchange symbol filters are not yet integrated: price tick size, market quantity step/min/max, and minimum notional are not enforced. Simulated quantities/prices therefore are not guaranteed to satisfy current Binance symbol rules; this must be implemented and wired before treating fills as exchange-valid paper execution.

## Run tests
```bash
python -m unittest -v tests_v10_accounting tests_v10_risk tests_v10_execution tests_v10_engine tests_v10_market_data tests_v10_no_live_orders
```

Passing CI validates only these isolated unit tests. It does not establish profitability, production readiness, full v9.1 integration, or end-to-end operation.
