"""Correlation-aware proposal aggregation; independent of risk and execution."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import hashlib
import json
from typing import Mapping, Optional, Sequence

from .strategies import StrategyEvaluation

CANDIDATE_MODEL_VERSION = "candidate-ranker-v1"


def _fingerprint(payload: object) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class CandidateRecord:
    scan_cycle_id: str
    evaluation_id: str
    candidate_id: Optional[str]
    symbol: str
    timeframe: str
    strategy_id: str
    strategy_family: str
    direction: Optional[str]
    disposition: str
    ranking_score: Optional[Decimal]
    rank: Optional[int]
    correlation_group: Optional[str]
    reason: str


@dataclass(frozen=True)
class CandidateBatch:
    batch_id: str
    scan_cycle_id: str
    model_version: str
    records: tuple[CandidateRecord, ...]
    selected_candidate_ids: tuple[str, ...]
    input_count: int


class CandidateRanker:
    """Ranks proposals only; never approves risk, chooses size, or opens positions."""

    def __init__(
        self,
        *,
        cost_penalty_per_bps: Decimal = Decimal("0.5"),
        unvalidated_penalty: Decimal = Decimal("20"),
        review_required_penalty: Decimal = Decimal("10"),
        correlation_penalty: Decimal = Decimal("8"),
    ) -> None:
        values = (cost_penalty_per_bps, unvalidated_penalty, review_required_penalty, correlation_penalty)
        if any(not isinstance(x, Decimal) or not x.is_finite() or x < 0 for x in values):
            raise ValueError("ranker penalties must be finite non-negative Decimals")
        self.cost_penalty_per_bps = cost_penalty_per_bps
        self.unvalidated_penalty = unvalidated_penalty
        self.review_required_penalty = review_required_penalty
        self.correlation_penalty = correlation_penalty

    def rank(
        self,
        evaluations: Sequence[StrategyEvaluation],
        *,
        scan_cycle_id: str,
        correlation_groups: Optional[Mapping[str, str]] = None,
        max_candidates: int = 10,
        max_per_correlation_group: int = 2,
    ) -> CandidateBatch:
        if not isinstance(scan_cycle_id, str) or not scan_cycle_id.strip():
            raise ValueError("scan_cycle_id must be non-empty")
        if isinstance(max_candidates, bool) or not isinstance(max_candidates, int) or max_candidates < 1:
            raise ValueError("max_candidates must be a positive integer")
        if isinstance(max_per_correlation_group, bool) or not isinstance(max_per_correlation_group, int) or max_per_correlation_group < 1:
            raise ValueError("max_per_correlation_group must be a positive integer")
        if not isinstance(evaluations, Sequence):
            raise TypeError("evaluations must be a sequence")
        groups = {} if correlation_groups is None else correlation_groups
        if not isinstance(groups, Mapping):
            raise TypeError("correlation_groups must be a mapping")
        for symbol, group in groups.items():
            if not isinstance(symbol, str) or not symbol.strip() or not isinstance(group, str) or not group.strip():
                raise ValueError("correlation group mappings require non-empty symbols and group labels")

        seen_ids: set[str] = set()
        records: list[CandidateRecord] = []
        eligible: list[tuple[StrategyEvaluation, Decimal, str]] = []
        for item in evaluations:
            if not isinstance(item, StrategyEvaluation):
                raise TypeError("all evaluations must be StrategyEvaluation records")
            if not item.evaluation_id or item.evaluation_id in seen_ids:
                raise ValueError("evaluation IDs must be non-empty and unique within a batch")
            seen_ids.add(item.evaluation_id)
            group = groups.get(item.symbol, item.symbol)
            if item.action == "NO_SIGNAL":
                records.append(self._record(scan_cycle_id, item, None, "NO_SIGNAL", None, None, group, "Strategy emitted no signal"))
                continue
            if item.action == "INSUFFICIENT_EVIDENCE":
                reason = ";".join(item.rejection_reasons) or "Strategy evidence is insufficient"
                records.append(self._record(scan_cycle_id, item, None, "INSUFFICIENT_EVIDENCE", None, None, group, reason))
                continue
            if item.action != "PROPOSED":
                records.append(self._record(scan_cycle_id, item, None, "INVALID_ACTION", None, None, group, "Unknown strategy action"))
                continue
            if (
                item.direction not in ("LONG", "SHORT")
                or not isinstance(item.score, Decimal)
                or not item.score.is_finite()
                or item.score < 0
                or item.score > 100
            ):
                records.append(self._record(scan_cycle_id, item, None, "INVALID_PROPOSAL", None, None, group, "Invalid direction or score"))
                continue
            if item.validation_status == "NEGATIVE_HISTORICAL_EXPECTANCY":
                records.append(self._record(scan_cycle_id, item, None, "VALIDATION_BLOCKED", None, None, group, "Negative historical net expectancy"))
                continue
            if item.validation_status not in ("UNVALIDATED", "EVIDENCE_REVIEW_REQUIRED", "VALIDATED", "PAPER_APPROVED"):
                records.append(self._record(scan_cycle_id, item, None, "VALIDATION_BLOCKED", None, None, group, "Unknown or unsupported validation status"))
                continue
            if (
                not isinstance(item.estimated_round_trip_fee_bps, Decimal)
                or not item.estimated_round_trip_fee_bps.is_finite()
                or (item.spread_bps is not None and (
                    not isinstance(item.spread_bps, Decimal) or not item.spread_bps.is_finite()
                ))
            ):
                records.append(self._record(scan_cycle_id, item, None, "INVALID_PROPOSAL", None, None, group, "Invalid execution cost estimate"))
                continue
            cost_bps = item.estimated_round_trip_fee_bps + (item.spread_bps or Decimal("0"))
            if not cost_bps.is_finite() or cost_bps < 0:
                records.append(self._record(scan_cycle_id, item, None, "INVALID_PROPOSAL", None, None, group, "Invalid execution cost estimate"))
                continue
            penalty = (
                self.unvalidated_penalty if item.validation_status == "UNVALIDATED"
                else self.review_required_penalty if item.validation_status == "EVIDENCE_REVIEW_REQUIRED"
                else Decimal("0")
            )
            adjusted = max(Decimal("0"), item.score - penalty - cost_bps * self.cost_penalty_per_bps)
            eligible.append((item, adjusted, group))

        # Deduplicate only identical symbol/timeframe/direction proposals. Keep every losing
        # strategy's record with an explicit link to the deterministic winner.
        buckets: dict[tuple[str, str, str], list[tuple[StrategyEvaluation, Decimal, str]]] = {}
        for row in eligible:
            item = row[0]
            buckets.setdefault((item.symbol, item.timeframe, item.direction or ""), []).append(row)

        deduplicated: list[tuple[StrategyEvaluation, Decimal, str]] = []
        for key in sorted(buckets):
            rows = sorted(buckets[key], key=lambda x: (-x[1], x[0].strategy_id, x[0].evaluation_id))
            winner = rows[0]
            deduplicated.append(winner)
            for loser, score, group in rows[1:]:
                records.append(self._record(
                    scan_cycle_id, loser, None, "DUPLICATE_SIGNAL", score, None, group,
                    f"Duplicate of {winner[0].evaluation_id} for {key[0]} {key[1]} {key[2]}",
                ))

        # Apply a transparent penalty for already represented correlated symbols.
        deduplicated.sort(key=lambda x: (-x[1], x[0].symbol, x[0].strategy_id, x[0].evaluation_id))
        group_seen: dict[str, int] = {}
        ranked: list[tuple[StrategyEvaluation, Decimal, str]] = []
        for item, base_score, group in deduplicated:
            occurrence = group_seen.get(group, 0)
            score = max(Decimal("0"), base_score - self.correlation_penalty * occurrence)
            group_seen[group] = occurrence + 1
            ranked.append((item, score, group))

        selected_ids: list[str] = []
        selected_by_group: dict[str, int] = {}
        for rank, (item, score, group) in enumerate(ranked, start=1):
            candidate_id = _fingerprint({
                "scan_cycle_id": scan_cycle_id,
                "evaluation_id": item.evaluation_id,
                "strategy_version": item.strategy_version,
                "model_version": CANDIDATE_MODEL_VERSION,
            })[:32]
            if len(selected_ids) >= max_candidates:
                disposition, reason = "RANKED_OUT", "Candidate limit reached"
            elif selected_by_group.get(group, 0) >= max_per_correlation_group:
                disposition, reason = "CORRELATION_LIMITED", "Correlation-group limit reached"
            else:
                disposition, reason = "SELECTED", "Ranked proposal; independent risk approval still required"
                selected_ids.append(candidate_id)
                selected_by_group[group] = selected_by_group.get(group, 0) + 1
            records.append(self._record(
                scan_cycle_id, item, candidate_id, disposition, score, rank, group, reason
            ))

        records.sort(key=lambda x: (x.evaluation_id, x.disposition, x.rank or 0))
        batch_id = _fingerprint({
            "scan_cycle_id": scan_cycle_id,
            "model_version": CANDIDATE_MODEL_VERSION,
            "evaluation_ids": sorted(seen_ids),
            "selected_candidate_ids": selected_ids,
        })[:32]
        return CandidateBatch(
            batch_id=batch_id,
            scan_cycle_id=scan_cycle_id,
            model_version=CANDIDATE_MODEL_VERSION,
            records=tuple(records),
            selected_candidate_ids=tuple(selected_ids),
            input_count=len(evaluations),
        )

    @staticmethod
    def _record(scan_cycle_id, item, candidate_id, disposition, score, rank, group, reason):
        return CandidateRecord(
            scan_cycle_id=scan_cycle_id,
            evaluation_id=item.evaluation_id,
            candidate_id=candidate_id,
            symbol=item.symbol,
            timeframe=item.timeframe,
            strategy_id=item.strategy_id,
            strategy_family=item.strategy_family,
            direction=item.direction,
            disposition=disposition,
            ranking_score=score,
            rank=rank,
            correlation_group=group,
            reason=reason,
        )
