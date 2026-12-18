"""In-process authenticated operator sessions for local paper-trading approvals."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import secrets
from threading import RLock
from typing import Any, Callable, Optional

from .operator_approval import OperatorApprovalAuthority, OperatorApprovalError

CredentialVerifier = Callable[[str, str], Optional[str]]


class OperatorSessionError(ValueError):
    """Authentication, session, or approval-session operation failed."""


@dataclass(frozen=True)
class OperatorSession:
    principal_id: str
    session_id: str
    created_at_ms: int
    expires_at_ms: int
    last_activity_at_ms: int


class OperatorSessionManager:
    """Manage short-lived local sessions; credentials and signing keys stay host-owned.

    The verifier must check credentials against a host-protected credential store.
    The supplied approval authority must be constructed from a host-protected key.
    This class stores only opaque session-token hashes in process memory.
    """

    def __init__(
        self,
        credential_verifier: CredentialVerifier,
        approval_authority: OperatorApprovalAuthority,
        *,
        session_ttl_ms: int = 15 * 60 * 1000,
        idle_ttl_ms: int = 5 * 60 * 1000,
        max_failed_attempts: int = 5,
        lockout_ms: int = 60_000,
    ) -> None:
        if not callable(credential_verifier):
            raise TypeError("credential_verifier must be callable")
        if not isinstance(approval_authority, OperatorApprovalAuthority):
            raise TypeError("approval_authority is required")
        for name, value, minimum, maximum in (
            ("session_ttl_ms", session_ttl_ms, 10_000, 24 * 60 * 60 * 1000),
            ("idle_ttl_ms", idle_ttl_ms, 1_000, 60 * 60 * 1000),
            ("max_failed_attempts", max_failed_attempts, 1, 20),
            ("lockout_ms", lockout_ms, 1_000, 60 * 60 * 1000),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
                raise ValueError(f"{name} is outside its allowed range")
        self._verify_credentials = credential_verifier
        self._authority = approval_authority
        self._session_ttl_ms = session_ttl_ms
        self._idle_ttl_ms = idle_ttl_ms
        self._max_failed_attempts = max_failed_attempts
        self._lockout_ms = lockout_ms
        self._lock = RLock()
        self._sessions: dict[str, OperatorSession] = {}
        self._failures: dict[str, tuple[int, int]] = {}
        self._closed = False

    @staticmethod
    def _now(now_ms: int) -> int:
        if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms <= 0:
            raise OperatorSessionError("timestamp must be a positive integer")
        return now_ms

    @staticmethod
    def _username(username: str) -> str:
        if not isinstance(username, str) or not username.strip() or len(username) > 128:
            raise OperatorSessionError("username is invalid")
        return username.strip().casefold()

    @staticmethod
    def _token_key(token: str) -> str:
        if not isinstance(token, str) or len(token) > 256:
            raise OperatorSessionError("session token is invalid")
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def authenticate(self, username: str, password: str, *, now_ms: int) -> str:
        now = self._now(now_ms)
        user_key = self._username(username)
        if not isinstance(password, str) or not password or len(password) > 4096:
            raise OperatorSessionError("invalid credentials")
        with self._lock:
            if self._closed:
                raise OperatorSessionError("operator session manager is closed")
            failures, last_failure = self._failures.get(user_key, (0, 0))
            if failures >= self._max_failed_attempts and now - last_failure < self._lockout_ms:
                raise OperatorSessionError("authentication temporarily locked")
            if now < last_failure:
                raise OperatorSessionError("authentication clock moved backwards")
            try:
                principal = self._verify_credentials(username.strip(), password)
            except Exception:
                principal = None
            if not isinstance(principal, str) or not principal.strip() or len(principal) > 256:
                failures = failures + 1 if now - last_failure <= self._lockout_ms else 1
                self._failures[user_key] = (failures, now)
                raise OperatorSessionError("invalid credentials")
            self._failures.pop(user_key, None)
            token = secrets.token_urlsafe(32)
            token_key = self._token_key(token)
            session = OperatorSession(
                principal_id=principal.strip(),
                session_id=secrets.token_urlsafe(24),
                created_at_ms=now,
                expires_at_ms=now + self._session_ttl_ms,
                last_activity_at_ms=now,
            )
            self._sessions[token_key] = session
            return token

    def require_session(self, token: str, *, now_ms: int) -> OperatorSession:
        now = self._now(now_ms)
        key = self._token_key(token)
        with self._lock:
            if self._closed:
                raise OperatorSessionError("operator session manager is closed")
            session = self._sessions.get(key)
            if session is None:
                raise OperatorSessionError("session is invalid or expired")
            if now < session.last_activity_at_ms:
                raise OperatorSessionError("session clock moved backwards")
            if now > session.expires_at_ms or now - session.last_activity_at_ms > self._idle_ttl_ms:
                self._sessions.pop(key, None)
                raise OperatorSessionError("session is invalid or expired")
            refreshed = OperatorSession(
                principal_id=session.principal_id,
                session_id=session.session_id,
                created_at_ms=session.created_at_ms,
                expires_at_ms=session.expires_at_ms,
                last_activity_at_ms=now,
            )
            self._sessions[key] = refreshed
            return refreshed

    def logout(self, token: str) -> None:
        key = self._token_key(token)
        with self._lock:
            self._sessions.pop(key, None)

    def issue_approval_challenge(
        self, token: str, claims, *, now_ms: int, ttl_ms: int = 60_000
    ) -> str:
        session = self.require_session(token, now_ms=now_ms)
        try:
            return self._authority.issue_challenge(
                session.principal_id, session.session_id, claims,
                now_ms=now_ms, ttl_ms=ttl_ms,
            )
        except OperatorApprovalError as exc:
            raise OperatorSessionError("approval challenge could not be issued") from exc

    def approve_challenge(self, token: str, challenge: str, *, now_ms: int) -> str:
        session = self.require_session(token, now_ms=now_ms)
        try:
            return self._authority.approve_challenge(
                challenge, session.principal_id, session.session_id, now_ms=now_ms,
            )
        except OperatorApprovalError as exc:
            raise OperatorSessionError("approval challenge is invalid for this session") from exc

    def approval_identity(self, token: str, *, now_ms: int) -> tuple[str, str]:
        session = self.require_session(token, now_ms=now_ms)
        return session.principal_id, session.session_id

    def validate_identity(self, principal_id: str, session_id: str, *, now_ms: int) -> bool:
        """Revalidate a bound executor session immediately before approval consumption."""
        now = self._now(now_ms)
        if not isinstance(principal_id, str) or not isinstance(session_id, str):
            return False
        with self._lock:
            if self._closed:
                return False
            for key, session in tuple(self._sessions.items()):
                if session.principal_id != principal_id or session.session_id != session_id:
                    continue
                if (
                    now < session.last_activity_at_ms
                    or now > session.expires_at_ms
                    or now - session.last_activity_at_ms > self._idle_ttl_ms
                ):
                    self._sessions.pop(key, None)
                    return False
                self._sessions[key] = OperatorSession(
                    principal_id=session.principal_id, session_id=session.session_id,
                    created_at_ms=session.created_at_ms, expires_at_ms=session.expires_at_ms,
                    last_activity_at_ms=now,
                )
                return True
        return False

    def execute_if_identity_active(
        self,
        principal_id: str,
        session_id: str,
        *,
        now_ms: int,
        action: Callable[[], Any],
    ) -> tuple[bool, Any]:
        """Run the approval-consumption commit while logout/revocation is excluded.

        The callback must be short and must not call back into this manager. This
        gives session revocation and durable approval consumption a single
        in-process ordering point: either revocation wins first, or the approved
        request is committed before revocation can complete.
        """
        now = self._now(now_ms)
        if not isinstance(principal_id, str) or not isinstance(session_id, str):
            return False, None
        if not callable(action):
            raise TypeError("action must be callable")
        with self._lock:
            if self._closed:
                return False, None
            for key, session in tuple(self._sessions.items()):
                if session.principal_id != principal_id or session.session_id != session_id:
                    continue
                if (
                    now < session.last_activity_at_ms
                    or now > session.expires_at_ms
                    or now - session.last_activity_at_ms > self._idle_ttl_ms
                ):
                    self._sessions.pop(key, None)
                    return False, None
                result = action()
                self._sessions[key] = OperatorSession(
                    principal_id=session.principal_id, session_id=session.session_id,
                    created_at_ms=session.created_at_ms, expires_at_ms=session.expires_at_ms,
                    last_activity_at_ms=now,
                )
                return True, result
        return False, None

    def run_and_invalidate_sessions(self, action: Callable[[], Any]) -> Any:
        """Serialize a credential-changing action with approvals, then revoke all sessions."""
        if not callable(action):
            raise TypeError("action must be callable")
        with self._lock:
            if self._closed:
                raise OperatorSessionError("operator session manager is closed")
            result = action()
            self._sessions.clear()
            return result

    def invalidate_all_sessions(self) -> None:
        with self._lock:
            self._sessions.clear()
    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._sessions.clear()
            self._failures.clear()
