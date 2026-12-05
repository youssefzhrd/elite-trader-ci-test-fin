"""Bounded, deterministic parameter-search plans; no strategy code is executed here."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import hashlib
import itertools
import json
import re
from types import MappingProxyType
from typing import Any, Mapping, Optional

from .strategies import StrategyHypothesis
from .journal import DecisionJournal, JournalAppend

RESEARCH_PLAN_VERSION = "bounded-grid-search-v1"


class ResearchPlanError(ValueError):
    pass


@dataclass(frozen=True)
class ResearchDataWindow:
    train_start_ms: int
    train_end_ms: int
    validation_start_ms: int
    validation_end_ms: int
    test_start_ms: int
    test_end_ms: int

    def __post_init__(self) -> None:
        values = (
            self.train_start_ms, self.train_end_ms, self.validation_start_ms,
            self.validation_end_ms, self.test_start_ms, self.test_end_ms,
        )
        if any(isinstance(x, bool) or not isinstance(x, int) or x <= 0 for x in values):
            raise ResearchPlanError("research window boundaries must be positive integer milliseconds")
        if not (
            self.train_start_ms < self.train_end_ms
            <= self.validation_start_ms < self.validation_end_ms
            <= self.test_start_ms < self.test_end_ms
        ):
            raise ResearchPlanError("train, validation, and sealed test windows must be chronological and non-overlapping")


@dataclass(frozen=True)
class ParameterTrial:
    trial_id: str
    parameters: Mapping[str, Any]
    parameter_fingerprint: str


@dataclass(frozen=True)
class ParameterSearchPlan:
    plan_id: str
    hypothesis_id: str
    strategy_id: str
    parameter_space: Mapping[str, tuple[Any, ...]]
    trials: tuple[ParameterTrial, ...]
    data_window: ResearchDataWindow
    max_trials: int
    taker_fee_rate: Decimal
    slippage_bps: Decimal
    test_window_sealed: bool
    model_version: str


def _canonical(value: Any) -> Any:
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ResearchPlanError("parameter Decimals must be finite")
        return {"decimal": format(value.normalize(), "f")}
    if isinstance(value, (str, bool, int)):
        return value
    raise ResearchPlanError("parameter values must be Decimal, string, integer, or boolean; floats are forbidden")


def _digest(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class ParameterSearchPlanner:
    """Creates auditable bounded grids and prevents unbounded combinatorial searches."""

    def __init__(self, *, max_search_trials: int = 100, journal: DecisionJournal | None = None) -> None:
        if isinstance(max_search_trials, bool) or not isinstance(max_search_trials, int) or max_search_trials < 1:
            raise ValueError("max_search_trials must be a positive integer")
        if journal is not None and not isinstance(journal, DecisionJournal):
            raise TypeError("journal must be a DecisionJournal when provided")
        self.max_search_trials = max_search_trials
        self.journal = journal

    def plan(
        self,
        hypothesis: StrategyHypothesis,
        parameter_space: Mapping[str, tuple[Any, ...] | list[Any]],
        data_window: ResearchDataWindow,
        *,
        max_trials: int,
        taker_fee_rate: Decimal = Decimal("0.0005"),
        slippage_bps: Decimal = Decimal("2"),
    ) -> ParameterSearchPlan:
        if not isinstance(hypothesis, StrategyHypothesis):
            raise ResearchPlanError("hypothesis must be a StrategyHypothesis")
        if not isinstance(data_window, ResearchDataWindow):
            raise ResearchPlanError("data_window must be a ResearchDataWindow")
        if isinstance(max_trials, bool) or not isinstance(max_trials, int) or not 1 <= max_trials <= self.max_search_trials:
            raise ResearchPlanError(f"max_trials must be between 1 and {self.max_search_trials}")
        if not isinstance(taker_fee_rate, Decimal) or not taker_fee_rate.is_finite() or not Decimal("0") <= taker_fee_rate <= Decimal("0.01"):
            raise ResearchPlanError("taker_fee_rate must be a Decimal in [0, 1%]")
        if not isinstance(slippage_bps, Decimal) or not slippage_bps.is_finite() or slippage_bps < 0:
            raise ResearchPlanError("slippage_bps must be a non-negative finite Decimal")
        if not isinstance(parameter_space, Mapping) or not parameter_space:
            raise ResearchPlanError("parameter_space must be a non-empty mapping")

        normalized: dict[str, tuple[Any, ...]] = {}
        for name, raw_values in parameter_space.items():
            if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]{1,63}", name):
                raise ResearchPlanError("parameter names must be stable lowercase identifiers")
            if not isinstance(raw_values, (tuple, list)) or not raw_values:
                raise ResearchPlanError(f"parameter {name} requires a non-empty value sequence")
            values = tuple(raw_values)
            canonical = tuple(json.dumps(_canonical(value), sort_keys=True) for value in values)
            if len(set(canonical)) != len(canonical):
                raise ResearchPlanError(f"parameter {name} contains duplicate values")
            normalized[name] = values

        ordered_names = tuple(sorted(normalized))
        combination_count = 1
        for name in ordered_names:
            combination_count *= len(normalized[name])
            if combination_count > max_trials:
                raise ResearchPlanError(
                    f"parameter grid has {combination_count} combinations, exceeding max_trials={max_trials}"
                )
        if combination_count > self.max_search_trials:
            raise ResearchPlanError("parameter grid exceeds global search budget")

        parameter_space_view = MappingProxyType({
            name: tuple(normalized[name]) for name in ordered_names
        })
        trials = []
        for values in itertools.product(*(parameter_space_view[name] for name in ordered_names)):
            parameters = {name: value for name, value in zip(ordered_names, values)}
            canonical_params = {
                name: _canonical(value) for name, value in parameters.items()
            }
            parameter_fingerprint = _digest(canonical_params)
            trial_id = _digest({
                "hypothesis_id": hypothesis.hypothesis_id,
                "strategy_id": hypothesis.strategy_id,
                "parameters": canonical_params,
                "data_window": data_window.__dict__,
                "model_version": RESEARCH_PLAN_VERSION,
            })[:32]
            trials.append(ParameterTrial(
                trial_id=trial_id,
                parameters=MappingProxyType(parameters),
                parameter_fingerprint=parameter_fingerprint,
            ))

        plan_payload = {
            "hypothesis_id": hypothesis.hypothesis_id,
            "strategy_id": hypothesis.strategy_id,
            "parameter_fingerprints": [trial.parameter_fingerprint for trial in trials],
            "data_window": data_window.__dict__,
            "max_trials": max_trials,
            "taker_fee_rate": format(taker_fee_rate, "f"),
            "slippage_bps": format(slippage_bps, "f"),
            "test_window_sealed": True,
            "model_version": RESEARCH_PLAN_VERSION,
        }
        plan = ParameterSearchPlan(
            plan_id=_digest(plan_payload)[:32],
            hypothesis_id=hypothesis.hypothesis_id,
            strategy_id=hypothesis.strategy_id,
            parameter_space=parameter_space_view,
            trials=tuple(trials),
            data_window=data_window,
            max_trials=max_trials,
            taker_fee_rate=taker_fee_rate,
            slippage_bps=slippage_bps,
            test_window_sealed=True,
            model_version=RESEARCH_PLAN_VERSION,
        )
        if self.journal is not None:
            try:
                self.journal.append(JournalAppend(
                    event_id=f"research-plan:{plan.plan_id}",
                    event_type="STRATEGY_RESEARCH_PLAN",
                    occurred_at_ms=data_window.train_start_ms,
                    payload={
                        "plan_id": plan.plan_id,
                        "hypothesis_id": plan.hypothesis_id,
                        "strategy_id": plan.strategy_id,
                        "parameter_space": plan.parameter_space,
                        "trial_ids": tuple(trial.trial_id for trial in plan.trials),
                        "data_window": data_window,
                        "max_trials": max_trials,
                        "taker_fee_rate": taker_fee_rate,
                        "slippage_bps": slippage_bps,
                        "test_window_sealed": True,
                        "model_version": RESEARCH_PLAN_VERSION,
                    },
                ))
            except Exception as exc:
                raise ResearchPlanError("research plan could not be durably journaled") from exc
        return plan
