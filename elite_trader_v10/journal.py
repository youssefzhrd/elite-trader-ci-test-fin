"""Append-only, hash-chained decision journal for the v10 intelligence pipeline."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, fields, is_dataclass
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
from types import MappingProxyType
from typing import Any, Iterable, Mapping, Optional

JOURNAL_SCHEMA_VERSION = "1"
ZERO_HASH = "0" * 64
VALID_EVENT_TYPES = frozenset({
    "SCAN_CYCLE", "MARKET_CONTEXT", "REGIME_ASSESSMENT",
    "STRATEGY_EVALUATION", "CANDIDATE_BATCH", "RISK_DECISION",
    "PAPER_OUTCOME", "PAPER_EXECUTION_REQUEST", "PAPER_EXECUTION_RESULT",
    "OPERATOR_APPROVAL_CONSUMED",
    "STRATEGY_LIFECYCLE", "STRATEGY_RESEARCH_PLAN",
    "SYSTEM_ERROR", "CORRECTION",
})


class DecisionJournalError(RuntimeError):
    pass


class JournalIntegrityError(DecisionJournalError):
    pass


class JournalValidationError(DecisionJournalError):
    pass


class JournalConflictError(DecisionJournalError):
    pass


def _normalize(value: Any) -> Any:
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise JournalValidationError("journal payload contains a non-finite Decimal")
        return format(value, "f")
    if is_dataclass(value) and not isinstance(value, type):
        return _normalize({field.name: getattr(value, field.name) for field in fields(value)})
    if isinstance(value, Mapping):
        normalized = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise JournalValidationError("journal payload mapping keys must be strings")
            normalized[key] = _normalize(item)
        return normalized
    if isinstance(value, (list, tuple)):
        return [_normalize(item) for item in value]
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise JournalValidationError("journal payload contains a non-finite float")
        raise JournalValidationError("float payload values are forbidden; use Decimal or strings")
    raise JournalValidationError(f"unsupported journal payload type: {type(value).__name__}")


def _canonical_json(payload: Any) -> str:
    return json.dumps(_normalize(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _hash_event(
    journal_id: str,
    sequence: int,
    event_id: str,
    event_type: str,
    occurred_at_ms: int,
    payload_json: str,
    prev_hash: str,
) -> str:
    encoded = json.dumps({
        "journal_id": journal_id,
        "sequence": sequence,
        "event_id": event_id,
        "event_type": event_type,
        "occurred_at_ms": occurred_at_ms,
        "payload_json": payload_json,
        "prev_hash": prev_hash,
    }, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class JournalEvent:
    sequence: int
    event_id: str
    event_type: str
    occurred_at_ms: int
    payload_json: str
    prev_hash: str
    event_hash: str

    @property
    def payload(self) -> Mapping[str, Any]:
        return MappingProxyType(json.loads(self.payload_json))


@dataclass(frozen=True)
class JournalAppend:
    event_id: str
    event_type: str
    payload: Mapping[str, Any]
    occurred_at_ms: Optional[int] = None


class DecisionJournal:
    """Independent audit log. Corrections are new events; history is never rewritten."""

    _SQLITE_INT64_MAX = (1 << 63) - 1

    @classmethod
    def _validate_lease_horizon(cls, now_ms: int, ttl_ms: int) -> None:
        if now_ms > cls._SQLITE_INT64_MAX - ttl_ms:
            raise JournalValidationError("lease expiry exceeds SQLite integer range")

    def __init__(self, db_path: str | Path, journal_id: str = "elite-trader-v10") -> None:
        if not isinstance(journal_id, str) or not journal_id.strip():
            raise JournalValidationError("journal_id must be non-empty")
        self.journal_id = journal_id.strip()
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            self.db_path, timeout=10.0, isolation_level=None, check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout = 10000")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA synchronous = FULL")
        try:
            self._create_schema()
            self._ensure_journal()
            self.verify_integrity()
        except Exception:
            self._conn.close()
            raise

    def _create_schema(self) -> None:
        with self._lock:
            self._conn.executescript("""
                CREATE TABLE IF NOT EXISTS journal_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS decision_events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE,
                    event_type TEXT NOT NULL,
                    occurred_at_ms INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    event_hash TEXT NOT NULL
                );
                CREATE TRIGGER IF NOT EXISTS decision_events_no_update
                BEFORE UPDATE ON decision_events
                BEGIN
                    SELECT RAISE(ABORT, 'decision_events is append-only');
                END;
                CREATE TRIGGER IF NOT EXISTS decision_events_no_delete
                BEFORE DELETE ON decision_events
                BEGIN
                    SELECT RAISE(ABORT, 'decision_events is append-only');
                END;
                CREATE TABLE IF NOT EXISTS journal_leases (
                    lease_name TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    expires_at_ms INTEGER NOT NULL
                );
            """)

    def _meta(self, key: str) -> Optional[str]:
        row = self._conn.execute(
            "SELECT value FROM journal_meta WHERE key = ?", (key,)
        ).fetchone()
        return str(row["value"]) if row else None

    def _ensure_journal(self) -> None:
        with self._lock:
            stored = self._meta("journal_id")
            if stored is None:
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    self._conn.execute(
                        "INSERT INTO journal_meta(key, value) VALUES('journal_id', ?)",
                        (self.journal_id,),
                    )
                    self._conn.execute(
                        "INSERT INTO journal_meta(key, value) VALUES('schema_version', ?)",
                        (JOURNAL_SCHEMA_VERSION,),
                    )
                    self._conn.execute("COMMIT")
                except Exception:
                    self._conn.execute("ROLLBACK")
                    raise
            elif stored != self.journal_id:
                raise JournalIntegrityError("journal_id does not match existing database")
            elif self._meta("schema_version") != JOURNAL_SCHEMA_VERSION:
                raise JournalIntegrityError("unsupported decision journal schema version")

    @contextmanager
    def _write_transaction(self):
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield
                self._conn.execute("COMMIT")
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def acquire_lease(
        self, lease_name: str, owner: str, *, now_ms: int, ttl_ms: int
    ) -> bool:
        """Atomically claim a short-lived cross-connection lease in this journal database."""
        if not isinstance(lease_name, str) or not lease_name.strip():
            raise JournalValidationError("lease_name must be non-empty")
        if not isinstance(owner, str) or not owner.strip():
            raise JournalValidationError("lease owner must be non-empty")
        if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms <= 0:
            raise JournalValidationError("lease now_ms must be a positive integer")
        if isinstance(ttl_ms, bool) or not isinstance(ttl_ms, int) or not 1000 <= ttl_ms <= 900000:
            raise JournalValidationError("lease ttl_ms must be in range 1000..900000")
        self._validate_lease_horizon(now_ms, ttl_ms)
        acquired = False
        with self._write_transaction():
            row = self._conn.execute(
                "SELECT owner, expires_at_ms FROM journal_leases WHERE lease_name = ?",
                (lease_name.strip(),),
            ).fetchone()
            if row is None or int(row["expires_at_ms"]) <= now_ms:
                self._conn.execute(
                    """
                    INSERT INTO journal_leases(lease_name, owner, expires_at_ms)
                    VALUES(?, ?, ?)
                    ON CONFLICT(lease_name) DO UPDATE SET
                        owner = excluded.owner,
                        expires_at_ms = excluded.expires_at_ms
                    """,
                    (lease_name.strip(), owner.strip(), now_ms + ttl_ms),
                )
                acquired = True
        return acquired

    def owns_lease(self, lease_name: str, owner: str, *, now_ms: int) -> bool:
        """Return true only while this owner still holds an unexpired durable lease."""
        if not isinstance(lease_name, str) or not lease_name.strip():
            raise JournalValidationError("lease_name must be non-empty")
        if not isinstance(owner, str) or not owner.strip():
            raise JournalValidationError("lease owner must be non-empty")
        if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms <= 0:
            raise JournalValidationError("lease now_ms must be a positive integer")
        with self._lock:
            row = self._conn.execute(
                "SELECT owner, expires_at_ms FROM journal_leases WHERE lease_name = ?",
                (lease_name.strip(),),
            ).fetchone()
        return bool(
            row is not None
            and str(row["owner"]) == owner.strip()
            and int(row["expires_at_ms"]) > now_ms
        )

    def renew_lease(
        self, lease_name: str, owner: str, *, now_ms: int, ttl_ms: int
    ) -> bool:
        """Extend only a currently active lease still owned by this caller."""
        if not isinstance(lease_name, str) or not lease_name.strip():
            raise JournalValidationError("lease_name must be non-empty")
        if not isinstance(owner, str) or not owner.strip():
            raise JournalValidationError("lease owner must be non-empty")
        if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms <= 0:
            raise JournalValidationError("lease now_ms must be a positive integer")
        if isinstance(ttl_ms, bool) or not isinstance(ttl_ms, int) or not 1000 <= ttl_ms <= 900000:
            raise JournalValidationError("lease ttl_ms must be in range 1000..900000")
        self._validate_lease_horizon(now_ms, ttl_ms)
        with self._write_transaction():
            cursor = self._conn.execute(
                """
                UPDATE journal_leases
                SET expires_at_ms = ?
                WHERE lease_name = ? AND owner = ? AND expires_at_ms > ?
                """,
                (now_ms + ttl_ms, lease_name.strip(), owner.strip(), now_ms),
            )
            return cursor.rowcount == 1

    def release_lease(self, lease_name: str, owner: str) -> bool:
        """Release only the lease owned by this caller; expired leases self-recover."""
        if not isinstance(lease_name, str) or not lease_name.strip():
            raise JournalValidationError("lease_name must be non-empty")
        if not isinstance(owner, str) or not owner.strip():
            raise JournalValidationError("lease owner must be non-empty")
        with self._write_transaction():
            cursor = self._conn.execute(
                "DELETE FROM journal_leases WHERE lease_name = ? AND owner = ?",
                (lease_name.strip(), owner.strip()),
            )
            return cursor.rowcount == 1

    @staticmethod
    def _validate_append(item: JournalAppend) -> tuple[str, str, str, int]:
        if not isinstance(item, JournalAppend):
            raise JournalValidationError("append entries must be JournalAppend records")
        if not isinstance(item.event_id, str) or not item.event_id.strip():
            raise JournalValidationError("event_id must be non-empty")
        if not isinstance(item.event_type, str) or item.event_type not in VALID_EVENT_TYPES:
            raise JournalValidationError("unsupported event_type")
        if not isinstance(item.payload, Mapping) and not (
            is_dataclass(item.payload) and not isinstance(item.payload, type)
        ):
            raise JournalValidationError("event payload must be a mapping or dataclass record")
        payload_json = _canonical_json(item.payload)
        if item.occurred_at_ms is None:
            occurred_at_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        else:
            occurred_at_ms = item.occurred_at_ms
        if isinstance(occurred_at_ms, bool) or not isinstance(occurred_at_ms, int) or occurred_at_ms <= 0:
            raise JournalValidationError("occurred_at_ms must be a positive integer")
        return item.event_id.strip(), item.event_type, payload_json, occurred_at_ms

    def append(self, item: JournalAppend) -> JournalEvent:
        return self.append_batch((item,))[0]

    def append_batch(self, items: Iterable[JournalAppend]) -> tuple[JournalEvent, ...]:
        entries = tuple(items)
        if not entries:
            raise JournalValidationError("append_batch requires at least one event")
        normalized = tuple(self._validate_append(item) for item in entries)
        if len({row[0] for row in normalized}) != len(normalized):
            raise JournalValidationError("event IDs must be unique within an append batch")
        appended: list[JournalEvent] = []
        with self._write_transaction():
            for item, (event_id, event_type, payload_json, occurred_at_ms) in zip(entries, normalized):
                existing = self._conn.execute(
                    "SELECT * FROM decision_events WHERE event_id = ?", (event_id,)
                ).fetchone()
                if existing is not None:
                    same_payload = (
                        existing["event_type"] == event_type
                        and existing["payload_json"] == payload_json
                        and (item.occurred_at_ms is None or existing["occurred_at_ms"] == occurred_at_ms)
                    )
                    if not same_payload:
                        raise JournalConflictError("event_id already exists with different immutable content")
                    appended.append(self._row_to_event(existing))
                    continue
                previous = self._conn.execute(
                    "SELECT sequence, event_hash FROM decision_events ORDER BY sequence DESC LIMIT 1"
                ).fetchone()
                sequence = 1 if previous is None else int(previous["sequence"]) + 1
                prev_hash = ZERO_HASH if previous is None else str(previous["event_hash"])
                event_hash = _hash_event(
                    self.journal_id, sequence, event_id, event_type,
                    occurred_at_ms, payload_json, prev_hash,
                )
                self._conn.execute(
                    "INSERT INTO decision_events(event_id, event_type, occurred_at_ms, payload_json, prev_hash, event_hash) "
                    "VALUES(?, ?, ?, ?, ?, ?)",
                    (event_id, event_type, occurred_at_ms, payload_json, prev_hash, event_hash),
                )
                row = self._conn.execute(
                    "SELECT * FROM decision_events WHERE event_id = ?", (event_id,)
                ).fetchone()
                appended.append(self._row_to_event(row))
        return tuple(appended)

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> JournalEvent:
        return JournalEvent(
            sequence=int(row["sequence"]),
            event_id=str(row["event_id"]),
            event_type=str(row["event_type"]),
            occurred_at_ms=int(row["occurred_at_ms"]),
            payload_json=str(row["payload_json"]),
            prev_hash=str(row["prev_hash"]),
            event_hash=str(row["event_hash"]),
        )

    def read(self, *, after_sequence: int = 0, limit: int = 1000) -> tuple[JournalEvent, ...]:
        if isinstance(after_sequence, bool) or not isinstance(after_sequence, int) or after_sequence < 0:
            raise JournalValidationError("after_sequence must be a non-negative integer")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10000:
            raise JournalValidationError("limit must be between 1 and 10000")
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM decision_events WHERE sequence > ? ORDER BY sequence LIMIT ?",
                (after_sequence, limit),
            ).fetchall()
            return tuple(self._row_to_event(row) for row in rows)

    def tail(self, *, limit: int = 10) -> tuple[JournalEvent, ...]:
        """Return the newest events in ascending sequence order from one read."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10000:
            raise JournalValidationError("limit must be between 1 and 10000")
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM decision_events ORDER BY sequence DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return tuple(self._row_to_event(row) for row in reversed(rows))

    def _verify_rows(self, rows) -> None:
        previous_hash = ZERO_HASH
        expected_sequence = 1
        seen_ids: set[str] = set()
        for row in rows:
            if int(row["sequence"]) != expected_sequence:
                raise JournalIntegrityError("decision journal sequence is discontinuous")
            if row["event_type"] not in VALID_EVENT_TYPES or int(row["occurred_at_ms"]) <= 0:
                raise JournalIntegrityError("decision journal event metadata is invalid")
            if row["event_id"] in seen_ids:
                raise JournalIntegrityError("decision journal contains duplicate event IDs")
            if row["prev_hash"] != previous_hash:
                raise JournalIntegrityError("decision journal previous-hash link is invalid")
            try:
                payload = json.loads(row["payload_json"])
                if _canonical_json(payload) != row["payload_json"]:
                    raise JournalIntegrityError("decision journal payload is not canonical")
            except (json.JSONDecodeError, JournalValidationError) as exc:
                raise JournalIntegrityError("decision journal payload JSON is invalid") from exc
            expected_hash = _hash_event(
                self.journal_id, expected_sequence, str(row["event_id"]),
                str(row["event_type"]), int(row["occurred_at_ms"]),
                str(row["payload_json"]), previous_hash,
            )
            if row["event_hash"] != expected_hash:
                raise JournalIntegrityError("decision journal event hash is invalid")
            previous_hash = str(row["event_hash"])
            seen_ids.add(str(row["event_id"]))
            expected_sequence += 1

    def verified_tail(self, *, limit: int = 10) -> tuple[JournalEvent, ...]:
        """Verify the journal and return its newest events from the same read view."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10000:
            raise JournalValidationError("limit must be between 1 and 10000")
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM decision_events ORDER BY sequence"
            ).fetchall()
            self._verify_rows(rows)
            return tuple(self._row_to_event(row) for row in rows[-limit:])

    def verify_integrity(self) -> bool:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM decision_events ORDER BY sequence"
            ).fetchall()
            self._verify_rows(rows)
            return True

    @property
    def event_count(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM decision_events").fetchone()
            return int(row["n"])

    def close(self) -> None:
        with self._lock:
            self._conn.close()
