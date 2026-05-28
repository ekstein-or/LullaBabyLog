"""SQLite persistence layer.

A single shared connection in WAL mode. Every query is parameterized; column
names that change at runtime (e.g. for `edit_last`) are whitelisted against a
literal set before being inserted into a precomputed SQL string — never
formatted from caller-supplied input.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from agent.clock import Clock
from agent.models import (
    EDITABLE_FIELDS,
    BabyProfile,
    EventType,
    LogEventArgs,
    StoredEvent,
)

logger = logging.getLogger(__name__)

DB_COLUMNS: tuple[str, ...] = (
    "id",
    "baby",
    "ts",
    "logged_by",
    "type",
    "amount_ml",
    "food",
    "diaper",
    "weight_g",
    "note",
    "created_at",
)

# Defense in depth: every column that ``update_event`` may touch is listed
# here, distinct from the LLM-facing EDITABLE_FIELDS. ``ts`` is shared.
DB_EDITABLE_COLUMNS: frozenset[str] = frozenset(EDITABLE_FIELDS)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    baby        TEXT NOT NULL,
    ts          TEXT NOT NULL,
    logged_by   TEXT NOT NULL,
    type        TEXT NOT NULL,
    amount_ml   REAL,
    food        TEXT,
    diaper      TEXT,
    weight_g    REAL,
    note        TEXT,
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_baby_ts      ON events(baby, ts);
CREATE INDEX IF NOT EXISTS idx_events_baby_type_ts ON events(baby, type, ts);

CREATE TABLE IF NOT EXISTS working_memory (
    chat_id INTEGER NOT NULL,
    role    TEXT NOT NULL,
    content TEXT NOT NULL,
    ts      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_memory_chat_ts ON working_memory(chat_id, ts);

CREATE TABLE IF NOT EXISTS baby_profiles (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    baby_key                TEXT NOT NULL UNIQUE,
    consented_name          TEXT,
    name_consented_at       TEXT,
    name_offer_declined_at  TEXT,
    gender                  TEXT,
    dob                     TEXT,
    weight_g                REAL,
    height_cm               REAL,
    optional_fields_offered_at TEXT,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL
);
"""

# Whitelisted columns the LLM tool layer is allowed to set on a profile.
# Boolean *event* fields (`consent_to_name`, `name_offer_declined`,
# `optional_fields_offered`) are mapped to their *_at columns by the dispatcher
# — the model never picks a column name directly.
PROFILE_EDITABLE_COLUMNS: frozenset[str] = frozenset(
    {
        "consented_name",
        "gender",
        "dob",
        "weight_g",
        "height_cm",
        "name_consented_at",
        "name_offer_declined_at",
        "optional_fields_offered_at",
    }
)


class Database:
    def __init__(self, path: Path, clock: Clock) -> None:
        self._path = path
        self._clock = clock
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            self._path,
            isolation_level=None,  # autocommit; we manage transactions explicitly
            check_same_thread=False,
            detect_types=0,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA foreign_keys=ON")

    def close(self) -> None:
        self._conn.close()

    def init_schema(self) -> None:
        with self._conn:
            self._conn.executescript(_SCHEMA)

    # --- events -----------------------------------------------------------

    def insert_event(self, *, baby: str, logged_by: str, args: LogEventArgs) -> StoredEvent:
        created_at = self._clock.now().isoformat()
        ts = args.ts.isoformat()
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO events
                  (baby, ts, logged_by, type, amount_ml, food, diaper, weight_g, note, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    baby,
                    ts,
                    logged_by,
                    args.type,
                    args.amount_ml,
                    args.food,
                    args.diaper,
                    args.weight_g,
                    args.note,
                    created_at,
                ),
            )
            event_id = cur.lastrowid
        if event_id is None:
            raise RuntimeError("INSERT did not return a row id")
        return self._fetch_event(event_id)

    def update_event(self, event_id: int, fields: dict[str, Any]) -> StoredEvent:
        if not fields:
            raise ValueError("update_event requires at least one field.")
        unknown = set(fields) - DB_EDITABLE_COLUMNS
        if unknown:
            raise ValueError(f"refusing to update unknown columns: {sorted(unknown)}")
        # Build SQL from a literal set so column names never come from input.
        set_clauses = []
        values: list[Any] = []
        for col in DB_COLUMNS:
            if col in fields:
                set_clauses.append(f"{col} = ?")
                value = fields[col]
                if isinstance(value, datetime):
                    value = value.isoformat()
                values.append(value)
        if not set_clauses:
            raise ValueError("no editable fields to update.")
        # set_clauses come from DB_COLUMNS (a literal tuple); columns can never
        # be supplied by the caller — see DB_EDITABLE_COLUMNS check above.
        sql = "UPDATE events SET " + ", ".join(set_clauses) + " WHERE id = ?"  # noqa: S608  # nosec B608
        values.append(event_id)
        with self._conn:
            cur = self._conn.execute(sql, values)
        if cur.rowcount == 0:
            raise ValueError(f"no event with id {event_id}.")
        return self._fetch_event(event_id)

    def find_last_event(self, baby: str, type_: EventType | None) -> StoredEvent | None:
        if type_ is None:
            row = self._conn.execute(
                "SELECT * FROM events WHERE baby = ? ORDER BY ts DESC, id DESC LIMIT 1",
                (baby,),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT * FROM events WHERE baby = ? AND type = ? "
                "ORDER BY ts DESC, id DESC LIMIT 1",
                (baby, type_),
            ).fetchone()
        return _row_to_event(row) if row else None

    def find_dedupe_candidate(
        self, baby: str, type_: EventType, ts: datetime, window: timedelta
    ) -> StoredEvent | None:
        start = (ts - window).isoformat()
        end = (ts + window).isoformat()
        row = self._conn.execute(
            "SELECT * FROM events WHERE baby = ? AND type = ? AND ts BETWEEN ? AND ? "
            "ORDER BY ts DESC LIMIT 1",
            (baby, type_, start, end),
        ).fetchone()
        return _row_to_event(row) if row else None

    # --- queries ----------------------------------------------------------

    def daily_summary(self, baby: str, day: date, tz: ZoneInfo) -> list[StoredEvent]:
        start, end = _day_bounds(day, tz)
        rows = self._conn.execute(
            "SELECT * FROM events WHERE baby = ? AND ts >= ? AND ts < ? ORDER BY ts",
            (baby, start.isoformat(), end.isoformat()),
        ).fetchall()
        return [_row_to_event(r) for r in rows]

    def feed_total_ml(self, baby: str, day: date, tz: ZoneInfo) -> float:
        start, end = _day_bounds(day, tz)
        row = self._conn.execute(
            "SELECT COALESCE(SUM(amount_ml), 0) AS total FROM events "
            "WHERE baby = ? AND type = 'feed' AND ts >= ? AND ts < ?",
            (baby, start.isoformat(), end.isoformat()),
        ).fetchone()
        return float(row["total"]) if row else 0.0

    def count_by_type(self, baby: str, day: date, type_: EventType, tz: ZoneInfo) -> int:
        start, end = _day_bounds(day, tz)
        row = self._conn.execute(
            "SELECT COUNT(*) AS c FROM events WHERE baby = ? AND type = ? AND ts >= ? AND ts < ?",
            (baby, type_, start.isoformat(), end.isoformat()),
        ).fetchone()
        return int(row["c"]) if row else 0

    def time_since_last(self, baby: str, type_: EventType) -> timedelta | None:
        last = self.find_last_event(baby, type_)
        if last is None:
            return None
        return self._clock.now() - last.ts

    def sleep_duration(self, baby: str, day: date, tz: ZoneInfo) -> timedelta:
        events = self.daily_summary(baby, day, tz)
        total = timedelta()
        current_start: datetime | None = None
        for event in events:
            if event.type == "sleep_start" and current_start is None:
                current_start = event.ts
            elif event.type == "sleep_end" and current_start is not None:
                total += event.ts - current_start
                current_start = None
        return total

    # --- working memory --------------------------------------------------

    def load_working_memory(self, chat_id: int, n_turns: int) -> list[tuple[str, str]]:
        # Each turn = 1 user message + up to 1 assistant message → fetch 2*n rows.
        rows = self._conn.execute(
            "SELECT role, content FROM working_memory WHERE chat_id = ? "
            "ORDER BY ts DESC, rowid DESC LIMIT ?",
            (chat_id, n_turns * 2),
        ).fetchall()
        return [(r["role"], r["content"]) for r in reversed(rows)]

    def append_working_memory(self, chat_id: int, role: str, content: str) -> None:
        if role not in ("user", "assistant"):
            raise ValueError(f"unsupported memory role: {role!r}")
        ts = self._clock.now().isoformat()
        with self._conn:
            self._conn.execute(
                "INSERT INTO working_memory (chat_id, role, content, ts) VALUES (?, ?, ?, ?)",
                (chat_id, role, content, ts),
            )

    def trim_working_memory(self, chat_id: int, max_chars: int) -> None:
        rows = self._conn.execute(
            "SELECT rowid, content FROM working_memory WHERE chat_id = ? ORDER BY ts ASC",
            (chat_id,),
        ).fetchall()
        total = sum(len(r["content"]) for r in rows)
        to_drop: list[int] = []
        i = 0
        while total > max_chars and i < len(rows):
            to_drop.append(rows[i]["rowid"])
            total -= len(rows[i]["content"])
            i += 1
        if to_drop:
            placeholders = ",".join("?" * len(to_drop))
            with self._conn:
                # ``placeholders`` is built from ``len(to_drop)`` "?" tokens —
                # never from user/LLM input. Values bound via parameters.
                self._conn.execute(
                    f"DELETE FROM working_memory WHERE rowid IN ({placeholders})",  # noqa: S608  # nosec B608
                    to_drop,
                )

    def clear_pending_chat(self, chat_id: int) -> None:
        """Test helper — not used at runtime."""
        with self._conn:
            self._conn.execute("DELETE FROM working_memory WHERE chat_id = ?", (chat_id,))

    # --- baby profile ----------------------------------------------------

    def get_baby_profile(self, baby_key: str) -> BabyProfile:
        """Return the profile row for ``baby_key``, creating it lazily if absent.

        ``baby_key`` is the stable identifier used in the ``events.baby``
        column (typically ``Settings.BABY_NAME``). Display name is stored
        separately in ``consented_name`` and only after explicit consent.
        """
        row = self._conn.execute(
            "SELECT * FROM baby_profiles WHERE baby_key = ?", (baby_key,)
        ).fetchone()
        if row is None:
            now_iso = self._clock.now().isoformat()
            with self._conn:
                cur = self._conn.execute(
                    "INSERT INTO baby_profiles (baby_key, created_at, updated_at) "
                    "VALUES (?, ?, ?)",
                    (baby_key, now_iso, now_iso),
                )
            profile_id = cur.lastrowid
            row = self._conn.execute(
                "SELECT * FROM baby_profiles WHERE id = ?", (profile_id,)
            ).fetchone()
        assert row is not None
        return _row_to_profile(row)

    def upsert_baby_profile(self, baby_key: str, fields: dict[str, Any]) -> BabyProfile:
        """Apply a whitelisted column→value diff to the profile.

        The column whitelist (``PROFILE_EDITABLE_COLUMNS``) is the only set the
        LLM tool layer is allowed to touch. ``baby_key`` is taken from
        ``ToolContext``, not from caller input. SQL ``SET`` clauses are built
        from a literal column tuple — column names never come from input.
        """
        if not fields:
            raise ValueError("upsert_baby_profile requires at least one field.")
        unknown = set(fields) - PROFILE_EDITABLE_COLUMNS
        if unknown:
            raise ValueError(f"refusing to update unknown profile columns: {sorted(unknown)}")
        # Ensure the row exists.
        self.get_baby_profile(baby_key)
        set_clauses: list[str] = []
        values: list[Any] = []
        for col in (
            "consented_name",
            "gender",
            "dob",
            "weight_g",
            "height_cm",
            "name_consented_at",
            "name_offer_declined_at",
            "optional_fields_offered_at",
        ):
            if col in fields:
                set_clauses.append(f"{col} = ?")
                values.append(fields[col])
        if not set_clauses:
            raise ValueError("no editable profile fields to update.")
        set_clauses.append("updated_at = ?")
        values.append(self._clock.now().isoformat())
        # set_clauses come from the literal column tuple above; values are
        # bound via parameters. Bandit/ruff S608 false-positive.
        sql = (
            "UPDATE baby_profiles SET "  # noqa: S608  # nosec B608
            + ", ".join(set_clauses)
            + " WHERE baby_key = ?"
        )
        values.append(baby_key)
        with self._conn:
            self._conn.execute(sql, values)
        return self.get_baby_profile(baby_key)

    # --- internals --------------------------------------------------------

    def _fetch_event(self, event_id: int) -> StoredEvent:
        row = self._conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
        if row is None:
            raise LookupError(f"event {event_id} not found")
        return _row_to_event(row)


def _row_to_profile(row: sqlite3.Row) -> BabyProfile:
    def _parse_dt(v: object) -> datetime | None:
        if not isinstance(v, str) or not v:
            return None
        try:
            return datetime.fromisoformat(v)
        except ValueError:
            return None

    return BabyProfile(
        id=row["id"],
        baby_key=row["baby_key"],
        consented_name=row["consented_name"],
        name_consented_at=_parse_dt(row["name_consented_at"]),
        name_offer_declined_at=_parse_dt(row["name_offer_declined_at"]),
        gender=row["gender"],
        dob=row["dob"],
        weight_g=row["weight_g"],
        height_cm=row["height_cm"],
        optional_fields_offered_at=_parse_dt(row["optional_fields_offered_at"]),
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
    )


def _row_to_event(row: sqlite3.Row) -> StoredEvent:
    return StoredEvent(
        id=row["id"],
        baby=row["baby"],
        ts=datetime.fromisoformat(row["ts"]),
        logged_by=row["logged_by"],
        type=row["type"],
        amount_ml=row["amount_ml"],
        food=row["food"],
        diaper=row["diaper"],
        weight_g=row["weight_g"],
        note=row["note"],
        created_at=datetime.fromisoformat(row["created_at"]),
    )


def _day_bounds(day: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    start = datetime(day.year, day.month, day.day, tzinfo=tz)
    end = start + timedelta(days=1)
    return start, end


def dump_json_safe(row: sqlite3.Row) -> str:
    """Helper for debug logs — never logs at info+."""
    return json.dumps(dict(row), default=str)
