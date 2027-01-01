"""Windows host bootstrap composing DPAPI, credentials, sessions and paper executor."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from .handoff import PaperCandidateExecutor
from .journal import DecisionJournal
from .lifecycle import StrategyLifecycleManager
from .operator_approval import OperatorApprovalAuthority
from .operator_credentials import OperatorCredentialStore
from .operator_key_store import WindowsDPAPIKeyStore
from .operator_session import OperatorSessionManager
from .operator_dashboard import OperatorDashboardSnapshot
from .pipeline import DecisionPipelineResult


class OperatorHostSecurityError(RuntimeError):
    """Host security bootstrap cannot safely recover its protected credentials."""


class OperatorHostSecurity:
    """Compose protected key storage and local credentials for a desktop host.

    Construction is explicit and Windows-only. The caller must present first-run
    credentials through a trusted local UI; no default username or password exists.
    """

    def __init__(
        self, data_dir: str | Path, authority: OperatorApprovalAuthority,
        credentials: OperatorCredentialStore, sessions: OperatorSessionManager,
        snapshot_context_provider=None, clock: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.authority = authority
        self.credentials = credentials
        if snapshot_context_provider is not None and not callable(snapshot_context_provider):
            raise TypeError("snapshot_context_provider must be callable")
        self.sessions = sessions
        self.snapshot_context_provider = snapshot_context_provider
        if clock is not None and not callable(clock):
            raise TypeError("clock must be callable")
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    @classmethod
    def create_windows(
        cls, data_dir: str | Path, *, snapshot_context_provider=None,
        clock: Optional[Callable[[], datetime]] = None,
    ) -> "OperatorHostSecurity":
        root = Path(data_dir).expanduser().absolute()
        root.mkdir(parents=True, exist_ok=True)
        key_path = root / "operator-approval.dpapi"
        credential_path = root / "operator-credentials.json"
        if credential_path.exists() and not key_path.exists():
            raise OperatorHostSecurityError(
                "DPAPI signing key is missing while an operator credential record exists; refusing key regeneration"
            )
        key = WindowsDPAPIKeyStore(key_path).load_or_create()
        authority = OperatorApprovalAuthority(key)
        credentials = OperatorCredentialStore(credential_path, key)
        try:
            credentials.validate_integrity()
        except Exception as exc:
            raise OperatorHostSecurityError(
                "operator credential integrity validation failed; refusing startup"
            ) from exc
        sessions = OperatorSessionManager(credentials.verify, authority)
        return cls(root, authority, credentials, sessions, snapshot_context_provider, clock)

    def _now_ms(self) -> int:
        current = self._clock()
        if (
            not isinstance(current, datetime)
            or current.tzinfo is None
            or current.utcoffset() is None
        ):
            raise OperatorHostSecurityError("host clock must return a timezone-aware datetime")
        return int(current.timestamp() * 1000)

    @property
    def first_run_required(self) -> bool:
        return not self.credentials.initialized

    def initialize_first_operator(
        self, username: str, password: str, principal_id: str
    ) -> None:
        self.credentials.initialize(
            username, password, principal_id, now_ms=self._now_ms(),
        )

    def authenticate(self, username: str, password: str) -> str:
        return self.sessions.authenticate(username, password, now_ms=self._now_ms())

    def logout(self, session_token: str) -> None:
        self.sessions.logout(session_token)

    def issue_approval_challenge(
        self, session_token: str, snapshot: OperatorDashboardSnapshot,
        pipeline_result: DecisionPipelineResult, candidate_id: str, *,
        event_id: str, position_id: str, requested_notional=None,
        ttl_ms: int = 60_000,
    ) -> str:
        """Issue approval only from a recent, integrity-valid server snapshot."""
        now_ms = self._now_ms()
        if not isinstance(snapshot, OperatorDashboardSnapshot):
            raise OperatorHostSecurityError("a server-built dashboard snapshot is required")
        if not isinstance(pipeline_result, DecisionPipelineResult):
            raise OperatorHostSecurityError("a current decision pipeline result is required")
        if not callable(self.snapshot_context_provider):
            raise OperatorHostSecurityError("trusted current snapshot provider is unavailable")
        try:
            current_snapshot, current_pipeline = self.snapshot_context_provider()
        except Exception as exc:
            raise OperatorHostSecurityError("current operator snapshot is unavailable") from exc
        if (
            not isinstance(current_snapshot, OperatorDashboardSnapshot)
            or not isinstance(current_pipeline, DecisionPipelineResult)
            or current_snapshot.snapshot_id != snapshot.snapshot_id
            or current_snapshot.generated_at_ms != snapshot.generated_at_ms
            or current_pipeline.scan_cycle_id != pipeline_result.scan_cycle_id
        ):
            raise OperatorHostSecurityError("approval snapshot is no longer current")
        snapshot = current_snapshot
        pipeline_result = current_pipeline
        if (
            isinstance(now_ms, bool) or not isinstance(now_ms, int)
            or now_ms < snapshot.generated_at_ms
            or now_ms - snapshot.generated_at_ms > 60_000
        ):
            raise OperatorHostSecurityError("dashboard snapshot is stale or future-dated")
        health = snapshot.health
        if not (
            health.paper_only is True and health.live_trading_enabled is False
            and health.ledger_integrity is True and health.journal_integrity is True
            and health.accounting_complete is True and not health.missing_mark_symbols
            and health.reconciliation_required is False
            and health.paper_execution_enabled is True
            and health.operator_approval_required is True
        ):
            raise OperatorHostSecurityError("dashboard safety gates do not permit operator review")
        candidate = next(
            (item for item in snapshot.candidates if item.candidate_id == candidate_id),
            None,
        )
        if candidate is None or candidate.can_submit_paper is not True or candidate.disposition != "SELECTED":
            raise OperatorHostSecurityError("candidate is not eligible for operator review in this snapshot")
        try:
            claims = PaperCandidateExecutor.build_approval_claims(
                pipeline_result, candidate_id, snapshot_id=snapshot.snapshot_id,
                event_id=event_id, position_id=position_id,
                requested_notional=requested_notional,
            )
        except (TypeError, ValueError) as exc:
            raise OperatorHostSecurityError("candidate approval claims could not be built") from exc
        if any((
            getattr(candidate, field) != value
            for field, value in (
                ("evaluation_id", claims["evaluation_id"]),
                ("strategy_id", claims["strategy_id"]),
                ("symbol", claims["symbol"]),
                ("timeframe", claims["timeframe"]),
                ("direction", claims["side"]),
            )
        )):
            raise OperatorHostSecurityError("snapshot candidate does not match the pipeline evaluation")
        # Re-read the trusted host clock after snapshot-provider work so a
        # slow provider cannot make an expired dashboard appear current.
        now_ms = self._now_ms()
        if now_ms < snapshot.generated_at_ms or now_ms - snapshot.generated_at_ms > 60_000:
            raise OperatorHostSecurityError("dashboard snapshot is stale or future-dated")
        return self.sessions.issue_approval_challenge(
            session_token, claims, now_ms=now_ms, ttl_ms=ttl_ms,
        )

    def approve_challenge(self, session_token: str, challenge: str) -> str:
        return self.sessions.approve_challenge(
            session_token, challenge, now_ms=self._now_ms(),
        )

    def executor_for_session(
        self, journal: DecisionJournal, session_token: str, *,
        lifecycle_manager: Optional[StrategyLifecycleManager] = None,
    ) -> PaperCandidateExecutor:
        if not callable(self.snapshot_context_provider):
            raise OperatorHostSecurityError("trusted current snapshot provider is unavailable")
        principal_id, session_id = self.sessions.approval_identity(
            session_token, now_ms=self._now_ms(),
        )
        def validate_snapshot(snapshot_id, pipeline_result, candidate_id, *, now_ms):
            try:
                current_snapshot, current_pipeline = self.snapshot_context_provider()
                if (
                    not isinstance(current_snapshot, OperatorDashboardSnapshot)
                    or not isinstance(current_pipeline, DecisionPipelineResult)
                    or current_snapshot.snapshot_id != snapshot_id
                    or current_pipeline.scan_cycle_id != pipeline_result.scan_cycle_id
                    or now_ms < current_snapshot.generated_at_ms
                    or now_ms - current_snapshot.generated_at_ms > 60_000
                ):
                    return False
                health = current_snapshot.health
                if not (
                    health.paper_only is True and health.live_trading_enabled is False
                    and health.ledger_integrity is True and health.journal_integrity is True
                    and health.accounting_complete is True and not health.missing_mark_symbols
                    and health.reconciliation_required is False
                    and health.paper_execution_enabled is True
                    and health.operator_approval_required is True
                ):
                    return False
                candidate = next(
                    (item for item in current_snapshot.candidates
                     if item.candidate_id == candidate_id), None,
                )
                record = next(
                    (item for item in current_pipeline.candidate_batch.records
                     if item.candidate_id == candidate_id and item.disposition == "SELECTED"),
                    None,
                )
                if candidate is None or record is None or candidate.can_submit_paper is not True:
                    return False
                evaluation = next(
                    (item for item in current_pipeline.evaluations
                     if item.evaluation_id == record.evaluation_id), None,
                )
                return bool(
                    evaluation is not None and candidate.evaluation_id == evaluation.evaluation_id
                    and candidate.strategy_id == evaluation.strategy_id == record.strategy_id
                    and candidate.symbol == record.symbol
                    and candidate.timeframe == record.timeframe
                    and candidate.direction == evaluation.direction
                )
            except Exception:
                return False

        return PaperCandidateExecutor(
            journal, lifecycle_manager, approval_authority=self.authority,
            principal_id=principal_id, session_id=session_id,
            approval_session_guard=self.sessions.execute_if_identity_active,
            approval_snapshot_validator=validate_snapshot,
            clock=self._clock,
        )

    def replace_password(
        self, username: str, current_password: str, new_password: str
    ) -> None:
        # Serialize the credential write and session revocation with any
        # in-flight approval-consumption commit.
        self.sessions.run_and_invalidate_sessions(
            lambda: self.credentials.replace_password(
                username, current_password, new_password, now_ms=self._now_ms(),
            )
        )

    def invalidate_all_sessions(self) -> None:
        """Revoke all local sessions, e.g. on emergency stop or operator lockout."""
        self.sessions.invalidate_all_sessions()

    def close(self) -> None:
        self.sessions.close()
