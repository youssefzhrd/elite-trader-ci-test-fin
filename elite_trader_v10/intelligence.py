"""Immutable market contexts and deterministic, advisory regime assessments."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
import hashlib
import json
from types import MappingProxyType
from typing import Any, Mapping, Optional

from .scanner import ScanCycle, SymbolScan

MARKET_CONTEXT_SCHEMA_VERSION = "market-context-v1"
FEATURE_VERSION = "ohlcv-features-v1"
REGIME_MODEL_VERSION = "rule-regime-v1"
MIN_CONTEXT_CANDLES = 30


def _d(value: Any, field: str) -> Decimal:
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a valid decimal") from exc
    if not result.is_finite():
        raise ValueError(f"{field} must be finite")
    return result


def _canonical(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, Mapping):
        return {str(k): _canonical(v) for k, v in sorted(value.items(), key=lambda x: str(x[0]))}
    if isinstance(value, (tuple, list)):
        return [_canonical(v) for v in value]
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    return str(value)


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, (tuple, list)):
        return tuple(_freeze(v) for v in value)
    return value


def _fingerprint(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(_canonical(payload), sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _mean(values: list[Decimal]) -> Decimal:
    if not values:
        raise ValueError("cannot average an empty sequence")
    return sum(values, Decimal("0")) / Decimal(len(values))


def _ema(values: list[Decimal], period: int) -> Decimal:
    if not values or period <= 0:
        raise ValueError("EMA requires values and a positive period")
    alpha = Decimal("2") / Decimal(period + 1)
    current = values[0]
    for value in values[1:]:
        current = alpha * value + (Decimal("1") - alpha) * current
    return current


def _stddev(values: list[Decimal]) -> Decimal:
    if len(values) < 2:
        return Decimal("0")
    average = _mean(values)
    variance = _mean([(value - average) ** 2 for value in values])
    return variance.sqrt()


@dataclass(frozen=True)
class MarketContext:
    context_id: str
    cycle_id: str
    symbol: str
    timeframe: str
    as_of_ms: int
    latest_closed_candle_ms: Optional[int]
    schema_version: str
    feature_version: str
    source_fingerprint: str
    mark_price: Optional[Decimal]
    spread_bps: Optional[Decimal]
    quote_volume_24h: Decimal
    candles: tuple[Mapping[str, Any], ...]
    features: Mapping[str, Any]
    data_health: Mapping[str, Any]
    context_status: str
    entry_eligible: bool
    rejection_reasons: tuple[str, ...]


@dataclass(frozen=True)
class RegimeAssessment:
    assessment_id: str
    context_id: str
    symbol: str
    timeframe: str
    as_of_ms: int
    primary_regime: str
    secondary_conditions: tuple[str, ...]
    confidence: Decimal
    transition_state: str
    previous_regime: Optional[str]
    evidence: tuple[str, ...]
    model_version: str
    input_fingerprint: str


class MarketContextBuilder:
    """Build isolated, immutable features from one scanner result per symbol."""

    def __init__(self, *, min_candles: int = MIN_CONTEXT_CANDLES) -> None:
        if isinstance(min_candles, bool) or not isinstance(min_candles, int) or min_candles < 30:
            raise ValueError("min_candles must be an integer of at least 30")
        self.min_candles = min_candles

    def build_cycle(self, cycle: ScanCycle) -> Mapping[str, MarketContext]:
        if not isinstance(cycle, ScanCycle):
            raise TypeError("cycle must be a ScanCycle")
        contexts = {symbol: self.build(cycle, item) for symbol, item in cycle.results.items()}
        return MappingProxyType(contexts)

    def build(self, cycle: ScanCycle, item: SymbolScan) -> MarketContext:
        if not isinstance(cycle, ScanCycle) or not isinstance(item, SymbolScan):
            raise TypeError("build requires a ScanCycle and SymbolScan")
        if item.symbol not in cycle.results or cycle.results[item.symbol] is not item:
            raise ValueError("symbol scan must belong to the supplied cycle")
        if not isinstance(cycle.created_at, datetime) or cycle.created_at.tzinfo is None:
            raise ValueError("scan cycle timestamp must be timezone-aware")
        as_of_ms = int(cycle.created_at.timestamp() * 1000)
        reasons = list(item.rejection_reasons)
        parsed: list[dict[str, Any]] = []
        status = "HEALTHY"
        features: dict[str, Any] = {}
        spread_bps: Optional[Decimal] = None
        mark_price: Optional[Decimal] = None
        latest_close_ms: Optional[int] = None

        try:
            mark_price = _d(item.mark_price, "mark price")
            if mark_price <= 0:
                raise ValueError("mark price must be positive")
            book = item.order_book
            if book is None:
                raise ValueError("order book is unavailable")
            bids = getattr(book, "bids", ())
            asks = getattr(book, "asks", ())
            if not bids or not asks:
                raise ValueError("order book must contain bid and ask depth")
            best_bid = _d(getattr(bids[0], "price", None), "best bid")
            best_ask = _d(getattr(asks[0], "price", None), "best ask")
            if best_bid <= 0 or best_ask <= best_bid:
                raise ValueError("order book spread is invalid")
            midpoint = (best_bid + best_ask) / Decimal("2")
            spread_bps = (best_ask - best_bid) / midpoint * Decimal("10000")

            previous_open = previous_close = None
            for index, raw in enumerate(item.candles):
                if not isinstance(raw, Mapping):
                    raise ValueError(f"candle {index} must be a mapping")
                open_ms = int(raw["open_time_ms"])
                close_ms = int(raw["close_time_ms"])
                if open_ms <= 0 or close_ms <= open_ms:
                    raise ValueError(f"candle {index} timestamps are invalid")
                if previous_open is not None and open_ms <= previous_open:
                    raise ValueError("candles must be strictly chronological")
                if previous_close is not None and open_ms != previous_close + 1:
                    raise ValueError("candles contain a missing interval")
                if raw.get("is_closed") is not True:
                    raise ValueError("market context accepts closed candles only")
                candle = {
                    "open_time_ms": open_ms,
                    "close_time_ms": close_ms,
                    "open": _d(raw["open"], f"candle {index} open"),
                    "high": _d(raw["high"], f"candle {index} high"),
                    "low": _d(raw["low"], f"candle {index} low"),
                    "close": _d(raw["close"], f"candle {index} close"),
                    "volume": _d(raw["volume"], f"candle {index} volume"),
                    "quote_volume": _d(raw.get("quote_volume", "0"), f"candle {index} quote volume"),
                    "is_closed": True,
                }
                if min(candle["open"], candle["high"], candle["low"], candle["close"]) <= 0:
                    raise ValueError(f"candle {index} OHLC prices must be positive")
                if candle["high"] < max(candle["open"], candle["close"], candle["low"]):
                    raise ValueError(f"candle {index} high is inconsistent")
                if candle["low"] > min(candle["open"], candle["close"], candle["high"]):
                    raise ValueError(f"candle {index} low is inconsistent")
                if candle["volume"] < 0 or candle["quote_volume"] < 0:
                    raise ValueError(f"candle {index} volume cannot be negative")
                parsed.append(candle)
                previous_open, previous_close = open_ms, close_ms
            if parsed:
                latest_close_ms = parsed[-1]["close_time_ms"]
            if len(parsed) < self.min_candles:
                status = "DEGRADED"
                reasons.append(f"INSUFFICIENT_CLOSED_CANDLES:{len(parsed)}<{self.min_candles}")
            else:
                features = self._features(parsed, spread_bps)
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            status = "INVALID"
            reasons.append(f"CONTEXT_INVALID:{exc}")
            parsed = []
            features = {}
            spread_bps = None
            mark_price = None
            latest_close_ms = None

        if status == "HEALTHY" and not item.entry_data_ready:
            status = "DEGRADED"
        entry_eligible = status == "HEALTHY" and item.entry_data_ready
        candle_view = tuple(_freeze(candle) for candle in parsed)
        health_view = _freeze(item.market_health or {})
        book_fingerprint = None
        if item.order_book is not None:
            book_fingerprint = {
                "captured_at": getattr(item.order_book, "captured_at", None),
                "mark_price_at": getattr(item.order_book, "mark_price_at", None),
                "bids": [
                    (getattr(level, "price", None), getattr(level, "quantity", None))
                    for level in getattr(item.order_book, "bids", ())
                ],
                "asks": [
                    (getattr(level, "price", None), getattr(level, "quantity", None))
                    for level in getattr(item.order_book, "asks", ())
                ],
            }
        source_fingerprint = _fingerprint({
            "cycle_fingerprint": cycle.universe_fingerprint,
            "symbol": item.symbol,
            "timeframe": cycle.interval,
            "mark_price": mark_price,
            "spread_bps": spread_bps,
            "book": book_fingerprint,
            "candles": parsed,
            "feature_version": FEATURE_VERSION,
        })
        context_id = _fingerprint({
            "cycle_id": cycle.cycle_id,
            "symbol": item.symbol,
            "timeframe": cycle.interval,
            "as_of_ms": as_of_ms,
            "source_fingerprint": source_fingerprint,
            "schema_version": MARKET_CONTEXT_SCHEMA_VERSION,
        })
        return MarketContext(
            context_id=context_id,
            cycle_id=cycle.cycle_id,
            symbol=item.symbol,
            timeframe=cycle.interval,
            as_of_ms=as_of_ms,
            latest_closed_candle_ms=latest_close_ms,
            schema_version=MARKET_CONTEXT_SCHEMA_VERSION,
            feature_version=FEATURE_VERSION,
            source_fingerprint=source_fingerprint,
            mark_price=mark_price,
            spread_bps=spread_bps,
            quote_volume_24h=item.quote_volume_24h,
            candles=candle_view,
            features=MappingProxyType(features),
            data_health=health_view,
            context_status=status,
            entry_eligible=entry_eligible,
            rejection_reasons=tuple(reasons),
        )

    @staticmethod
    def _features(candles: list[dict[str, Any]], spread_bps: Decimal) -> dict[str, Any]:
        closes = [x["close"] for x in candles]
        highs = [x["high"] for x in candles]
        lows = [x["low"] for x in candles]
        volumes = [x["volume"] for x in candles]
        last = candles[-1]
        returns = [
            (closes[i] / closes[i - 1] - Decimal("1")) * Decimal("100")
            for i in range(1, len(closes))
        ]
        true_ranges = []
        for i, candle in enumerate(candles):
            previous = closes[i - 1] if i else candle["close"]
            true_ranges.append(max(
                candle["high"] - candle["low"],
                abs(candle["high"] - previous),
                abs(candle["low"] - previous),
            ))
        atr = _mean(true_ranges[-14:])
        atr_pct = atr / closes[-1] * Decimal("100")
        ema_fast = _ema(closes[-26:], 12)
        ema_slow = _ema(closes[-50:], 26)
        ema_spread_pct = (ema_fast / ema_slow - Decimal("1")) * Decimal("100")
        realized_vol = _stddev(returns[-20:])
        prior_high = max(highs[-21:-1])
        prior_low = min(lows[-21:-1])
        range_width = prior_high - prior_low
        range_position = (
            (closes[-1] - prior_low) / range_width if range_width > 0 else Decimal("0.5")
        )
        prior_volume = _mean(volumes[-21:-1])
        volume_ratio = volumes[-1] / prior_volume if prior_volume > 0 else Decimal("0")
        candle_range = last["high"] - last["low"]
        upper_wick = last["high"] - max(last["open"], last["close"])
        lower_wick = min(last["open"], last["close"]) - last["low"]
        upper_wick_ratio = upper_wick / candle_range if candle_range > 0 else Decimal("0")
        lower_wick_ratio = lower_wick / candle_range if candle_range > 0 else Decimal("0")
        return {
            "return_1_pct": returns[-1],
            "return_5_pct": (closes[-1] / closes[-6] - Decimal("1")) * Decimal("100"),
            "return_20_pct": (closes[-1] / closes[-21] - Decimal("1")) * Decimal("100"),
            "ema_fast": ema_fast,
            "ema_slow": ema_slow,
            "ema_fast_distance_pct": (closes[-1] / ema_fast - Decimal("1")) * Decimal("100"),
            "ema_spread_pct": ema_spread_pct,
            "atr": atr,
            "atr_pct": atr_pct,
            "realized_vol_20_pct": realized_vol,
            "range_position_20": range_position,
            "prior_20_high": prior_high,
            "prior_20_low": prior_low,
            "breakout_up": closes[-1] > prior_high,
            "breakout_down": closes[-1] < prior_low,
            "volume_ratio_20": volume_ratio,
            "upper_wick_ratio": upper_wick_ratio,
            "lower_wick_ratio": lower_wick_ratio,
            "spread_bps": spread_bps,
        }


class RegimeEngine:
    """Deterministic regime classifier; confidence is not a trade win probability."""

    def assess(
        self,
        context: MarketContext,
        previous: Optional[RegimeAssessment] = None,
    ) -> RegimeAssessment:
        if not isinstance(context, MarketContext):
            raise TypeError("context must be a MarketContext")
        if previous is not None:
            if not isinstance(previous, RegimeAssessment):
                raise TypeError("previous must be a RegimeAssessment")
            if previous.symbol != context.symbol or previous.timeframe != context.timeframe:
                raise ValueError("previous regime must belong to the same symbol and timeframe")
            if previous.as_of_ms >= context.as_of_ms:
                raise ValueError("regime assessments must advance in time")

        features = context.features
        regime = "UNCERTAIN"
        confidence = Decimal("0")
        evidence: list[str] = []
        secondary: list[str] = []
        if context.context_status == "HEALTHY" and features:
            atr_pct = features["atr_pct"]
            ema_spread = features["ema_spread_pct"]
            return_20 = features["return_20_pct"]
            return_1 = features["return_1_pct"]
            volume_ratio = features["volume_ratio_20"]
            upper_wick = features["upper_wick_ratio"]
            lower_wick = features["lower_wick_ratio"]
            if atr_pct >= Decimal("2"):
                secondary.append("VOLATILITY_HIGH")
            elif atr_pct <= Decimal("0.35"):
                secondary.append("VOLATILITY_LOW")

            breakout_up = features["breakout_up"]
            breakout_down = features["breakout_down"]
            wick_rejection = max(upper_wick, lower_wick) >= Decimal("0.45")
            reversal = (
                (return_1 > 0 and features["return_5_pct"] < 0)
                or (return_1 < 0 and features["return_5_pct"] > 0)
            )
            if (breakout_up or breakout_down) and volume_ratio >= Decimal("1.3"):
                regime = "BREAKOUT"
                evidence.extend(("BREAKOUT_UP" if breakout_up else "BREAKOUT_DOWN", "VOLUME_EXPANSION"))
                confidence = min(Decimal("0.98"), Decimal("0.65") + min(
                    Decimal("0.30"), (volume_ratio - Decimal("1.3")) / Decimal("5")
                ))
            elif (
                volume_ratio >= Decimal("1.8")
                and wick_rejection
                and (reversal or abs(return_1) >= max(atr_pct, Decimal("0.1")))
            ):
                regime = "EXHAUSTION"
                evidence.extend(("VOLUME_SPIKE", "LONG_WICK_REJECTION"))
                confidence = min(Decimal("0.90"), Decimal("0.58") + min(
                    Decimal("0.28"), (volume_ratio - Decimal("1.8")) / Decimal("5")
                ))
            elif ema_spread >= Decimal("0.25") and return_20 >= Decimal("0.5"):
                regime = "BULL_TREND"
                evidence.extend(("EMA_ALIGNMENT_BULLISH", "POSITIVE_20_BAR_RETURN"))
                confidence = min(Decimal("0.97"), Decimal("0.60") + min(
                    Decimal("0.32"), (abs(ema_spread) + abs(return_20)) / Decimal("10")
                ))
            elif ema_spread <= Decimal("-0.25") and return_20 <= Decimal("-0.5"):
                regime = "BEAR_TREND"
                evidence.extend(("EMA_ALIGNMENT_BEARISH", "NEGATIVE_20_BAR_RETURN"))
                confidence = min(Decimal("0.97"), Decimal("0.60") + min(
                    Decimal("0.32"), (abs(ema_spread) + abs(return_20)) / Decimal("10")
                ))
            elif abs(ema_spread) <= Decimal("0.20") and abs(return_20) <= Decimal("0.60"):
                regime = "SIDEWAYS"
                evidence.extend(("EMA_SPREAD_COMPRESSED", "20_BAR_RETURN_NEAR_FLAT"))
                confidence = Decimal("0.70")
            else:
                evidence.append("NO_REGIME_RULE_MET")
                confidence = Decimal("0.25")
        else:
            evidence.append("CONTEXT_NOT_HEALTHY")

        previous_regime = previous.primary_regime if previous else None
        if previous is None or regime == "UNCERTAIN":
            transition = "UNCONFIRMED"
        elif previous_regime == regime:
            transition = "STABLE"
        elif confidence >= Decimal("0.65"):
            transition = "TRANSITIONING"
        else:
            transition = "EMERGING"

        fingerprint = _fingerprint({
            "context_id": context.context_id,
            "model_version": REGIME_MODEL_VERSION,
            "primary_regime": regime,
            "secondary_conditions": secondary,
            "confidence": confidence,
            "transition_state": transition,
            "previous_regime": previous_regime,
            "evidence": evidence,
        })
        return RegimeAssessment(
            assessment_id=fingerprint[:32],
            context_id=context.context_id,
            symbol=context.symbol,
            timeframe=context.timeframe,
            as_of_ms=context.as_of_ms,
            primary_regime=regime,
            secondary_conditions=tuple(secondary),
            confidence=confidence,
            transition_state=transition,
            previous_regime=previous_regime,
            evidence=tuple(evidence),
            model_version=REGIME_MODEL_VERSION,
            input_fingerprint=fingerprint,
        )
