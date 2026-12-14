"""Windows host bootstrap composing DPAPI, credentials, sessions and paper executor."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from .handoff import PaperCandidateExecutor
from .journal import DecisionJournal
from .lifecycle import StrategyLifecycleManager
from .operator_approval import OperatorApprovalAuthority
from .operator_credentials import OperatorCredentialStore
from .operator_key_store import WindowsDPAPIKeyStore
from .operator_session import OperatorSessionManager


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
    ) -> None:
        self.data_dir = Path(data_dir)
        self.authority = authority
        self.credentials = credentials
        self.sessions = sessions

    @classmethod
    def create_windows(cls, data_dir: str | Path) -> "OperatorHostSecurity":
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
        return cls(root, authority, credentials, sessions)

    @property
    def first_run_required(self) -> bool:
        return not self.credentials.initialized

    def initialize_first_operator(
        self, username: str, password: str, principal_id: str, *, now_ms: int
    ) -> None:
        self.credentials.initialize(username, password, principal_id, now_ms=now_ms)

    def authenticate(self, username: str, password: str, *, now_ms: int) -> str:
        return self.sessions.authenticate(username, password, now_ms=now_ms)

    def logout(self, session_token: str) -> None:
        self.sessions.logout(session_token)

    def issue_approval_challenge(self, session_token: str, claims, *, now_ms: int) -> str:
        return self.sessions.issue_approval_challenge(session_token, claims, now_ms=now_ms)

    def approve_challenge(self, session_token: str, challenge: str, *, now_ms: int) -> str:
        return self.sessions.approve_challenge(session_token, challenge, now_ms=now_ms)

    def executor_for_session(
        self, journal: DecisionJournal, session_token: str, *, now_ms: int,
        lifecycle_manager: Optional[StrategyLifecycleManager] = None,
    ) -> PaperCandidateExecutor:
        principal_id, session_id = self.sessions.approval_identity(
            session_token, now_ms=now_ms,
        )
        return PaperCandidateExecutor(
            journal, lifecycle_manager, approval_authority=self.authority,
            principal_id=principal_id, session_id=session_id,
            approval_session_validator=self.sessions.validate_identity,
        )

    def replace_password(
        self, username: str, current_password: str, new_password: str, *, now_ms: int
    ) -> None:
        self.credentials.replace_password(
            username, current_password, new_password, now_ms=now_ms,
        )
        # Password replacement revokes every previously authenticated session.
        self.sessions.invalidate_all_sessions()

    def invalidate_all_sessions(self) -> None:
        """Revoke all local sessions, e.g. on emergency stop or operator lockout."""
        self.sessions.invalidate_all_sessions()

    def close(self) -> None:
        self.sessions.close()
