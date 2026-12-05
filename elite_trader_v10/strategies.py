"""Extensible strategy library and proposal-only evaluation framework.

Strategy outputs never approve risk, size a position, mutate the portfolio, or
submit orders. Unvalidated ideas remain explicitly marked for paper research.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import hashlib
import json
from types import MappingProxyType
from typing import Any, Callable, Mapping, Optional

from .intelligence import MarketContext, RegimeAssessment

STRATEGY_MODEL_VERSION = "extensible-registry-rules-v2"
INITIAL_STRATEGY_IDS = (
    "trend_following",
    "breakout",
    "pullback",
    "momentum",
    "reversal",
    "range_trading",
)
# Backward-compatible name for the original starter set; registry capacity is not limited to it.
STRATEGY_IDS = INITIAL_STRATEGY_IDS
VALID_ACTIONS = ("NO_SIGNAL", "INSUFFICIENT_EVIDENCE", "PROPOSED")


def _d(value: Any, field: str) -> Decimal:
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a valid decimal") from exc
    if not result.is_finite():
        raise ValueError(f"{field} must be finite")
    return result


def _fingerprint(payload: Mapping[str, Any]) -> str:
    def clean(value: Any) -> Any:
        if isinstance(value, Decimal):
            return format(value, "f")
        if isinstance(value, Mapping):
            return {str(k): clean(v) for k, v in sorted(value.items(), key=lambda x: str(x[0]))}
        if isinstance(value, (list, tuple)):
            return [clean(v) for v in value]
        return value
    raw = json.dumps(clean(payload), sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class StrategyDefinition:
    strategy_id: str
    version: str
    rule: Callable[[MarketContext, RegimeAssessment], tuple[Optional[str], Decimal, tuple[str, ...]]]
    family: str = "custom"
    description: str = ""
    tags: tuple[str, ...] = ()
    source: str = "built_in_research_baseline"


@dataclass(frozen=True)
class StrategyEvaluation:
    evaluation_id: str
    context_id: str
    regime_assessment_id: str
    symbol: str
    timeframe: str
    strategy_id: str
    strategy_family: str
    strategy_version: str
    action: str
    direction: Optional[str]
    score: Decimal
    confidence: Decimal
    evidence_count: int
    validation_status: str
    entry_price: Optional[Decimal]
    stop_price: Optional[Decimal]
    target_1_price: Optional[Decimal]
    target_2_price: Optional[Decimal]
    reward_risk_ratio: Optional[Decimal]
    estimated_round_trip_fee_bps: Decimal
    spread_bps: Optional[Decimal]
    evidence: tuple[str, ...]
    rejection_reasons: tuple[str, ...]
    model_version: str


class StrategyRegistry:
    """Versioned registry; strategies are pure evaluators and have no execution API."""

    def __init__(self, definitions: Optional[list[StrategyDefinition]] = None) -> None:
        self._definitions: dict[str, StrategyDefinition] = {}
        for definition in definitions or self._builtins():
            self.register(definition)

    @staticmethod
    def _builtins() -> list[StrategyDefinition]:
        def trend(context, regime):
            if regime.primary_regime == "BULL_TREND":
                return "LONG", Decimal("0.8"), ("BULL_TREND", "EMA_ALIGNMENT")
            if regime.primary_regime == "BEAR_TREND":
                return "SHORT", Decimal("0.8"), ("BEAR_TREND", "EMA_ALIGNMENT")
            return None, Decimal("0"), ("REGIME_NOT_TRENDING",)

        def breakout(context, regime):
            if regime.primary_regime != "BREAKOUT":
                return None, Decimal("0"), ("REGIME_NOT_BREAKOUT",)
            if "BREAKOUT_UP" in regime.evidence:
                return "LONG", Decimal("0.9"), ("BREAKOUT_UP", "VOLUME_EXPANSION")
            if "BREAKOUT_DOWN" in regime.evidence:
                return "SHORT", Decimal("0.9"), ("BREAKOUT_DOWN", "VOLUME_EXPANSION")
            return None, Decimal("0"), ("BREAKOUT_DIRECTION_UNAVAILABLE",)

        def pullback(context, regime):
            if regime.primary_regime not in ("BULL_TREND", "BEAR_TREND"):
                return None, Decimal("0"), ("REGIME_NOT_TRENDING",)
            distance = context.features["ema_fast_distance_pct"]
            if regime.primary_regime == "BULL_TREND" and Decimal("-0.35") <= distance <= Decimal("0.35"):
                return "LONG", Decimal("0.75"), ("BULL_TREND", "PRICE_NEAR_FAST_EMA")
            if regime.primary_regime == "BEAR_TREND" and Decimal("-0.35") <= distance <= Decimal("0.35"):
                return "SHORT", Decimal("0.75"), ("BEAR_TREND", "PRICE_NEAR_FAST_EMA")
            return None, Decimal("0"), ("NO_CONFIRMED_EMA_PULLBACK",)

        def momentum(context, regime):
            if regime.primary_regime not in ("BULL_TREND", "BEAR_TREND", "BREAKOUT"):
                return None, Decimal("0"), ("REGIME_NOT_DIRECTIONAL",)
            momentum_value = context.features["return_5_pct"]
            volume = context.features["volume_ratio_20"]
            if abs(momentum_value) < Decimal("0.8") or volume < Decimal("1.2"):
                return None, Decimal("0"), ("MOMENTUM_OR_VOLUME_BELOW_THRESHOLD",)
            return (
                "LONG" if momentum_value > 0 else "SHORT",
                Decimal("0.7"),
                ("FIVE_BAR_MOMENTUM", "VOLUME_CONFIRMATION"),
            )

        def reversal(context, regime):
            if regime.primary_regime != "EXHAUSTION":
                return None, Decimal("0"), ("REGIME_NOT_EXHAUSTION",)
            if context.features["upper_wick_ratio"] > context.features["lower_wick_ratio"]:
                return "SHORT", Decimal("0.7"), ("UPPER_WICK_REJECTION", "EXHAUSTION_REGIME")
            return "LONG", Decimal("0.7"), ("LOWER_WICK_REJECTION", "EXHAUSTION_REGIME")

        def range_trading(context, regime):
            if regime.primary_regime != "SIDEWAYS":
                return None, Decimal("0"), ("REGIME_NOT_SIDEWAYS",)
            position = context.features["range_position_20"]
            if position <= Decimal("0.15"):
                return "LONG", Decimal("0.7"), ("LOWER_RANGE_EXTREME", "SIDEWAYS_REGIME")
            if position >= Decimal("0.85"):
                return "SHORT", Decimal("0.7"), ("UPPER_RANGE_EXTREME", "SIDEWAYS_REGIME")
            return None, Decimal("0"), ("PRICE_NOT_AT_RANGE_EXTREME",)

        return [
            StrategyDefinition("trend_following", "trend-v1", trend, "trend", "EMA-aligned directional baseline", ("ema", "trend"), "initial_baseline"),
            StrategyDefinition("breakout", "breakout-v1", breakout, "breakout", "Regime-confirmed volume breakout baseline", ("volume", "breakout"), "initial_baseline"),
            StrategyDefinition("pullback", "pullback-v1", pullback, "pullback", "Trend pullback toward fast EMA baseline", ("ema", "retest"), "initial_baseline"),
            StrategyDefinition("momentum", "momentum-v1", momentum, "momentum", "Five-bar momentum with volume confirmation", ("return", "volume"), "initial_baseline"),
            StrategyDefinition("reversal", "reversal-v1", reversal, "reversal", "Exhaustion wick-rejection baseline", ("wick", "exhaustion"), "initial_baseline"),
            StrategyDefinition("range_trading", "range-v1", range_trading, "mean_reversion", "Sideways-range extreme baseline", ("range", "mean_reversion"), "initial_baseline"),
        ]

    def register(self, definition: StrategyDefinition) -> None:
        if not isinstance(definition, StrategyDefinition):
            raise TypeError("definition must be a StrategyDefinition")
        import re
        if not isinstance(definition.strategy_id, str) or not re.fullmatch(r"[a-z][a-z0-9_]{1,63}", definition.strategy_id):
            raise ValueError("strategy_id must be a stable lowercase identifier")
        if not isinstance(definition.family, str) or not re.fullmatch(r"[a-z][a-z0-9_]{1,63}", definition.family):
            raise ValueError("strategy family must be a stable lowercase identifier")
        if not isinstance(definition.version, str) or not definition.version.strip():
            raise ValueError("strategy version must be non-empty")
        if not isinstance(definition.description, str) or not isinstance(definition.source, str):
            raise ValueError("strategy description and source must be strings")
        if not isinstance(definition.tags, tuple) or any(not isinstance(tag, str) or not tag.strip() for tag in definition.tags):
            raise ValueError("strategy tags must be a tuple of non-empty strings")
        if not callable(definition.rule):
            raise TypeError("strategy rule must be callable")
        if definition.strategy_id in self._definitions:
            raise ValueError(f"strategy already registered: {definition.strategy_id}")
        self._definitions[definition.strategy_id] = definition

    @property
    def definitions(self) -> Mapping[str, StrategyDefinition]:
        return MappingProxyType(dict(self._definitions))

    def by_family(self, family: str) -> tuple[StrategyDefinition, ...]:
        return tuple(item for item in self._definitions.values() if item.family == family)

    def catalog_fingerprint(self) -> str:
        return _fingerprint({
            key: {"version": item.version, "family": item.family,
                  "description": item.description, "tags": item.tags, "source": item.source}
            for key, item in self._definitions.items()
        })


@dataclass(frozen=True)
class StrategyHypothesis:
    """A research idea only; it contains no executable strategy code."""
    hypothesis_id: str
    strategy_id: str
    family: str
    title: str
    rationale: str
    required_features: tuple[str, ...]
    target_regimes: tuple[str, ...]
    created_by: str
    status: str = "PROPOSED"
    fingerprint: str = ""


class StrategyDiscoveryQueue:
    """Collects hypotheses for controlled research; never auto-registers or executes them."""

    VALID_STATUSES = ("PROPOSED", "RESEARCHING", "BACKTEST_REQUIRED", "REJECTED", "APPROVED_FOR_IMPLEMENTATION")

    def __init__(self) -> None:
        self._items: dict[str, StrategyHypothesis] = {}

    def submit(self, hypothesis: StrategyHypothesis) -> StrategyHypothesis:
        import re
        if not isinstance(hypothesis, StrategyHypothesis):
            raise TypeError("hypothesis must be a StrategyHypothesis")
        if not re.fullmatch(r"[a-z][a-z0-9_]{1,63}", hypothesis.strategy_id):
            raise ValueError("hypothesis strategy_id must be a stable lowercase identifier")
        if not re.fullmatch(r"[a-z][a-z0-9_]{1,63}", hypothesis.family):
            raise ValueError("hypothesis family must be a stable lowercase identifier")
        if not hypothesis.title.strip() or not hypothesis.rationale.strip() or not hypothesis.created_by.strip():
            raise ValueError("hypothesis title, rationale, and creator are required")
        if not hypothesis.required_features or any(not x.strip() for x in hypothesis.required_features):
            raise ValueError("hypothesis must specify required features")
        if hypothesis.status != "PROPOSED":
            raise ValueError("new hypotheses must start in PROPOSED status")
        if hypothesis.hypothesis_id in self._items:
            raise ValueError("duplicate hypothesis_id")
        fingerprint = _fingerprint({
            "strategy_id": hypothesis.strategy_id, "family": hypothesis.family,
            "title": hypothesis.title, "rationale": hypothesis.rationale,
            "required_features": hypothesis.required_features,
            "target_regimes": hypothesis.target_regimes, "created_by": hypothesis.created_by,
        })
        stored = StrategyHypothesis(**{**hypothesis.__dict__, "fingerprint": fingerprint})
        self._items[stored.hypothesis_id] = stored
        return stored

    @property
    def items(self) -> Mapping[str, StrategyHypothesis]:
        return MappingProxyType(dict(self._items))


class StrategyEvaluator:
    """Evaluate every registered strategy and return proposals without execution."""

    def __init__(
        self,
        registry: Optional[StrategyRegistry] = None,
        *,
        taker_fee_rate: Any = "0.0005",
        stop_atr_multiple: Any = "1.5",
        lifecycle_manager: Any = None,
    ) -> None:
        self.registry = registry or StrategyRegistry()
        self.taker_fee_rate = _d(taker_fee_rate, "taker_fee_rate")
        self.stop_atr_multiple = _d(stop_atr_multiple, "stop_atr_multiple")
        self.lifecycle_manager = lifecycle_manager
        if not Decimal("0") <= self.taker_fee_rate <= Decimal("0.01"):
            raise ValueError("taker_fee_rate must be between 0 and 1%")
        if self.stop_atr_multiple <= 0:
            raise ValueError("stop_atr_multiple must be positive")

    @staticmethod
    def _history(history: Optional[Mapping[str, Any]], strategy_id: str) -> tuple[int, Optional[Decimal]]:
        if history is None:
            return 0, None
        if not isinstance(history, Mapping):
            raise ValueError("history must be a mapping keyed by strategy_id")
        item = history.get(strategy_id, {})
        if not isinstance(item, Mapping):
            raise ValueError(f"history for {strategy_id} must be a mapping")
        count = item.get("evidence_count", 0)
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValueError(f"evidence_count for {strategy_id} must be a non-negative integer")
        expectancy = item.get("net_expectancy_r")
        return count, None if expectancy is None else _d(expectancy, f"{strategy_id} net_expectancy_r")

    def evaluate_all(
        self,
        context: MarketContext,
        regime: RegimeAssessment,
        history: Optional[Mapping[str, Any]] = None,
    ) -> tuple[StrategyEvaluation, ...]:
        if not isinstance(context, MarketContext) or not isinstance(regime, RegimeAssessment):
            raise TypeError("evaluate_all requires a MarketContext and RegimeAssessment")
        if context.context_id != regime.context_id:
            raise ValueError("regime assessment does not match market context")
        if context.symbol != regime.symbol or context.timeframe != regime.timeframe:
            raise ValueError("regime assessment symbol/timeframe mismatch")
        evaluations = []
        for strategy_id, definition in self.registry.definitions.items():
            try:
                if self.lifecycle_manager is not None and self.lifecycle_manager.is_retired(strategy_id):
                    evaluations.append(self._insufficient(
                        context, regime, definition, "STRATEGY_RETIRED", 0
                    ))
                    continue
                if not context.entry_eligible or not context.features:
                    evaluations.append(self._insufficient(
                        context, regime, definition, "CONTEXT_NOT_ENTRY_ELIGIBLE", 0
                    ))
                    continue
                direction, strength, evidence = definition.rule(context, regime)
                if direction not in (None, "LONG", "SHORT"):
                    raise ValueError("strategy returned an invalid direction")
                if not Decimal("0") <= strength <= Decimal("1"):
                    raise ValueError("strategy strength must be in [0, 1]")
                count, expectancy = self._history(history, strategy_id)
                if direction is None:
                    evaluations.append(self._no_signal(context, regime, definition, evidence, count))
                    continue
                if not context.entry_eligible or context.mark_price is None or not context.features:
                    evaluations.append(self._insufficient(
                        context, regime, definition, "CONTEXT_NOT_ENTRY_ELIGIBLE", count
                    ))
                    continue
                atr = _d(context.features.get("atr"), "ATR")
                if atr <= 0:
                    evaluations.append(self._insufficient(
                        context, regime, definition, "ATR_UNAVAILABLE", count
                    ))
                    continue
                entry = _d(context.mark_price, "entry mark")
                distance = atr * self.stop_atr_multiple
                if direction == "LONG":
                    stop, target1, target2 = entry - distance, entry + distance, entry + distance * 2
                else:
                    stop, target1, target2 = entry + distance, entry - distance, entry - distance * 2
                if min(entry, stop, target1, target2) <= 0:
                    evaluations.append(self._insufficient(
                        context, regime, definition, "INVALID_PROPOSAL_PRICE_GEOMETRY", count
                    ))
                    continue
                validation = (
                    "PAPER_APPROVED"
                    if self.lifecycle_manager is not None and self.lifecycle_manager.is_paper_approved(strategy_id)
                    else "UNVALIDATED"
                    if count < 30 or expectancy is None
                    else "NEGATIVE_HISTORICAL_EXPECTANCY"
                    if expectancy <= 0
                    else "EVIDENCE_REVIEW_REQUIRED"
                )
                score = min(
                    Decimal("100"),
                    max(Decimal("0"), regime.confidence * Decimal("60") + strength * Decimal("40")),
                )
                evaluations.append(self._proposal(
                    context, regime, definition, direction, score, regime.confidence,
                    count, validation, entry, stop, target1, target2, evidence,
                ))
            except Exception as exc:
                evaluations.append(self._insufficient(
                    context, regime, definition, f"EVALUATOR_ERROR:{type(exc).__name__}:{exc}", 0
                ))
        return tuple(evaluations)

    def _base(self, context, regime, definition, action, direction, score, confidence, count,
              validation, entry, stop, target1, target2, evidence, reasons):
        payload = {
            "context_id": context.context_id,
            "regime_assessment_id": regime.assessment_id,
            "strategy_id": definition.strategy_id,
            "strategy_family": definition.family,
            "strategy_version": definition.version,
            "action": action,
            "direction": direction,
            "score": score,
            "evidence_count": count,
            "evidence": evidence,
            "reasons": reasons,
        }
        return StrategyEvaluation(
            evaluation_id=_fingerprint(payload)[:32],
            context_id=context.context_id,
            regime_assessment_id=regime.assessment_id,
            symbol=context.symbol,
            timeframe=context.timeframe,
            strategy_id=definition.strategy_id,
            strategy_family=definition.family,
            strategy_version=definition.version,
            action=action,
            direction=direction,
            score=score,
            confidence=confidence,
            evidence_count=count,
            validation_status=validation,
            entry_price=entry,
            stop_price=stop,
            target_1_price=target1,
            target_2_price=target2,
            reward_risk_ratio=Decimal("2") if action == "PROPOSED" else None,
            estimated_round_trip_fee_bps=self.taker_fee_rate * Decimal("20000"),
            spread_bps=context.spread_bps,
            evidence=tuple(evidence),
            rejection_reasons=tuple(reasons),
            model_version=STRATEGY_MODEL_VERSION,
        )

    def _no_signal(self, context, regime, definition, evidence, count):
        return self._base(
            context, regime, definition, "NO_SIGNAL", None, Decimal("0"),
            Decimal("0"), count, "NOT_APPLICABLE", None, None, None, None,
            evidence, (),
        )

    def _insufficient(self, context, regime, definition, reason, count):
        return self._base(
            context, regime, definition, "INSUFFICIENT_EVIDENCE", None, Decimal("0"),
            Decimal("0"), count, "INSUFFICIENT_EVIDENCE", None, None, None, None,
            (), (reason,),
        )

    def _proposal(self, context, regime, definition, direction, score, confidence,
                  count, validation, entry, stop, target1, target2, evidence):
        return self._base(
            context, regime, definition, "PROPOSED", direction, score, confidence,
            count, validation, entry, stop, target1, target2, evidence, (),
        )
