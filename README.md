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
- The public adapter parses active-symbol `PRICE_FILTER`, `MARKET_LOT_SIZE`, and `MIN_NOTIONAL` data into `SymbolTradingRules`. `PaperExecutionSimulator.from_market_data(adapter, ExecutionConfig(require_symbol_rules=True))` loads one validated snapshot, and `refresh_symbol_rules(adapter)` atomically replaces it. The simulator enforces price ticks, market quantity step/min/max, minimum notional, and rule freshness; missing, stale, or future-dated rules fail closed. Set `ExecutionConfig(allow_order_chunking=True)` to split oversized requests into balanced per-order quantities satisfying min/max/step/notional filters. The captured book-depth/participation budget is walked once for the entire batch, not once per chunk, preventing depth multiplication. `PaperFill.order_quantities` records planned chunks; `PaperFill.order_fills` allocates the shared price-level fills, VWAP, and fee to each chunk; ledger `execution_chunks` and `execution_order_fills` persist both. Chunking remains disabled by default.
- The engine persists `executable_qty`, planned `execution_chunks`, and per-order `execution_order_fills` separately from aggregate requested, filled, and unfilled quantities in entry/exit ledger events. Replay validates each order's requested/filled/unfilled quantities, price-level slices, VWAP, notional, and fee against the aggregate event. Idempotent retries re-simulate and compare both the chunk plan and per-order fill allocation. Applications must still explicitly create/refresh the rules-aware simulator and pass it to `PaperTradingEngine`. The default simulator constructor remains backward-compatible and does not require rules unless configured.
- Operational cadence: build the rules-aware simulator at startup and refresh the full exchange-info snapshot every 12 hours (or sooner after a Binance filter-change notice). The default maximum accepted rule age is 24 hours. If a refresh fails, the prior complete mapping remains in place; it is automatically rejected once its configured age limit is exceeded.
- If market lot filters change while a position is open, a later close is quantized to the new step. If that leaves a residual below the new minimum quantity/notional, the simulator refuses the invalid close and keeps any protective-stop latch active; it never rounds up or over-closes. A full application must surface this residual as an operator-action condition.
- The engine sets `PaperEngineResult.operator_action_required=True` when a close is blocked by minimum quantity/notional, maximum per-order quantity, unavailable symbol rules, or missing/future-dated rule timestamps. Stale rules remain refreshable and do not set this flag. Orders above the per-order maximum are not automatically split in this core; they are surfaced for explicit handling.
- `PaperTradingEngine.execution_health(mark_prices, now)` provides proactive per-position diagnostics: rule availability/freshness and filter values, executable close quantity, suggested per-order close chunks when enabled, residual quantity after step rounding, protective-stop latch, and operator-action requirement. Supply current mark prices to make minimum-notional assessment complete; without a mark, the response reports `notional_check_available=False`.
- Binance USD-M documents `closePosition=true` for conditional `STOP_MARKET`/`TAKE_PROFIT_MARKET` close-all orders; it cannot be combined with `quantity` or `reduceOnly`. The docs do not state that this bypasses every market filter, so this paper core deliberately does not invent such a bypass. See the [official USDⓈ-M Futures trade documentation](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/trade).

## Run tests
```bash
python -m unittest -v tests_v10_accounting tests_v10_risk tests_v10_execution tests_v10_engine tests_v10_market_data tests_v10_no_live_orders
```

Passing CI validates only these isolated unit tests. It does not establish profitability, production readiness, full v9.1 integration, or end-to-end operation.
