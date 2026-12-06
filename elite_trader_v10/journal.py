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
import time
import uuid
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping, Optional

JOURNAL_SCHEMA_VERSION = "2"
_PREVIOUS_JOURNAL_SCHEMA_VERSION = "1"
ZERO_HASH = "0" * 64
VALID_EVENT_TYPES = frozenset({
    "SCAN_CYCLE", "MARKET_CONTEXT", "REGIME_ASSESSMENT",
    "STRATEGY_EVALUATION", "CANDIDATE_BATCH", "RISK_DECISION",
    "PAPER_OUTCOME", "PAPER_EXECUTION_REQUEST", "PAPER_EXECUTION_RESULT",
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
        try:
            self._conn.execute("PRAGMA busy_timeout = 10000")
            self._enable_wal()
            self._conn.execute("PRAGMA synchronous = FULL")
            self._create_schema()
            self._ensure_journal()
            self.verify_integrity()
        except Exception:
            self._conn.close()
            raise

    def _enable_wal(self) -> None:
        # SQLite may return SQLITE_BUSY immediately when two fresh connections
        # negotiate WAL mode concurrently, even with busy_timeout configured.
        # Retry only that transient lock condition, with a bounded deadline.
        deadline = time.monotonic() + 10.0
        while True:
            try:
                self._conn.execute("PRAGMA journal_mode = WAL")
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)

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
            """)

    def _meta(self, key: str) -> Optional[str]:
        row = self._conn.execute(
            "SELECT value FROM journal_meta WHERE key = ?", (key,)
        ).fetchone()
        return str(row["value"]) if row else None

    def _ensure_journal(self) -> None:
        # Serialize first-open identity creation and schema migration across processes.
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                stored = self._meta("journal_id")
                if stored is None:
                    self._conn.execute(
                        "INSERT INTO journal_meta(key, value) VALUES('journal_id', ?)",
                        (self.journal_id,),
                    )
                    self._conn.execute(
                        "INSERT INTO journal_meta(key, value) VALUES('journal_instance_id', ?)",
                        (uuid.uuid4().hex,),
                    )
                    self._conn.execute(
                        "INSERT INTO journal_meta(key, value) VALUES('schema_version', ?)",
                        (JOURNAL_SCHEMA_VERSION,),
                    )
                elif stored != self.journal_id:
                    raise JournalIntegrityError("journal_id does not match existing database")
                else:
                    schema_version = self._meta("schema_version")
                    if schema_version == _PREVIOUS_JOURNAL_SCHEMA_VERSION:
                        # v1 journals had no per-database instance identity. Add it
                        # transactionally without changing the event hash chain.
                        if self._meta("journal_instance_id") is None:
                            self._conn.execute(
                                "INSERT INTO journal_meta(key, value) VALUES('journal_instance_id', ?)",
                                (uuid.uuid4().hex,),
                            )
                        self._conn.execute(
                            "UPDATE journal_meta SET value = ? WHERE key = 'schema_version'",
                            (JOURNAL_SCHEMA_VERSION,),
                        )
                    elif schema_version != JOURNAL_SCHEMA_VERSION:
                        raise JournalIntegrityError("unsupported decision journal schema version")
                    elif self._meta("journal_instance_id") is None:
                        raise JournalIntegrityError("journal instance identity is missing")
                instance_id = self._meta("journal_instance_id")
                if not isinstance(instance_id, str) or len(instance_id) != 32:
                    raise JournalIntegrityError("journal instance identity is invalid")
                try:
                    int(instance_id, 16)
                except ValueError as exc:
                    raise JournalIntegrityError("journal instance identity is invalid") from exc
                self._conn.execute("COMMIT")
                self.journal_instance_id = instance_id
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
    @contextmanager
    def read_transaction(self):
        """Hold one consistent SQLite read view across multiple journal queries."""
        with self._lock:
            owns_transaction = not self._conn.in_transaction
            if owns_transaction:
                self._conn.execute("BEGIN")
            try:
                yield
                if owns_transaction:
                    self._conn.execute("COMMIT")
            except Exception:
                if owns_transaction and self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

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
        return self.append_batch_guarded(items)

    def append_batch_guarded(
        self,
        items: Iterable[JournalAppend],
        guard: Optional[Callable[[tuple[JournalEvent, ...]], None]] = None,
    ) -> tuple[JournalEvent, ...]:
        """Atomically check the current journal view and append one batch.

        The guard runs under the same SQLite write reservation as the append.
        It must be fast, deterministic, and side-effect free; raising aborts
        the entire operation. The SQLite connection is never exposed.
        """
        entries = tuple(items)
        if not entries:
            raise JournalValidationError("append_batch requires at least one event")
        normalized = tuple(self._validate_append(item) for item in entries)
        if len({row[0] for row in normalized}) != len(normalized):
            raise JournalValidationError("event IDs must be unique within an append batch")
        appended: list[JournalEvent] = []
        with self._write_transaction():
            if guard is not None:
                rows = self._conn.execute(
                    "SELECT * FROM decision_events ORDER BY sequence"
                ).fetchall()
                guard(tuple(self._row_to_event(row) for row in rows))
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

    def verify_integrity(self) -> bool:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM decision_events ORDER BY sequence"
            ).fetchall()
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
            return True

    @property
    def event_head_hash(self) -> str:
        """Return the latest event hash from the caller's current read snapshot."""
        with self._lock:
            row = self._conn.execute(
                "SELECT event_hash FROM decision_events ORDER BY sequence DESC LIMIT 1"
            ).fetchone()
            return str(row["event_hash"]) if row is not None else ZERO_HASH

    @property
    def event_count(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM decision_events").fetchone()
            return int(row["n"])

    def close(self) -> None:
        with self._lock:
            self._conn.close()
