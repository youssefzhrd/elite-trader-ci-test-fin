"""Paginated, provenance-preserving public USD-M historical candle ingestion."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from types import MappingProxyType
from typing import Any, Mapping, Optional

from .market_data import (
    BinanceUsdMMarketData, _decimal, _expected_kline_close_time_ms,
    _integer_value, _normalize_symbol, _utc, _valid_kline_open_time,
)
from .replay import INTERVAL_MS, OHLCVReplayRunner, ReplayResearchReport, ReplayResearchRunner
from .validation import WalkForwardValidator
from .portfolio_replay import PortfolioReplayResult, PortfolioReplayRunner


HISTORICAL_DATA_MODEL_VERSION = "binance-usdm-historical-klines-v1"


class HistoricalDataError(RuntimeError):
    """Historical exchange data failed integrity or pagination checks."""


@dataclass(frozen=True)
class HistoricalKlineDataset:
    symbol: str
    timeframe: str
    requested_start_ms: int
    requested_end_ms: int
    fetched_at_ms: int
    actual_start_ms: int
    actual_end_ms: int
    candles: tuple[Mapping[str, Any], ...]
    source: str
    fingerprint: str
    model_version: str


class HistoricalKlineFetcher:
    """Fetch closed USD-M candles in bounded pages; never writes trading state."""

    SOURCE = "binance_usdm_public_futures_klines"

    def __init__(self, market_data: BinanceUsdMMarketData) -> None:
        if not isinstance(market_data, BinanceUsdMMarketData):
            raise TypeError("market_data must be a BinanceUsdMMarketData adapter")
        self.market_data = market_data

    def fetch(
        self,
        symbol: str,
        timeframe: str,
        *,
        start_time_ms: int,
        end_time_ms: int,
        page_limit: int = 1500,
        max_candles: int = 100_000,
        now: Optional[datetime] = None,
    ) -> HistoricalKlineDataset:
        symbol = _normalize_symbol(symbol)
        if timeframe not in INTERVAL_MS:
            raise HistoricalDataError("timeframe is not supported by the deterministic replay engine")
        for name, value in (("start_time_ms", start_time_ms), ("end_time_ms", end_time_ms)):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise HistoricalDataError(f"{name} must be a positive integer")
        if end_time_ms < start_time_ms:
            raise HistoricalDataError("end_time_ms must not precede start_time_ms")
        if isinstance(page_limit, bool) or not isinstance(page_limit, int) or not 1 <= page_limit <= 1500:
            raise HistoricalDataError("page_limit must be between 1 and 1500")
        if isinstance(max_candles, bool) or not isinstance(max_candles, int) or not 1 <= max_candles <= 500_000:
            raise HistoricalDataError("max_candles must be between 1 and 500000")
        fetched_at = _utc(now)
        now_ms = int(fetched_at.timestamp() * 1000)
        if end_time_ms > now_ms:
            raise HistoricalDataError("requested historical end time cannot be in the future")

        rows: list[Mapping[str, Any]] = []
        cursor = start_time_ms
        previous_close_ms: Optional[int] = None
        while cursor <= end_time_ms:
            try:
                raw_page = self.market_data.client.futures_klines(
                    symbol=symbol, interval=timeframe,
                    startTime=cursor, endTime=end_time_ms, limit=page_limit,
                )
            except Exception as exc:
                raise HistoricalDataError(f"public historical kline request failed: {exc}") from exc
            if not isinstance(raw_page, (list, tuple)):
                raise HistoricalDataError("historical kline page must be a sequence")
            if len(raw_page) > page_limit:
                raise HistoricalDataError("historical kline page exceeds requested limit")
            if not raw_page:
                break

            page_last_close: Optional[int] = None
            reached_requested_end = False
            for index, raw in enumerate(raw_page):
                if not isinstance(raw, (list, tuple)) or len(raw) != 12:
                    raise HistoricalDataError(f"historical row {index} must contain exactly 12 fields")
                try:
                    opened = _integer_value(raw[0], "historical kline open time")
                    closed = _integer_value(raw[6], "historical kline close time")
                    if opened < cursor or opened > end_time_ms:
                        raise ValueError("open timestamp is outside the requested page window")
                    if not _valid_kline_open_time(timeframe, opened):
                        raise ValueError("open timestamp is not aligned to the exchange interval")
                    if closed != _expected_kline_close_time_ms(timeframe, opened):
                        raise ValueError("close timestamp does not match the requested interval")
                    if closed > end_time_ms:
                        # The caller asked for a strict end boundary; do not include a
                        # candle that extends beyond it or request the same partial bar again.
                        reached_requested_end = True
                        break
                    if closed >= now_ms:
                        raise ValueError("historical response contains an unfinished candle")
                    if previous_close_ms is not None and opened != previous_close_ms + 1:
                        raise ValueError("historical candle sequence has a gap or duplicate")
                    candle = {
                        "open_time_ms": opened,
                        "open": _decimal(raw[1], "historical open"),
                        "high": _decimal(raw[2], "historical high"),
                        "low": _decimal(raw[3], "historical low"),
                        "close": _decimal(raw[4], "historical close"),
                        "volume": _decimal(raw[5], "historical volume"),
                        "close_time_ms": closed,
                        "quote_volume": _decimal(raw[7], "historical quote volume"),
                        "trades": _integer_value(raw[8], "historical trade count"),
                        "taker_buy_base": _decimal(raw[9], "historical taker buy base"),
                        "taker_buy_quote": _decimal(raw[10], "historical taker buy quote"),
                        "is_closed": True,
                    }
                    if min(candle[k] for k in ("open", "high", "low", "close")) <= 0:
                        raise ValueError("historical OHLC prices must be positive")
                    if candle["high"] < max(candle["open"], candle["close"], candle["low"]):
                        raise ValueError("historical high is inconsistent")
                    if candle["low"] > min(candle["open"], candle["close"], candle["high"]):
                        raise ValueError("historical low is inconsistent")
                    if any(candle[k] < 0 for k in (
                        "volume", "quote_volume", "trades", "taker_buy_base", "taker_buy_quote"
                    )):
                        raise ValueError("historical volume and trade counts cannot be negative")
                    if candle["taker_buy_base"] > candle["volume"]:
                        raise ValueError("historical taker-buy base exceeds total base volume")
                    if candle["taker_buy_quote"] > candle["quote_volume"]:
                        raise ValueError("historical taker-buy quote exceeds total quote volume")
                except (TypeError, ValueError, KeyError) as exc:
                    raise HistoricalDataError(f"historical row {index} rejected: {exc}") from exc
                rows.append(MappingProxyType(candle))
                previous_close_ms = closed
                page_last_close = closed
                if len(rows) > max_candles:
                    raise HistoricalDataError("historical dataset exceeds max_candles")

            if reached_requested_end or page_last_close is None:
                break
            next_cursor = page_last_close + 1
            if next_cursor <= cursor:
                raise HistoricalDataError("historical pagination cursor did not advance")
            if len(raw_page) < page_limit:
                break
            cursor = next_cursor

        if not rows:
            raise HistoricalDataError("no fully closed candles were returned in the requested window")
        canonical = [
            {
                key: (format(value, "f") if isinstance(value, Decimal) else value)
                for key, value in candle.items()
            }
            for candle in rows
        ]
        fingerprint_payload = {
            "model_version": HISTORICAL_DATA_MODEL_VERSION,
            "source": self.SOURCE,
            "symbol": symbol,
            "timeframe": timeframe,
            "requested_start_ms": start_time_ms,
            "requested_end_ms": end_time_ms,
            "candles": canonical,
        }
        fingerprint = hashlib.sha256(
            json.dumps(fingerprint_payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return HistoricalKlineDataset(
            symbol=symbol,
            timeframe=timeframe,
            requested_start_ms=start_time_ms,
            requested_end_ms=end_time_ms,
            fetched_at_ms=now_ms,
            actual_start_ms=int(rows[0]["open_time_ms"]),
            actual_end_ms=int(rows[-1]["close_time_ms"]),
            candles=tuple(rows),
            source=self.SOURCE,
            fingerprint=fingerprint,
            model_version=HISTORICAL_DATA_MODEL_VERSION,
        )



@dataclass(frozen=True)
class HistoricalResearchReport:
    job_id: str
    generated_at_ms: int
    datasets: tuple[HistoricalKlineDataset, ...]
    funding_datasets: tuple[HistoricalFundingDataset, ...]
    replay_report: ReplayResearchReport
    portfolio_report: Optional[PortfolioReplayResult]
    model_version: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "generated_at_ms": self.generated_at_ms,
            "model_version": self.model_version,
            "datasets": [
                {
                    "symbol": item.symbol,
                    "timeframe": item.timeframe,
                    "requested_start_ms": item.requested_start_ms,
                    "requested_end_ms": item.requested_end_ms,
                    "fetched_at_ms": item.fetched_at_ms,
                    "actual_start_ms": item.actual_start_ms,
                    "actual_end_ms": item.actual_end_ms,
                    "candle_count": len(item.candles),
                    "source": item.source,
                    "fingerprint": item.fingerprint,
                    "model_version": item.model_version,
                }
                for item in self.datasets
            ],
            "funding_datasets": [
                {
                    "symbol": item.symbol,
                    "requested_start_ms": item.requested_start_ms,
                    "requested_end_ms": item.requested_end_ms,
                    "fetched_at_ms": item.fetched_at_ms,
                    "actual_start_ms": item.actual_start_ms,
                    "actual_end_ms": item.actual_end_ms,
                    "event_count": len(item.events),
                    "source": item.source,
                    "fingerprint": item.fingerprint,
                    "model_version": item.model_version,
                }
                for item in self.funding_datasets
            ],
            "replay": {
                "report_id": self.replay_report.report_id,
                "combined_trade_count": self.replay_report.combined_trade_count,
                "portfolio_simulated": self.replay_report.portfolio_simulated,
                "limitations": list(self.replay_report.limitations),
                "symbols": [
                    {
                        "symbol": result.symbol,
                        "timeframe": result.timeframe,
                        "report_id": result.report_id,
                        "data_fingerprint": result.data_fingerprint,
                        "trade_count": len(result.trades),
                        "funding_event_count": result.funding_event_count,
                        "assumptions": dict(result.assumptions),
                        "trades": [
                            {
                                "position_id": trade.evidence.position_id,
                                "strategy_id": trade.evidence.strategy_id,
                                "regime": trade.evidence.regime,
                                "entry_time_ms": trade.entry_time_ms,
                                "exit_time_ms": trade.exit_time_ms,
                                "entry_price": format(trade.entry_price, "f"),
                                "exit_price": format(trade.exit_price, "f"),
                                "quantity": format(trade.quantity, "f"),
                                "exit_reason": trade.exit_reason,
                                "gross_pnl": format(trade.gross_pnl, "f"),
                                "fees": format(trade.fees, "f"),
                                "funding": format(trade.funding, "f"),
                                "slippage_cost": format(trade.slippage_cost, "f"),
                                "net_pnl": format(trade.evidence.net_pnl, "f"),
                                "risk_amount": format(trade.evidence.risk_amount, "f"),
                                "net_r": format(trade.evidence.net_r, "f"),
                            }
                            for trade in result.trades
                        ],
                    }
                    for result in self.replay_report.replay_results
                ],
                "validation": {
                    "report_id": self.replay_report.validation_report.report_id,
                    "tested_group_count": self.replay_report.validation_report.tested_group_count,
                    "eligible_for_review_count": self.replay_report.validation_report.eligible_for_review_count,
                    "false_discovery_rate": format(
                        self.replay_report.validation_report.false_discovery_rate, "f"
                    ),
                    "results": [
                        {
                            "strategy_id": result.strategy_id,
                            "symbol": result.symbol,
                            "timeframe": result.timeframe,
                            "regime": result.regime,
                            "sample_count": result.sample_count,
                            "status": result.status,
                            "raw_p_value": None if result.raw_p_value is None else format(result.raw_p_value, "f"),
                            "adjusted_q_value": None if result.adjusted_q_value is None else format(result.adjusted_q_value, "f"),
                            "rejection_reasons": list(result.rejection_reasons),
                        }
                        for result in self.replay_report.validation_report.results
                    ],
                },
            },
            "portfolio": None if self.portfolio_report is None else {
                "report_id": self.portfolio_report.report_id,
                "model_version": self.portfolio_report.model_version,
                "timeframe": self.portfolio_report.timeframe,
                "symbols": list(self.portfolio_report.symbols),
                "initial_equity": format(self.portfolio_report.initial_equity, "f"),
                "ending_equity": format(self.portfolio_report.ending_equity, "f"),
                "peak_equity": format(self.portfolio_report.peak_equity, "f"),
                "max_drawdown_pct": format(self.portfolio_report.max_drawdown_pct, "f"),
                "trade_count": self.portfolio_report.trade_count,
                "rejected_entry_count": self.portfolio_report.rejected_entry_count,
                "max_open_positions_observed": self.portfolio_report.max_open_positions_observed,
                "rejection_reasons": list(self.portfolio_report.rejection_reasons),
                "assumptions": dict(self.portfolio_report.assumptions),
                "data_fingerprint": self.portfolio_report.data_fingerprint,
                "trades": [
                    {
                        "position_id": trade.evidence.position_id,
                        "symbol": trade.evidence.symbol,
                        "strategy_id": trade.evidence.strategy_id,
                        "regime": trade.evidence.regime,
                        "entry_time_ms": trade.entry_time_ms,
                        "exit_time_ms": trade.exit_time_ms,
                        "entry_price": format(trade.entry_price, "f"),
                        "exit_price": format(trade.exit_price, "f"),
                        "quantity": format(trade.quantity, "f"),
                        "exit_reason": trade.exit_reason,
                        "gross_pnl": format(trade.gross_pnl, "f"),
                        "fees": format(trade.fees, "f"),
                        "funding": format(trade.funding, "f"),
                        "slippage_cost": format(trade.slippage_cost, "f"),
                        "net_pnl": format(trade.evidence.net_pnl, "f"),
                        "risk_amount": format(trade.evidence.risk_amount, "f"),
                        "net_r": format(trade.evidence.net_r, "f"),
                    }
                    for trade in self.portfolio_report.trades
                ],
            },
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))


class HistoricalResearchJob:
    """One reproducible public-data -> replay -> walk-forward research operation."""

    MODEL_VERSION = "historical-research-job-v1"

    def __init__(
        self,
        fetcher: HistoricalKlineFetcher,
        *,
        replay_runner: Optional[OHLCVReplayRunner] = None,
        validator: Optional[WalkForwardValidator] = None,
        funding_fetcher: Optional[HistoricalFundingFetcher] = None,
        portfolio_runner: Optional[PortfolioReplayRunner] = None,
    ) -> None:
        if not isinstance(fetcher, HistoricalKlineFetcher):
            raise TypeError("fetcher must be a HistoricalKlineFetcher")
        if funding_fetcher is not None and not isinstance(funding_fetcher, HistoricalFundingFetcher):
            raise TypeError("funding_fetcher must be a HistoricalFundingFetcher")
        if portfolio_runner is not None and not isinstance(portfolio_runner, PortfolioReplayRunner):
            raise TypeError("portfolio_runner must be a PortfolioReplayRunner")
        self.fetcher = fetcher
        self.funding_fetcher = funding_fetcher or HistoricalFundingFetcher(fetcher.market_data)
        self.replay_engine = replay_runner or OHLCVReplayRunner()
        self.replay_research = ReplayResearchRunner(
            replay_runner=self.replay_engine,
            validator=validator,
        )
        self.portfolio_runner = portfolio_runner or PortfolioReplayRunner(
            registry=self.replay_engine.registry
        )

    def run(
        self,
        symbols: Any,
        timeframe: str,
        *,
        start_time_ms: int,
        end_time_ms: int,
        page_limit: int = 1500,
        max_candles_per_symbol: int = 100_000,
        now: Optional[datetime] = None,
        funding_events_by_symbol: Optional[Mapping[str, Any]] = None,
        include_funding: bool = True,
        include_portfolio: bool = False,
    ) -> HistoricalResearchReport:
        if not isinstance(symbols, (list, tuple)) or not symbols:
            raise HistoricalDataError("symbols must be a non-empty list or tuple")
        normalized = tuple(_normalize_symbol(item) for item in symbols)
        if len(set(normalized)) != len(normalized):
            raise HistoricalDataError("symbols must be unique after normalization")
        if not isinstance(include_funding, bool) or not isinstance(include_portfolio, bool):
            raise HistoricalDataError("include_funding and include_portfolio must be boolean")
        generated_at_ms = int(_utc(now).timestamp() * 1000)
        generated_at = datetime.fromtimestamp(generated_at_ms / 1000, tz=timezone.utc)
        datasets = tuple(
            self.fetcher.fetch(
                symbol, timeframe,
                start_time_ms=start_time_ms,
                end_time_ms=end_time_ms,
                page_limit=page_limit,
                max_candles=max_candles_per_symbol,
                now=datetime.fromtimestamp(generated_at_ms / 1000, tz=timezone.utc),
            )
            for symbol in normalized
        )
        funding_datasets: tuple[HistoricalFundingDataset, ...] = ()
        effective_funding = funding_events_by_symbol
        if funding_events_by_symbol is None and include_funding:
            funding_datasets = tuple(
                self.funding_fetcher.fetch(
                    symbol,
                    start_time_ms=start_time_ms,
                    end_time_ms=end_time_ms,
                    page_limit=min(page_limit, 1000),
                    max_events=max_candles_per_symbol,
                    now=generated_at,
                )
                for symbol in normalized
            )
            effective_funding = {
                dataset.symbol: tuple({
                    "funding_time_ms": event["funding_time_ms"],
                    "funding_rate": event["funding_rate"],
                    "mark_price": event["mark_price"],
                } for event in dataset.events)
                for dataset in funding_datasets
            }
        replay = self.replay_research.run_many(
            {item.symbol: item.candles for item in datasets},
            timeframe=timeframe,
            funding_by_symbol=effective_funding,
        )
        portfolio_report = None
        if include_portfolio:
            portfolio_report = self.portfolio_runner.run(
                {item.symbol: item.candles for item in datasets},
                timeframe=timeframe,
                funding_by_symbol=effective_funding,
            )
        payload = {
            "model_version": self.MODEL_VERSION,
            "generated_at_ms": generated_at_ms,
            "datasets": [(item.symbol, item.fingerprint) for item in datasets],
            "funding_datasets": [(item.symbol, item.fingerprint) for item in funding_datasets],
            "replay_report_id": replay.report_id,
            "portfolio_report_id": None if portfolio_report is None else portfolio_report.report_id,
        }
        job_id = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()[:32]
        return HistoricalResearchReport(
            job_id=job_id,
            generated_at_ms=generated_at_ms,
            datasets=datasets,
            funding_datasets=funding_datasets,
            replay_report=replay,
            portfolio_report=portfolio_report,
            model_version=self.MODEL_VERSION,
        )


@dataclass(frozen=True)
class HistoricalFundingDataset:
    symbol: str
    requested_start_ms: int
    requested_end_ms: int
    fetched_at_ms: int
    actual_start_ms: Optional[int]
    actual_end_ms: Optional[int]
    events: tuple[Mapping[str, Any], ...]
    source: str
    fingerprint: str
    model_version: str


class HistoricalFundingFetcher:
    """Paginated public USD-M funding-rate history with immutable provenance."""

    SOURCE = "binance_usdm_public_futures_funding_rate"

    def __init__(self, market_data: BinanceUsdMMarketData) -> None:
        if not isinstance(market_data, BinanceUsdMMarketData):
            raise TypeError("market_data must be a BinanceUsdMMarketData adapter")
        self.market_data = market_data

    def fetch(
        self,
        symbol: str,
        *,
        start_time_ms: int,
        end_time_ms: int,
        page_limit: int = 1000,
        max_events: int = 100_000,
        now: Optional[datetime] = None,
    ) -> HistoricalFundingDataset:
        symbol = _normalize_symbol(symbol)
        for name, value in (("start_time_ms", start_time_ms), ("end_time_ms", end_time_ms)):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise HistoricalDataError(f"{name} must be a positive integer")
        if end_time_ms < start_time_ms:
            raise HistoricalDataError("funding end_time_ms must not precede start_time_ms")
        if isinstance(page_limit, bool) or not isinstance(page_limit, int) or not 1 <= page_limit <= 1000:
            raise HistoricalDataError("funding page_limit must be between 1 and 1000")
        if isinstance(max_events, bool) or not isinstance(max_events, int) or not 1 <= max_events <= 500_000:
            raise HistoricalDataError("max_events must be between 1 and 500000")
        fetched_at = _utc(now)
        now_ms = int(fetched_at.timestamp() * 1000)
        if end_time_ms > now_ms:
            raise HistoricalDataError("requested funding end time cannot be in the future")

        events: list[Mapping[str, Any]] = []
        cursor = start_time_ms
        previous_time: Optional[int] = None
        while cursor <= end_time_ms:
            try:
                raw_page = self.market_data.client.futures_funding_rate(
                    symbol=symbol, startTime=cursor, endTime=end_time_ms, limit=page_limit
                )
            except Exception as exc:
                raise HistoricalDataError(f"public funding-history request failed: {exc}") from exc
            if not isinstance(raw_page, (list, tuple)):
                raise HistoricalDataError("funding-history page must be a sequence")
            if len(raw_page) > page_limit:
                raise HistoricalDataError("funding-history page exceeds requested limit")
            if not raw_page:
                break

            page_last_time: Optional[int] = None
            for index, raw in enumerate(raw_page):
                if not isinstance(raw, Mapping):
                    raise HistoricalDataError(f"funding row {index} must be an object")
                try:
                    row_symbol = _normalize_symbol(raw.get("symbol"))
                    if row_symbol != symbol:
                        raise ValueError("funding response symbol does not match request")
                    timestamp = _integer_value(raw.get("fundingTime"), "fundingTime")
                    if timestamp < cursor or timestamp > end_time_ms or timestamp > now_ms:
                        raise ValueError("funding timestamp is outside the requested closed window")
                    if previous_time is not None and timestamp <= previous_time:
                        raise ValueError("funding events are duplicated or out of chronological order")
                    rate = _decimal(raw.get("fundingRate"), "fundingRate")
                    mark = _decimal(raw.get("markPrice"), "markPrice")
                    rate_type = raw.get("rateType")
                    if abs(rate) > Decimal("0.05") or mark <= 0:
                        raise ValueError("funding rate or mark price is outside accepted bounds")
                    if rate_type not in ("Regular", "Special"):
                        raise ValueError("funding rateType must be Regular or Special")
                except (TypeError, ValueError) as exc:
                    raise HistoricalDataError(f"funding row {index} rejected: {exc}") from exc
                events.append(MappingProxyType({
                    "event_id": f"{symbol}:{timestamp}",
                    "symbol": symbol,
                    "funding_time_ms": timestamp,
                    "funding_rate": rate,
                    "mark_price": mark,
                    "rate_type": rate_type,
                }))
                previous_time = timestamp
                page_last_time = timestamp
                if len(events) > max_events:
                    raise HistoricalDataError("funding dataset exceeds max_events")

            if page_last_time is None:
                break
            next_cursor = page_last_time + 1
            if next_cursor <= cursor:
                raise HistoricalDataError("funding pagination cursor did not advance")
            if len(raw_page) < page_limit:
                break
            cursor = next_cursor

        canonical = [
            {
                key: (format(value, "f") if isinstance(value, Decimal) else value)
                for key, value in event.items()
            }
            for event in events
        ]
        fingerprint_payload = {
            "model_version": HISTORICAL_DATA_MODEL_VERSION,
            "source": self.SOURCE,
            "symbol": symbol,
            "requested_start_ms": start_time_ms,
            "requested_end_ms": end_time_ms,
            "events": canonical,
        }
        fingerprint = hashlib.sha256(
            json.dumps(fingerprint_payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return HistoricalFundingDataset(
            symbol=symbol,
            requested_start_ms=start_time_ms,
            requested_end_ms=end_time_ms,
            fetched_at_ms=now_ms,
            actual_start_ms=events[0]["funding_time_ms"] if events else None,
            actual_end_ms=events[-1]["funding_time_ms"] if events else None,
            events=tuple(events),
            source=self.SOURCE,
            fingerprint=fingerprint,
            model_version=HISTORICAL_DATA_MODEL_VERSION,
        )
