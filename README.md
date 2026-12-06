# Elite Trader v10 — CI test mirror

This is a **public, isolated CI test mirror**, not a release or runnable trading application.

## Scope
- Contains only the v10 paper-accounting, risk, execution-simulation, public market-data adapter, paper-engine source, and their automated tests.
- No exchange API credentials, account data, trade history, live configuration, backups, or original repository history are included. CI's static paper-only guard rejects exchange order-submission methods/endpoints, direct or dynamic imports of network-capable clients (including socket/websocket/process-launch paths), and dynamic attribute lookup of known order methods. It also rejects common server/listener frameworks and bind/listen/serve/connection APIs, including nested and dynamically resolved imports/methods. This is defense-in-depth source scanning, not a substitute for sandboxing or a complete security audit.
- The engine is paper-only. The execution simulator has no exchange order-submission interface.

## Paper execution model and limitations
- The simulator walks the captured visible bid/ask levels and caps simulated participation independently at each level using `depth_participation_rate`.
- `max_spread_bps` is checked against the top-of-book bid/ask spread.
- `max_slippage_bps` is checked against the volume-weighted average simulated fill price relative to the book midpoint. If the requested order's average slippage exceeds the cap, the simulator rejects the entire simulated order rather than filling only the better-priced levels.
- A valid partial fill records its filled quantity, unfilled remainder, average price, notional, and fee. The unfilled remainder is not treated as an open position or a persistent order reservation. A close attempt is immutable by event ID: retrying the same event replays/compares the original execution, while a new attempt to continue closing the residual must use a new event ID. Protective-stop triggers remain latched after partial fills and across restart; a later fresh book can continue closing the remaining quantity. Protective-stop processing is serialized at the engine boundary, trigger IDs are stable per position, and close-attempt IDs are derived from the exact book snapshot so concurrent/repeated sweeps cannot replay the same position close against the same captured depth. If changed filters leave unorderable dust or incompatible chunks, the residual remains open and is surfaced for operator action rather than being over-closed. Close operations also hold a SQLite write reservation across position read, fill simulation, and close-event commit. The ledger rejects reuse of the same execution-context fingerprint for any second close on that symbol, even if the position or event ID differs; a residual continuation therefore requires a new captured book. A protective-stop sweep holds one SQLite reservation for the entire sweep and allocates each symbol's captured book to at most one position per sweep. Latched positions rotate by least-recent close sequence, so partial fills do not permanently starve other positions. This is a conservative one-position-per-snapshot policy rather than a multi-position batch allocator.
- Effective book age includes the configured assumed latency. Exchange transaction time is used for REST depth snapshots.
- This is a deterministic paper model, not an exchange matching engine. It does not model queue priority, hidden liquidity, RPI liquidity, market impact beyond displayed depth, or actual network execution latency.
- The default public USD-M client is explicitly unauthenticated, verifies TLS, disables redirects, uses separate 5-second connect / 10-second read timeouts, and streams responses through a 16 MiB decoded-body cap before JSON parsing. Injected clients are a trusted test/integration seam; callers supplying one must enforce an equivalent read-only transport policy.
- The adapter's client-call surface is explicitly allowlisted to `futures_exchange_info`, `futures_mark_price`, `futures_order_book`, `futures_klines`, `futures_v1_get_funding_info` (preferred, current python-binance) or legacy `futures_funding_info`, and `futures_funding_rate`, `futures_open_interest`, and `futures_ticker`, plus local `close_connection`. An AST regression fails if any other client method is referenced.
- Market-data symbols are restricted to 1–32 ASCII letters/digits before normalization; caller-supplied expected-symbol iterables are consumed incrementally and capped at 2,000. Bulk exchange-info, mark-price, funding-info and 24-hour ticker collections are capped at 2,000 records, and funding-history responses cannot exceed the requested limit. Kline and order-book requests retain their endpoint-specific limits. HTTP 418/429 errors propagate without adapter retries; a failed funding-interval refresh does not silently fall back to stale cached metadata.
- The public adapter parses active-symbol `PRICE_FILTER`, `MARKET_LOT_SIZE`, and `MIN_NOTIONAL` data into `SymbolTradingRules`. `PaperExecutionSimulator.from_market_data(adapter, ExecutionConfig(require_symbol_rules=True))` loads one validated snapshot, and `refresh_symbol_rules(adapter)` atomically replaces it. The simulator enforces price ticks, market quantity step/min/max, minimum notional, and rule freshness; missing, stale, or future-dated rules fail closed. Set `ExecutionConfig(allow_order_chunking=True)` to split oversized requests into balanced per-order quantities satisfying min/max/step/notional filters. The captured book-depth/participation budget is walked once for the entire batch, not once per chunk, preventing depth multiplication. `PaperFill.order_quantities` records planned chunks; `PaperFill.order_fills` allocates the shared price-level fills, VWAP, and fee to each chunk; ledger `execution_chunks` and `execution_order_fills` persist both. Chunking remains disabled by default.
- The engine persists `executable_qty`, planned `execution_chunks`, and per-order `execution_order_fills` separately from aggregate requested, filled, and unfilled quantities in entry/exit ledger events. Replay validates each order's requested/filled/unfilled quantities, price-level slices, VWAP, notional, and fee against the aggregate event; it also enforces a consistent effective fee rate across chunks and rejects unknown/missing per-order schema fields. Idempotent retries re-simulate and compare the chunk plan, per-order fill allocation, and a SHA-256 execution-context fingerprint. Each entry/exit event stores the readable `execution_context` snapshot alongside that digest, including the exact policy, symbol filters, and the full captured order-book input (symbol, book transaction timestamp, separate mark-price exchange timestamp, mark price, and every bid/ask price level and quantity). The adapter rejects a book/mark timestamp skew above two seconds, and the ledger revalidates that bound during replay. The ledger validates the book schema, positive levels, strict side ordering, and non-crossed best prices. Retries compare the full book snapshot, so changing even unused depth conflicts instead of silently treating a different market input as the same execution. Replay validates the snapshot's schema and semantics: decimal configuration values and ranges, integer/boolean types, symbol status/identity shape, positive tick/step sizes, consistent price/quantity bounds, and positive minimum notional. If symbol rules are required, the snapshot must contain them. Replay then recomputes the digest; a malformed context or mismatch is an integrity failure. The snapshot includes the explicit `PAPER_EXECUTION_MODEL_VERSION` (currently `paper-depth-v1`), every `ExecutionConfig` setting, and the symbol's semantic exchange filters (tick/price bounds, market quantity bounds/step, and minimum notional); it deliberately excludes the rules refresh timestamp so a fresh exchange-info fetch with unchanged filters does not create a false conflict. Bump the model version whenever depth walking, chunk allocation, fee calculation, or other paper-fill semantics change. Reusing an event ID after an execution policy or symbol-filter change is rejected even when the resulting fill happens to be identical. Applications must still explicitly create/refresh the rules-aware simulator and pass it to `PaperTradingEngine`. The default simulator constructor remains backward-compatible and does not require rules unless configured.
- Operational cadence: build the rules-aware simulator at startup and refresh the full exchange-info snapshot every 12 hours (or sooner after a Binance filter-change notice). The default maximum accepted rule age is 24 hours. If a refresh fails, the prior complete mapping remains in place; it is automatically rejected once its configured age limit is exceeded.
- If market lot filters change while a position is open, a later close is quantized to the new step. If that leaves a residual below the new minimum quantity/notional, the simulator refuses the invalid close and keeps any protective-stop latch active; it never rounds up or over-closes. A full application must surface this residual as an operator-action condition.
- The engine sets `PaperEngineResult.operator_action_required=True` when a close is blocked by minimum quantity/notional, maximum per-order quantity, unavailable symbol rules, or missing/future-dated rule timestamps. Stale rules remain refreshable and do not set this flag. Orders above the per-order maximum are not automatically split in this core; they are surfaced for explicit handling.
- `PaperTradingEngine.execution_health(mark_prices, now)` provides proactive per-position diagnostics: rule availability/freshness and filter values, executable close quantity, suggested per-order close chunks when enabled, residual quantity after step rounding, protective-stop latch, and operator-action requirement. Supply current mark prices to make minimum-notional assessment complete; without a mark, the response reports `notional_check_available=False`.
- Binance USD-M documents `closePosition=true` for conditional `STOP_MARKET`/`TAKE_PROFIT_MARKET` close-all orders; it cannot be combined with `quantity` or `reduceOnly`. The docs do not state that this bypasses every market filter, so this paper core deliberately does not invent such a bypass. See the [official USDⓈ-M Futures trade documentation](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/trade).

- The risk governor rejects backwards equity snapshots. A second snapshot with the exact same timestamp may lower the accepted equity reference but cannot improve it; a higher value is accepted only with a newer timestamp. Persisted risk state requires `0 < daily_start_equity <= peak_equity` and `current_equity <= peak_equity`; the same invariant is enforced on ledger write and replay so a malformed baseline cannot suppress calculated daily loss.

## Funding-data semantics
- `get_premium_index(symbol)` reads the current `/fapi/v1/premiumIndex` snapshot. Its `last_funding_rate` is the latest published funding rate in a current market snapshot, accompanied by the next scheduled funding timestamp; it is not itself proof that a funding cash flow was applied to a particular open position.
- `get_funding_rate(symbol)` reads the most recent event from `/fapi/v1/fundingRate` history. It is treated as a settled funding event and returns its exchange `funding_time_ms`, `funding_mark_price`, `funding_rate`, and `rate_type` (`Regular` or `Special`). The funding-history mark price is the mark price associated with that funding fee charge, so do not substitute the current mark or premium-index snapshot when reconstructing a historical charge.
- `get_funding_history(symbol, start_time_ms=..., end_time_ms=..., limit=...)` retrieves a bounded history window for staging/reconciliation. It validates every record, requires strictly ascending unique event timestamps, preserves the exchange millisecond timestamp, and returns a deterministic `event_id` (`SYMBOL:fundingTime`). An empty history window is allowed; malformed or ambiguous records fail the entire request. This is an observation boundary only and never posts cash flow to the ledger.
- `AccountingLedger.record_funding_observation(...)` can append one of those validated events as `FUNDING_EVENT_OBSERVED`. This append-only staging record is idempotent by source event ID, preserves the exchange timestamp/rate/mark/type, is revalidated during replay, and has no effect on cash, realized PnL, fees, or position funding totals. It is deliberately separate from `record_funding(..., settlement_details=...)`, which applies a position-specific signed cash flow only after the exact historical exposure is known.
- `PaperTradingEngine.stage_funding_history(market_data=..., symbol=..., ...)` coordinates bounded history retrieval and appends each observation to the ledger. Overlapping polling windows are safe because source event IDs are deterministic; retries stage only missing events. Empty windows are no-ops. If a batch is interrupted after some observations are appended, rerunning the same window safely completes the rest. The method explicitly reports `accounting_changed=False` and never calls the funding cash-flow application path.
- `AccountingLedger.reconcile_funding_observation(event_id)` is a read-only report that maps one staged symbol-level event to every same-symbol position whose lifetime contains the exchange timestamp. It reconstructs signed quantity at that exact time (including partial closes) and calculates expected cash flow from the event mark/rate. Positions opened later or closed earlier are explicitly excluded; exact open/close timestamp ties are flagged as ambiguous. The report does not mutate accounting.
- `AccountingLedger.reconcile_funding_observations(...)` aggregates reports over a symbol/time window. It detects duplicate source timestamps and can identify missing events only when the caller supplies an independently sourced, sorted `expected_event_times_ms` list. Because funding intervals can vary, the ledger deliberately does not infer missing events from a fixed eight-hour schedule. The batch report includes eligible allocation count, ambiguous position-boundary count, coverage status, and `accounting_changed=False`. Staged event IDs are constrained to `SYMBOL:fundingTime` and replay enforces that identity.
- `PaperTradingEngine.apply_funding_observation(...)` exposes that explicit operation at the engine boundary and optionally refreshes the supplied mark-to-market snapshot after a successful application. The engine does not poll or auto-apply funding events.
- `AccountingLedger.apply_funding_observation(event_id, source_event_id, position_id)` is a separate explicit operation for one selected eligible position. It re-reads the staged source, reconstructs the historical signed quantity, derives the cash flow, and then records a position-specific funding event linked to the immutable source observation. The write transaction rechecks the source symbol/time/rate/mark/type and exposure; replay verifies the source link and rejects a second application of the same source event to the same position under another event ID. The caller must supply the application event ID. Nothing in polling or staging automatically invokes this operation. The final write and historical-quantity recheck occur under `BEGIN IMMEDIATE`, so a concurrent position close cannot race between quantity validation and funding persistence; a close and later-dated funding application serialize, and one conflicting operation fails closed.
- `AccountingLedger.audit_funding_observation_applications(event_id)` compares the expected eligible allocations from the read-only reconciliation report with linked `FUNDING_APPLIED` events. It reports applied/unapplied positions and cash-flow totals, flags unlinked legacy applications and conflicts, and does not mutate accounting. It can be rerun after restart to verify application state.
- The paper engine exports `calculate_funding_cash_flow(...)` as a pure Decimal calculation primitive: positive signed quantity means long, negative means short, positive cash flow means received, and negative means paid. It computes `-(signed_position_qty × event_mark_price × settled_funding_rate)` and rejects zero quantity or non-positive/non-finite mark prices. It is deliberately not wired to `apply_funding` yet: the caller must first reconstruct the actual signed quantity held at the event timestamp, including any earlier partial closes, and must persist/reconcile the source event metadata before automatic booking.
- `AccountingLedger.signed_position_quantity_at(position_id, at)` reconstructs the signed quantity held at an arbitrary funding-event timestamp by replaying the position's opening and partial/final close quantities by event time. It supports delayed funding events and correctly reduces quantity after earlier partial closes. It fails closed when the funding timestamp exactly ties an open or close event because the held quantity is ambiguous at that timestamp; it also rejects timestamps outside the position lifetime. This is a reconstruction primitive only, not automatic funding booking.
- `AccountingLedger.record_funding(..., settlement_details=...)` and `PaperTradingEngine.apply_funding(..., settlement_details=...)` optionally persist an auditable settled event containing the exchange funding rate, event mark price, `rateType`, signed quantity at the funding timestamp, and calculated cash flow. The ledger independently reconstructs the historical quantity inside its write transaction, verifies `cash_flow = -(signed_quantity × event_mark_price × settled_rate)`, and validates the same metadata again during restart replay. Event-ID retries compare the complete settlement payload; conflicting metadata is rejected. Legacy raw `record_funding` events remain supported without the optional metadata. Automatic market-data ingestion/booking remains disabled until the remaining integration and reconciliation tests are complete.
- Funding cash-flow accounting must be position-specific and idempotent: for a USDⓈ-M linear position, derive the signed cash flow from the signed position quantity, the event's mark price, and the settled event rate; preserve the event timestamp and type. Do not book a projected/current premium-index rate as realized funding, do not assume a fixed eight-hour interval, and do not apply one symbol's event to positions opened after or closed before its settlement timestamp. Funding-interval adjustments are exposed separately by Binance's funding-info endpoint and must be incorporated before forecasting the next event interval.
- Binance's current USDⓈ-M API documents `markPrice` in funding-history records as the mark price associated with the funding fee charge and `rateType` as `Regular` or `Special`. See [official market-data API documentation](https://developers.binance.info/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/market-data).

## Funding interval metadata and freshness
- The adapter fetches USD-M funding interval adjustments from Binance funding-info metadata and caches the response for 15 minutes. Binance returns adjustment records for affected symbols; symbols without an adjustment record use the standard eight-hour interval.
- Settled funding-rate/history freshness is calculated per symbol as its funding interval plus a five-minute grace period. A symbol adjusted to a shorter interval is not incorrectly treated as fresh for eight hours, and a standard-interval symbol is not incorrectly marked stale after fifteen minutes.
- If funding interval metadata cannot be fetched or validated, settled funding-rate/history retrieval fails closed rather than assigning an unverified freshness window. The current premium-index snapshot remains a separate channel and is not dependent on settled-history freshness.
- Official references: [Binance USD-M funding rate info](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Get-Funding-Rate-Info) and [Binance funding FAQ](https://www.binance.com/en/support/faq).

## Durable risk state and operator reset
- Risk equity updates are monotonic by timestamp. Older snapshots are ignored; same-timestamp snapshots may make the accepted equity more conservative but cannot improve it. Incomplete or stale mark-to-market snapshots do not advance or persist risk state. Before each engine equity update, the engine reloads the latest durable risk snapshot so separate engine instances share current latches and equity references. The ledger independently rejects lifetime-peak regressions, same-timestamp equity improvements, same-day daily-baseline changes, UTC-day regressions, and emergency-latch clears without an explicit approval marker. These transition checks also run when legacy snapshots lack timestamps: unorderable snapshots are treated conservatively, cannot improve equity, cannot change a same-day baseline, and cannot erase an established UTC day.
- Emergency drawdown and daily-loss pauses are durable latches. A UTC-day rollover may reset the daily-loss pause only when a positive new-day equity baseline is available; the lifetime emergency latch remains set until explicit operator approval and recovery above its drawdown threshold. Restoring an older persisted snapshot cannot clear either latch already active in memory; restore is conservative, not a reset operation.
- `PaperTradingEngine.reset_emergency_stop(operator_approved=True)` is the public reset boundary. It persists the cleared latch immediately. If durable persistence fails, the in-memory risk state is restored to the prior latched state so the process cannot continue trading on an unpersisted reset. The daily-loss pause is not cleared by emergency reset. Engine operations also share a process-wide lock keyed by ledger path/account. More importantly, each entry holds a SQLite `BEGIN IMMEDIATE` write reservation across shared-risk refresh, portfolio approval, fill validation, risk-state append, and position append; the nested ledger writes use savepoints. This serializes engine entry commits across independent processes using the same SQLite account. Route all entries through `PaperTradingEngine.open_position`; direct low-level ledger writes intentionally do not perform portfolio risk reservation. The risk snapshot and position event commit together; unexpected failure rolls both back and restores the pre-entry in-memory risk state. Nested ledger writes use savepoints so a rejected inner append cannot leak a partial event or abort unrelated outer work.

## Engine market-data gates
- `MarketDataHealth.ENTRY_REQUIRED` is mark price, order book, and klines; `POSITION_REQUIRED` is mark price and order book. The application/orchestrator must evaluate the appropriate per-symbol health gate and pass the resulting boolean into the paper-engine entry/stop APIs. The engine also independently validates captured order-book age and symbol-rule freshness; it does not own or infer the adapter's global health state.
- New entries fail before risk/execution mutation when the caller reports stale market data, the captured book is stale, required symbol rules are unavailable/stale, account marks are incomplete, or risk approval fails. When the corresponding hard limits are enabled, the engine derives daily entry count from durable UTC-day `POSITION_OPENED` events and same-symbol open count from the current ledger snapshot; caller-supplied counts can only raise these values, never lower them. If `correlation_limit` is enabled, the engine requires an operator-configured `correlation_groups` symbol-to-group mapping covering the candidate and every currently open symbol, then derives the correlated open count from that mapping. Missing group metadata fails closed with `CORRELATION_GROUP_UNAVAILABLE`; a scanner cannot bypass hard count limits by passing zero counts. The enabled correlation limit and normalized symbol/group mapping are stored as a fingerprinted append-only ledger configuration event. Engine reconstruction must supply the same policy; changing the mapping or disabling the configured limit is rejected until an explicit audited policy-change workflow is introduced. The complete hard `RiskConfig` (risk-per-trade, portfolio stop risk, daily loss, emergency drawdown, leverage, minimum notional, daily/same-symbol/correlation counts, and initial balance) is also stored as a fingerprinted append-only ledger event. Any restart with changed hard limits is rejected; policy changes require a future explicit audited migration rather than silently weakening protections. Risk-state writes and ledger replay also verify that emergency-stop and daily-loss latches are present whenever persisted equity references cross the configured thresholds; a tampered or inconsistent snapshot is rejected even if its event hash chain is recomputed.
- An unlatched protective stop is not triggered from stale market data. Once a stop is latched, the exit remains active across mark-feed outages and price rebounds, but each continuation still requires a fresh executable order book and valid current symbol rules. Manual closes likewise require a fresh executable book; they do not require the mark feed to be healthy when the captured book itself supplies a coherent mark snapshot.
- A recent fetch failure preserves last-known-good data and makes overall health DEGRADED. Freshness gates are age-based, so the last accepted value may remain within its configured freshness window; an application requiring stricter outage behavior should additionally reject DEGRADED status rather than relying on freshness alone.

## Market-data health and cache recovery
- A failed fetch increments failure counters and records the error without erasing the last accepted exchange-data timestamp. That prior value remains usable only until its channel-specific freshness limit expires; health status is DEGRADED while consecutive failures remain, even if the last accepted observation is still within its freshness window.
- A newly accepted, monotonic success resets consecutive failures and clears the last error. Older exchange timestamps and regressing receive timestamps are rejected; atomic batch acceptance prevents one stale symbol from partially refreshing the rest of a bulk response.
- Funding-interval adjustments are cached for 15 minutes. A refresh is published only after both response validation and market-data-health timestamp acceptance; a rejected/out-of-order refresh cannot replace the last accepted cache. Future-dated cache timestamps are treated as expired, not fresh. If an expired cache cannot be refreshed, settled funding freshness lookup fails closed rather than silently using expired interval metadata. Refresh requests are serialized across threads, and refresh failures are recorded before releasing the refresh lock so a later success cannot be overwritten by a delayed failure.
- Market-data entry/position readiness gates, status, and health snapshots evaluate all relevant channels inside one lock scope. A snapshot's channel freshness flags and top-level readiness/status therefore come from the same coherent state; per-channel bulk success publication remains atomic. Freshness limits must be finite positive numeric values (booleans and numeric strings are rejected), channel/symbol keys are validated, and failure summaries redact common credential assignments/Bearer tokens and remove non-printable characters.

## Candle data semantics
- `BinanceUsdMMarketData.get_klines(...)` accepts only supported USD-M intervals and validates candle open-time alignment to the UTC interval boundary, expected close-time duration, strict chronological ordering, contiguous coverage, and the requested response limit. Future candle opens and malformed/gapped responses fail closed.
- Closed candles are returned by default. With explicit `closed_only=False`, the current in-progress candle is included with `is_closed=False`; its freshness is anchored to the receive-time snapshot rather than its future close timestamp. This avoids incorrectly treating a live candle as future-dated data.
- Candle freshness uses the exchange close timestamp for completed candles and the receive-time snapshot for the in-progress candle. Strategy code should continue to prefer closed candles unless it explicitly handles live-bar updates and recalculation.

## Bulk market-data coverage
- `BinanceUsdMMarketData.get_mark_prices(expected_symbols=...)` and `get_24h_ticker(expected_symbols=...)` can verify a caller-owned scan universe (for example, the active symbols returned by `get_all_symbol_rules()`). Expected symbols are normalized to uppercase; empty or duplicate expected-symbol sets are rejected. If any expected symbol is absent, the entire bulk response is rejected before any returned symbol is marked fresh. Additional symbols returned by Binance are retained. Without `expected_symbols`, the adapter validates every returned record but cannot infer which symbols the caller intended to receive.

## Run tests
```bash
python -m unittest -v tests_v10_accounting tests_v10_risk tests_v10_execution tests_v10_engine tests_v10_market_data tests_v10_scanner tests_v10_intelligence tests_v10_strategies tests_v10_no_live_orders
```

Passing CI validates only these isolated unit tests. It does not establish profitability, production readiness, full v9.1 integration, or end-to-end operation.


## Observation-only multi-symbol scanner
- `PaperMarketScanner` validates complete caller-owned coverage for exchange rules, bulk mark prices, and 24-hour tickers before ranking the universe by quote volume.
- Per-symbol order-book and closed-kline failures are isolated and retained as rejection reasons; they cannot silently inherit another symbol's data or become entry-ready.
- Entry readiness requires fresh mark, order-book, kline, symbol-rule, and 24-hour ticker channels. The execution mark is taken from the same captured order-book snapshot; the bulk mark is retained separately for cross-checking.
- The scanner is observation-only. It does not generate signals, approve risk, mutate the ledger, or submit orders. A downstream candidate must still pass the independent paper-engine risk and execution gates.
- Run scanner tests with `python -m unittest -v tests_v10_scanner`.


## Immutable market context and regime assessment
- `MarketContextBuilder` creates per-symbol immutable context records from one scan cycle. It uses closed OHLCV candles, computes versioned EMA, return, ATR, realized-volatility, range, volume, wick, and spread features, and fingerprints the source inputs.
- Invalid candle/order-book data produces an invalid context; insufficient history or scanner-degraded data produces a non-entry-eligible context. Contexts never borrow another symbol's marks, book, candles, or health.
- `RegimeEngine` provides deterministic advisory classifications: bull trend, bear trend, sideways, breakout, exhaustion, or uncertain. It emits evidence, bounded classification confidence, secondary volatility conditions, and transition state.
- Regime confidence is not a trade win probability. Regime output cannot approve risk or execute trades. The existing paper engine remains the independent execution/risk authority.
- Feature and regime model versions are explicit. Changing feature semantics or classification thresholds requires a version bump and regression tests.
- Run intelligence tests with `python -m unittest -v tests_v10_intelligence`.


## Extensible strategy library and controlled discovery
- The six initial entries are starter examples only, not a strategy count or family limit. `StrategyRegistry` accepts additional versioned strategy IDs and new family labels without changing the core evaluator.
- Every registered strategy carries its own family, version, description, tags, and source metadata. The catalog can be grouped by family and fingerprinted so changes are auditable.
- `StrategyEvaluator` evaluates every registered implementation and emits only `NO_SIGNAL`, `INSUFFICIENT_EVIDENCE`, or `PROPOSED`; outputs carry the strategy ID and family. Each strategy has independent evidence history keyed by strategy ID.
- `StrategyDiscoveryQueue` stores research hypotheses with rationale, required features, target regimes, creator, status, and immutable fingerprint. A hypothesis is not executable code and is not automatically added to the live registry.
- Discovery, feature engineering, walk-forward/backtest orchestration, multiple-testing controls, promotion/retirement governance, and autonomous research agents are future layers. No candidate should be promoted from an attractive in-sample result alone.
- Missing history is `UNVALIDATED`; positive expectancy remains `EVIDENCE_REVIEW_REQUIRED`; negative expectancy is explicitly surfaced. All strategies remain proposals only and cannot set quantity, change portfolio state, approve risk, or invoke the paper engine.
- The starter rules are deterministic research baselines, not evidence of profitability. Historical evidence must come from audited completed paper trades before validation claims.
- Run strategy tests with `python -m unittest -v tests_v10_strategies`.


## Correlation-aware candidate aggregation
- `CandidateRanker` accepts outputs from every registered strategy, preserves `NO_SIGNAL` and `INSUFFICIENT_EVIDENCE` records, and blocks negative/unsupported validation states.
- Duplicate proposals for the same symbol, timeframe, and direction are deterministically deduplicated; the losing strategy's record remains with the winner ID.
- Ranking applies explicit, configurable penalties for estimated round-trip fees/spread, unvalidated evidence, review-required evidence, and repeated exposure to an explicitly supplied correlation group.
- Candidate-count and per-correlation-group limits are configurable. Every proposal is retained as selected, duplicate, correlation-limited, or ranked out; no silent drops.
- A selected candidate is still only a proposal. It has no quantity and cannot approve risk, mutate the ledger, or execute. Independent paper-engine risk approval remains mandatory.
- Correlation groups must be supplied from a separately validated source; absent groups default to symbol-level grouping and must not be mistaken for measured statistical correlations.
- Run tests with `python -m unittest -v tests_v10_candidates`.


## Append-only decision journal
- `DecisionJournal` stores scan, context, regime, strategy, candidate, risk, outcome, error, and correction events in a separate SQLite database.
- Events are canonicalized, sequenced, hash-chained, and protected by SQLite update/delete triggers. Corrections are appended as new events that reference prior event IDs; they never rewrite earlier decisions.
- Event IDs are idempotent: exact retries return the original event; reusing an ID with changed immutable content raises a conflict. Batch append is transactional.
- Journal startup and explicit audits verify sequence continuity, event metadata, canonical payloads, previous-hash links, and event hashes.
- Decision-journal schema v2 assigns each SQLite database a stable `journal_instance_id`, distinct from the configured logical `journal_id`. First-open creation is serialized; v1 databases migrate transactionally without rewriting their event hash chain. Missing or malformed v2 instance identity fails closed.
- Durable paper handoff requests bind to the exact journal instance as well as the accounting `account_id`. Pending recovery and completed-result verification reject a request whose recorded journal instance differs from the database currently being read.
- Decimal values are serialized as exact strings. Binary floating-point payload values are rejected. Dataclasses, mappings, and nested sequences are normalized into canonical JSON.
- The journal is an audit record, not the accounting ledger. It does not execute orders, approve risk, or mutate paper positions. Its availability must become a fail-closed dependency before candidate-to-risk orchestration is enabled.
- Run tests with `python -m unittest -v tests_v10_journal`.


## Scan-to-candidate decision pipeline
- `DecisionPipeline` connects the scanner's immutable `ScanCycle` to per-symbol `MarketContext`, regime assessments, every registered strategy evaluation, and correlation-aware candidate ranking.
- Historical evidence is supplied through a context/regime-scoped provider; no strategy may invent its own portfolio equity or risk state.
- One append-only journal batch records the scan, every symbol context/regime, every strategy result (including no-signal and insufficient evidence), and the full candidate batch.
- If context/regime/history/ranking processing fails, a `SYSTEM_ERROR` event is durably recorded and the pipeline returns no candidate batch. If journaling fails, candidate handoff is blocked.
- Exact cycle retries are idempotent through deterministic event IDs and journal conflict detection.
- This layer still does not call the independent risk governor or paper engine. Selected candidates are not orders and do not create positions.
- Run tests with `python -m unittest -v tests_v10_pipeline`.


## Explicit candidate-to-paper-engine handoff
- `PaperCandidateExecutor.execute_selected` accepts only candidate IDs explicitly selected by the ranked batch. It retrieves the matching source evaluation, scan context, and captured execution book.
- Unvalidated/review-required strategies are blocked by default. A caller must explicitly opt into `allow_unvalidated_paper=True` for research-only paper experiments; this does not enable live trading.
- Before calling the engine, the handoff request is appended to the decision journal. If this append fails, the paper engine is not called.
- All sizing, equity, open-position risk, daily limits, correlation checks, fees, execution constraints, and actual approval remain inside the independent `PaperTradingEngine` and `RiskGovernor`. The strategy/candidate layers cannot supply their own risk approval.
- The journal records the risk decision and paper execution result after the engine responds. If post-execution journaling fails, the executor latches new entries and requires reconciliation against the verified accounting ledger. Pending requests are detected after restart.
- Exact retries are idempotent and do not submit a second paper entry. No live exchange order interface exists.
- Run tests with `python -m unittest -v tests_v10_handoff`.


## Multi-symbol and interrupted-handoff recovery validation
- Integration tests construct a single multi-symbol scan cycle and verify each symbol receives its own market context and regime assessment.
- Correlation-group caps are exercised across simultaneously proposed candidates from different symbols.
- A crash-window test simulates durable request -> paper engine ledger open -> decision-journal result failure -> process restart -> reconciliation from the verified accounting ledger.
- The recovery test confirms the executor detects pending requests after restart and blocks subsequent handoffs until the ledger result is reconciled into the decision journal.


## Ledger-audited strategy performance evidence
- `StrategyPerformanceAnalyzer` verifies both the append-only decision journal and accounting ledger before deriving any evidence.
- A trade is eligible only after the paper ledger records a completed position close and the journal links its position ID to the original strategy evaluation and independent risk decision.
- Partial closes are aggregated into one completed position; funding cash flows are included. Open positions are excluded from completed-trade sample counts.
- Results are segmented by exact strategy ID, family, symbol, timeframe, and market regime. Metrics include completed sample count, win/loss/breakeven counts, net PnL, average net PnL, net expectancy in R, profit factor, and max drawdown in R.
- History can be supplied to the strategy evaluator by exact symbol/timeframe/regime. Only closed, attributed, risk-scored trades count.
- Positive historical expectancy is marked `EVIDENCE_REVIEW_REQUIRED`, never automatically `VALIDATED`. Small samples remain `INSUFFICIENT_SAMPLE`; negative expectancy is surfaced. Walk-forward and multiple-testing validation remain separate required work.
- Run tests with `python -m unittest -v tests_v10_performance`.


## Chronological walk-forward validation
- `WalkForwardValidator` consumes only the analyzer's ledger-derived closed-trade evidence, not hand-entered or in-sample strategy scores.
- Uses expanding chronological training windows followed by non-overlapping validation and out-of-sample test windows. It never shuffles trades.
- Uses realized net R outcomes, so recorded entry/exit fees and funding are included; gross returns alone cannot make a strategy pass.
- Requires positive train, validation, and test expectancy in every walk-forward fold, applies a test drawdown ceiling, and computes a one-sided sign-test p-value on out-of-sample wins/losses.
- Applies Benjamini-Hochberg false-discovery-rate correction across all tested strategy/context groups.
- A passing result is only `ELIGIBLE_FOR_OPERATOR_REVIEW`, never an automatic strategy promotion or `VALIDATED` status. Small samples and failed folds remain explicitly rejected/insufficient.
- Current validation is based on completed paper-trade evidence. Candle-level backtest generation, strategy parameter search controls, and independent prospective paper validation remain separate work.
- Run tests with `python -m unittest -v tests_v10_validation`.


## Bounded research and operator-governed strategy lifecycle
- `ParameterSearchPlanner` creates deterministic, bounded grid-search plans from explicit hypotheses. It rejects combinatorial explosions, duplicate values, floats, invalid cost assumptions, and overlapping/non-chronological data windows.
- Search plans carry explicit taker-fee and slippage assumptions, deterministic trial IDs, a strict global trial budget, and a sealed final-test window. Plans can be durably recorded in the decision journal.
- The planner does not execute strategies or run backtests. A future backtest runner must use only train/validation data for tuning and touch the sealed test window once for final evaluation.
- `StrategyLifecycleManager` replays append-only lifecycle events. Promotion to `PAPER_APPROVED` requires a passing walk-forward result, an acceptable BH q-value, a registered implementation, and an explicit operator approval reference.
- Paper approval is not a claim that the strategy is universally profitable or live-safe. It grants paper eligibility only. Retirement also requires an explicit operator approval reference and reason; retired strategies are excluded when the lifecycle manager is supplied to the evaluator.
- The approval reference is an audit field supplied by the caller, not cryptographic identity verification. No automatic self-modification, strategy promotion, or live trading is enabled.
- Run tests with `python -m unittest -v tests_v10_research tests_v10_lifecycle`.


### Lifecycle enforcement at the paper handoff
- Promotion now rechecks the full walk-forward evidence: minimum total sample count, all expected folds present, positive train/validation/test expectancy in every fold, no rejection reasons, and adjusted q-value within the report threshold.
- The paper executor checks current lifecycle state at handoff time, so a candidate selected before a strategy was retired cannot still be executed.
- A `PAPER_APPROVED` label without a matching durable lifecycle approval record is rejected. Explicit research-paper opt-in does not override retirement.


## Operator dashboard data contract
- `OperatorDashboardBuilder` produces a read-only structured snapshot for future Windows and iPhone clients: account equity/cash/PnL/fees, open positions and stops, per-symbol market/regime state, strategy evidence/lifecycle status, ranked candidates, recent audit events, and system health.
- It exposes no credentials, exchange secrets, order-submission method, or direct execution action. It reports paper-only status and keeps live trading disabled.
- Paper submission controls are enabled only when the candidate is selected, market context is entry-eligible, ledger and journal integrity pass, accounting marks are complete, no reconciliation is pending, and lifecycle/validation requirements are met.
- Dashboard integrity checks, account projections, event heads, recent journal events, pending-request state, and terminal handoff cross-store checks are read from consistent per-database SQLite snapshots. The dashboard does not claim an atomic transaction across the independent ledger and journal databases.
- A terminal journal result that conflicts with the accounting ledger (or belongs to another account/journal instance) forces reconciliation-required status and disables paper-submission controls, even when each database's own hash chain is valid.
- Missing marks suppress equity and paper-submission controls. Retired strategies and unverified PAPER_APPROVED labels are not offered as executable candidates.
- This is a backend view-model contract, not the finished desktop/mobile UI or installable app. UI design, navigation, packaging, QR distribution, and device testing remain separate product work.
- Run tests with `python -m unittest -v tests_v10_operator_dashboard`.


## Deterministic OHLCV historical replay
- `OHLCVReplayRunner` evaluates the registered strategy library only on completed historical candles. A signal at candle close enters no earlier than the next candle open, with adverse per-side slippage.
- Each strategy has at most one replay position at a time. Stop/target checks use candle high/low; if both are touched in one candle, the stop wins. Stop gaps fill at the worse bar open. Full exit is modeled at 2R; no partial take-profit logic is assumed.
- Entry and exit taker fees are charged. Each trade is emitted as `StrategyTradeEvidence` with net PnL and net R so the existing chronological walk-forward validator can consume replay outputs.
- The runner validates contiguous fixed-duration OHLCV candles, rejects malformed data and overlarge datasets, and fingerprints its inputs and assumptions. It does not fetch data, mutate the accounting ledger, call the risk engine, or place orders.
- Explicit limitations: historical funding settlements, liquidation, queue position, order-book depth, market impact, partial fills, portfolio-level shared risk/correlation, and strategy-specific partial exits are not modeled. Data-end exits are forced at the final close and labeled. Results are research evidence, not a promise of future profitability.
- Run tests with `python -m unittest -v tests_v10_replay`.


### Multi-symbol replay research and validation
- `ReplayResearchRunner.run_many` replays each supplied symbol independently, combines all resulting trade evidence, and runs one chronological validation report so Benjamini-Hochberg correction considers every strategy/symbol/timeframe/regime group included in that report.
- Replay trade IDs include symbol and timeframe to prevent collisions when different markets share timestamps and prices.
- This is not a shared-capital portfolio backtest: symbols do not compete for capital, correlated exposure, or portfolio drawdown. The report marks `portfolio_simulated=False` and lists this limitation.
- Stop gaps now fill at the worse bar open before adverse slippage; a stop gap is not assumed to fill at the more favorable stop trigger price.


## Public historical candle ingestion
- `HistoricalKlineFetcher` paginates the public USD-M Futures kline endpoint over an explicit millisecond start/end window and enforces a caller-specified maximum candle count.
- Every row is checked for exact 12-field exchange shape, interval alignment and duration, closed status, chronological continuity, duplicate/gap rejection, OHLC consistency, non-negative volume, and taker-buy volume bounds.
- The resulting immutable dataset records symbol, timeframe, requested range, fetch timestamp, public endpoint source label, model version, and SHA-256 fingerprint. It can be passed directly to `OHLCVReplayRunner` via `dataset.candles`.
- This fetcher does not write accounting or trading state and does not invoke order APIs. It requires a Binance USD-M market-data adapter/client and only calls the public `futures_klines` read endpoint.


### Reproducible end-to-end historical research job
- `HistoricalResearchJob` performs the public historical fetch for each requested symbol, runs independent next-bar replays, aggregates all trades, and creates one chronological walk-forward/multiple-testing report.
- The JSON report artifact includes per-symbol source fingerprints and requested time windows, replay assumptions, individual trade net PnL/fees/slippage/net R, and validation statuses/q-values. It is deterministic for identical inputs and a fixed generation timestamp.
- The report explicitly identifies the simulation as independent symbol replay, not a shared-capital portfolio backtest. Insufficient samples remain insufficient; the job cannot promote strategies or submit orders.

- Dataset provenance also reports actual first-open and last-closed timestamps separately from the requested window, so consumers can distinguish requested coverage from the candles actually returned.


### Historical funding settlements in replay
- `OHLCVReplayRunner.run` accepts optional historical funding events with timestamp, funding rate, and mark price. Funding is applied only when the settlement timestamp aligns exactly with a candle open and the position was already open before that timestamp.
- Positive funding rates debit longs and credit shorts; negative rates reverse the cash flow. Funding is included in trade net PnL and the `StrategyTradeEvidence.funding` field, separately from trading fees and gross trading PnL.
- Misaligned, duplicate, out-of-order, non-finite, or unreasonable funding events are rejected. Same-open entries do not receive a funding charge/credit.
- Historical ingestion can supply funding events to `HistoricalResearchJob.run(funding_events_by_symbol=...)`; funding is not silently assumed to be zero when callers have settlement data available.


### Public historical funding ingestion
- `HistoricalFundingFetcher` paginates the public USD-M funding-rate history endpoint, verifies symbol identity, event timestamps, rate type, finite bounded funding rates, positive settlement mark prices, and chronological uniqueness.
- `HistoricalResearchJob` now fetches funding history by default for each requested symbol and passes settlement events into replay. Set `include_funding=False` only when deliberately running a no-funding sensitivity test; caller-supplied `funding_events_by_symbol` can be used when funding data comes from a separately verified source.
- Funding datasets have their own requested/actual coverage, source label, event count, and SHA-256 fingerprint in the research artifact. Replay rejects settlement timestamps that cannot be aligned safely to the selected candle timeframe.


## Shared-risk multi-symbol portfolio replay
- `PortfolioReplayRunner` requires synchronized candle timestamps across symbols, evaluates signals on completed candles, ranks candidates deterministically across the universe, and fills at the following candle open with adverse slippage.
- Every entry is approved by the existing `RiskGovernor` using shared marked-to-market equity, current open-position stop risk/notional, daily trade count, same-symbol exposure, correlation groups, leverage, and portfolio stop-risk limits. At most one position per symbol is held, with a separate configurable total position cap.
- Funding settlements are applied at aligned candle opens before new entries. Fees, slippage, conservative stop-first intrabar ordering, stop-gap fills, and explicit data-end liquidation are included. Ending equity reconciles to the sum of trade net PnL.
- This remains historical paper simulation; it does not touch the accounting ledger or paper engine, and does not submit orders. Queue position, full depth/market impact, partial fills, and intra-candle funding/stop ordering remain approximations.


### Portfolio replay in the end-to-end research job
- `HistoricalResearchJob.run(include_portfolio=True)` adds an optional synchronized shared-capital portfolio simulation alongside the independent per-strategy/symbol replay and walk-forward report.
- The portfolio report includes shared ending equity, peak equity, maximum drawdown, approved/rejected entries, open-position high-water mark, per-trade fees/funding/slippage/net R, and risk-gate rejection reasons.
- Portfolio replay is opt-in because symbols must have identical candle timestamps. If listing dates, missing candles, or data gaps prevent synchronization, the portfolio job fails closed instead of silently aligning or filling missing bars.


## Dashboard JSON contract for desktop/mobile clients
- `snapshot_to_dict` and `snapshot_to_json` serialize the read-only operator dashboard into a versioned JSON schema for future Windows and iPhone clients.
- The serializer explicitly enumerates account, positions, markets, strategies, candidates, audit events, and health fields. It does not serialize arbitrary objects or unknown market-health keys. Recent audit entries expose only their event identity/type/time/hash metadata; journal event payloads are never included in dashboard JSON.
- Market-health serialization uses an allowlist; API keys, secrets, passwords, tokens, and unrecognized fields are excluded. Non-finite numbers and naive datetimes are rejected.
- Approved health status/source/freshness values, timezone-aware timestamps, finite non-negative ages, non-negative counters, and boolean stale flags are validated before serialization. The read-only route returns only a generic internal_error response if serialization fails; exception details are never returned to the client.
- Every serialized identifier and descriptive string is length-bounded, control-character-free, and checked for common credential-assignment/Bearer patterns. Financial/ranking values must be finite decimal strings, counts and flags are type-checked, and event hashes must be valid SHA-256 hex. Invalid data is rejected rather than echoed.
- This is a data/API contract only. It does not yet include a running HTTP server, authentication/session management, frontend screens, desktop installer, iOS package, QR distribution, or device verification.
