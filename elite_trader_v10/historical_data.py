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
from .replay import INTERVAL_MS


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
            candles=tuple(rows),
            source=self.SOURCE,
            fingerprint=fingerprint,
            model_version=HISTORICAL_DATA_MODEL_VERSION,
        )
