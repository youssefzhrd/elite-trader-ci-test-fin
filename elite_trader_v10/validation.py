"""Chronological walk-forward validation with multiple-testing correction."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import math
from typing import Iterable

from .performance import StrategyTradeEvidence

VALIDATION_MODEL_VERSION = "chronological-walk-forward-bh-v1"


class ValidationInputError(ValueError):
    pass


@dataclass(frozen=True)
class WalkForwardFold:
    fold: int
    train_count: int
    validation_count: int
    test_count: int
    train_expectancy_r: Decimal
    validation_expectancy_r: Decimal
    test_expectancy_r: Decimal
    test_profit_factor: Decimal | None
    test_max_drawdown_r: Decimal


@dataclass(frozen=True)
class StrategyValidationResult:
    strategy_id: str
    strategy_family: str
    symbol: str
    timeframe: str
    regime: str
    sample_count: int
    out_of_sample_count: int
    folds: tuple[WalkForwardFold, ...]
    train_expectancy_r: Decimal | None
    validation_expectancy_r: Decimal | None
    test_expectancy_r: Decimal | None
    test_win_rate: Decimal | None
    test_profit_factor: Decimal | None
    test_max_drawdown_r: Decimal | None
    raw_p_value: Decimal | None
    adjusted_q_value: Decimal | None
    status: str
    rejection_reasons: tuple[str, ...]


@dataclass(frozen=True)
class StrategyValidationReport:
    report_id: str
    model_version: str
    tested_group_count: int
    eligible_for_review_count: int
    results: tuple[StrategyValidationResult, ...]
    false_discovery_rate: Decimal
    min_train_count: int
    min_validation_count: int
    min_test_count: int
    walk_forward_folds: int


def _mean(values: list[Decimal]) -> Decimal:
    return sum(values, Decimal("0")) / Decimal(len(values))


def _metrics(trades: list[StrategyTradeEvidence]) -> tuple[Decimal, Decimal | None, Decimal]:
    values = [item.net_r for item in trades]
    expectancy = _mean(values)
    wins = sum((value for value in values if value > 0), Decimal("0"))
    losses = abs(sum((value for value in values if value < 0), Decimal("0")))
    profit_factor = wins / losses if losses > 0 else None
    cumulative = Decimal("0")
    peak = Decimal("0")
    drawdown = Decimal("0")
    for value in values:
        cumulative += value
        peak = max(peak, cumulative)
        drawdown = max(drawdown, peak - cumulative)
    return expectancy, profit_factor, drawdown


def _sign_test_p_value(trades: list[StrategyTradeEvidence]) -> Decimal:
    wins = sum(1 for item in trades if item.net_r > 0)
    losses = sum(1 for item in trades if item.net_r < 0)
    n = wins + losses
    if n == 0 or wins <= losses:
        return Decimal("1")
    log_two_power = n * math.log(2.0)
    terms = []
    for k in range(wins, n + 1):
        log_probability = (
            math.lgamma(n + 1) - math.lgamma(k + 1)
            - math.lgamma(n - k + 1) - log_two_power
        )
        terms.append(math.exp(log_probability))
    return Decimal(str(min(1.0, math.fsum(terms))))


def _benjamini_hochberg(p_values: list[Decimal]) -> list[Decimal]:
    count = len(p_values)
    adjusted = [Decimal("1")] * count
    order = sorted(range(count), key=lambda index: (p_values[index], index))
    running = Decimal("1")
    for reverse_rank in range(count - 1, -1, -1):
        index = order[reverse_rank]
        rank = reverse_rank + 1
        candidate = p_values[index] * Decimal(count) / Decimal(rank)
        running = min(running, candidate, Decimal("1"))
        adjusted[index] = running
    return adjusted


class WalkForwardValidator:
    """Conservative OOS validator; passing means operator review, never auto-promotion."""

    def __init__(
        self,
        *,
        min_train_count: int = 18,
        min_validation_count: int = 6,
        min_test_count: int = 6,
        walk_forward_folds: int = 3,
        false_discovery_rate: Decimal = Decimal("0.05"),
        max_test_drawdown_r: Decimal = Decimal("5"),
    ) -> None:
        counts = (min_train_count, min_validation_count, min_test_count, walk_forward_folds)
        if any(isinstance(value, bool) or not isinstance(value, int) or value < 1 for value in counts):
            raise ValueError("walk-forward sample counts and fold count must be positive integers")
        if not isinstance(false_discovery_rate, Decimal) or not Decimal("0") < false_discovery_rate < Decimal("1"):
            raise ValueError("false_discovery_rate must be a Decimal in (0, 1)")
        if not isinstance(max_test_drawdown_r, Decimal) or not max_test_drawdown_r.is_finite() or max_test_drawdown_r <= 0:
            raise ValueError("max_test_drawdown_r must be a positive finite Decimal")
        self.min_train_count = min_train_count
        self.min_validation_count = min_validation_count
        self.min_test_count = min_test_count
        self.walk_forward_folds = walk_forward_folds
        self.false_discovery_rate = false_discovery_rate
        self.max_test_drawdown_r = max_test_drawdown_r

    def validate(self, trades: Iterable[StrategyTradeEvidence]) -> StrategyValidationReport:
        values = tuple(trades)
        if any(not isinstance(item, StrategyTradeEvidence) for item in values):
            raise ValidationInputError("all inputs must be ledger-derived StrategyTradeEvidence records")
        position_ids = [item.position_id for item in values]
        if len(position_ids) != len(set(position_ids)):
            raise ValidationInputError("position IDs must be unique in validation input")
        grouped: dict[tuple[str, str, str, str, str], list[StrategyTradeEvidence]] = {}
        for item in values:
            try:
                parsed = datetime.fromisoformat(item.closed_at.replace("Z", "+00:00"))
            except (AttributeError, TypeError, ValueError) as exc:
                raise ValidationInputError("trade close timestamps must be ISO datetimes") from exc
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                raise ValidationInputError("trade close timestamps must include a timezone")
            if (
                not isinstance(item.net_r, Decimal) or not item.net_r.is_finite()
                or not isinstance(item.net_pnl, Decimal) or not item.net_pnl.is_finite()
                or not isinstance(item.risk_amount, Decimal) or not item.risk_amount.is_finite()
                or item.risk_amount <= 0
                or not isinstance(item.position_id, str) or not item.position_id.strip()
            ):
                raise ValidationInputError("trade net returns, position IDs, and risk amounts must be valid")
            key = (item.strategy_id, item.strategy_family, item.symbol, item.timeframe, item.regime)
            grouped.setdefault(key, []).append(item)

        preliminary: list[dict] = []
        required = (
            self.min_train_count
            + self.walk_forward_folds * (self.min_validation_count + self.min_test_count)
        )
        for key in sorted(grouped):
            ordered = sorted(
                grouped[key],
                key=lambda item: (
                    datetime.fromisoformat(item.closed_at.replace("Z", "+00:00")).astimezone(timezone.utc),
                    item.position_id,
                ),
            )
            if len(ordered) < required:
                preliminary.append({
                    "key": key,
                    "sample_count": len(ordered),
                    "folds": (),
                    "train": None,
                    "validation": None,
                    "test": None,
                    "test_trades": (),
                    "p": None,
                    "status": "INSUFFICIENT_SAMPLE",
                    "reasons": (f"REQUIRES_AT_LEAST_{required}_CLOSED_TRADES",),
                })
                continue

            folds: list[WalkForwardFold] = []
            validation_trades: list[StrategyTradeEvidence] = []
            test_trades: list[StrategyTradeEvidence] = []
            for fold_index in range(self.walk_forward_folds):
                train_end = self.min_train_count + fold_index * (
                    self.min_validation_count + self.min_test_count
                )
                validation_end = train_end + self.min_validation_count
                test_end = validation_end + self.min_test_count
                train = ordered[:train_end]
                validation = ordered[train_end:validation_end]
                test = ordered[validation_end:test_end]
                train_expectancy, _, _ = _metrics(train)
                validation_expectancy, _, _ = _metrics(validation)
                test_expectancy, test_pf, test_dd = _metrics(test)
                folds.append(WalkForwardFold(
                    fold=fold_index + 1,
                    train_count=len(train),
                    validation_count=len(validation),
                    test_count=len(test),
                    train_expectancy_r=train_expectancy,
                    validation_expectancy_r=validation_expectancy,
                    test_expectancy_r=test_expectancy,
                    test_profit_factor=test_pf,
                    test_max_drawdown_r=test_dd,
                ))
                validation_trades.extend(validation)
                test_trades.extend(test)

            train_expectancy = folds[-1].train_expectancy_r
            validation_expectancy = _mean([item.net_r for item in validation_trades])
            test_expectancy = _mean([item.net_r for item in test_trades])
            p_value = _sign_test_p_value(test_trades)
            test_win_rate = Decimal(sum(1 for item in test_trades if item.net_r > 0)) / Decimal(len(test_trades))
            _, test_profit_factor, test_drawdown = _metrics(test_trades)
            reasons = []
            if any(fold.train_expectancy_r <= 0 for fold in folds):
                reasons.append("NON_POSITIVE_TRAIN_EXPECTANCY")
            if any(fold.validation_expectancy_r <= 0 for fold in folds):
                reasons.append("NON_POSITIVE_VALIDATION_EXPECTANCY")
            if any(fold.test_expectancy_r <= 0 for fold in folds):
                reasons.append("NON_POSITIVE_WALK_FORWARD_TEST_EXPECTANCY")
            if test_drawdown > self.max_test_drawdown_r:
                reasons.append("TEST_DRAWDOWN_LIMIT_EXCEEDED")
            preliminary.append({
                "key": key,
                "sample_count": len(ordered),
                "folds": tuple(folds),
                "train": train_expectancy,
                "validation": validation_expectancy,
                "test": test_expectancy,
                "test_trades": tuple(test_trades),
                "test_win_rate": test_win_rate,
                "test_pf": test_profit_factor,
                "test_dd": test_drawdown,
                "p": p_value,
                "status": "PENDING_MULTIPLE_TESTING",
                "reasons": tuple(reasons),
            })

        tested_indices = [i for i, item in enumerate(preliminary) if item["p"] is not None]
        p_values = [preliminary[i]["p"] for i in tested_indices]
        q_values = _benjamini_hochberg(p_values) if p_values else []
        for index, q_value in zip(tested_indices, q_values):
            item = preliminary[index]
            reasons = list(item["reasons"])
            if q_value > self.false_discovery_rate:
                reasons.append("BENJAMINI_HOCHBERG_Q_VALUE_EXCEEDS_THRESHOLD")
            if reasons:
                status = "REJECTED"
            else:
                status = "ELIGIBLE_FOR_OPERATOR_REVIEW"
            item["status"] = status
            item["reasons"] = tuple(reasons)
            item["q"] = q_value

        results = []
        for item in preliminary:
            key = item["key"]
            results.append(StrategyValidationResult(
                strategy_id=key[0],
                strategy_family=key[1],
                symbol=key[2],
                timeframe=key[3],
                regime=key[4],
                sample_count=item["sample_count"],
                out_of_sample_count=len(item["test_trades"]),
                folds=item["folds"],
                train_expectancy_r=item["train"],
                validation_expectancy_r=item["validation"],
                test_expectancy_r=item["test"],
                test_win_rate=item.get("test_win_rate"),
                test_profit_factor=item.get("test_pf"),
                test_max_drawdown_r=item.get("test_dd"),
                raw_p_value=item["p"],
                adjusted_q_value=item.get("q"),
                status=item["status"],
                rejection_reasons=item["reasons"],
            ))

        report_payload = {
            "model_version": VALIDATION_MODEL_VERSION,
            "false_discovery_rate": format(self.false_discovery_rate, "f"),
            "config": (
                self.min_train_count, self.min_validation_count,
                self.min_test_count, self.walk_forward_folds,
            ),
            "results": [
                (
                    result.strategy_id, result.symbol, result.timeframe, result.regime,
                    result.sample_count, result.status,
                    None if result.adjusted_q_value is None else format(result.adjusted_q_value, "f"),
                )
                for result in results
            ],
        }
        report_id = hashlib.sha256(
            json.dumps(report_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:32]
        return StrategyValidationReport(
            report_id=report_id,
            model_version=VALIDATION_MODEL_VERSION,
            tested_group_count=len(tested_indices),
            eligible_for_review_count=sum(1 for result in results if result.status == "ELIGIBLE_FOR_OPERATOR_REVIEW"),
            results=tuple(results),
            false_discovery_rate=self.false_discovery_rate,
            min_train_count=self.min_train_count,
            min_validation_count=self.min_validation_count,
            min_test_count=self.min_test_count,
            walk_forward_folds=self.walk_forward_folds,
        )
