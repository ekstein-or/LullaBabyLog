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
from agent.migrations import MigrationContext, run_migrations
from agent.models import (
    CAREGIVER_ROLES,
    EDITABLE_FIELDS,
    BabyProfile,
    Caregiver,
    CaregiverRole,
    EventType,
    Family,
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
        "setup_complete_at",
    }
)

# Allowed onboarding-state step tokens. The state machine writes one of
# these to ``onboarding_state.step``; anything else is rejected.
ONBOARDING_STEPS: frozenset[str] = frozenset(
    {
        "name",
        "gender",
        "dob",
        "weight",
        "height",
        "twins",
        "baby2_name",
        "baby2_gender",
        "baby2_dob",
        "baby2_weight",
        "baby2_height",
        "done",
    }
)

ONBOARDING_PENDING_COLUMNS: frozenset[str] = frozenset(
    {
        "pending_name",
        "pending_gender",
        "pending_dob",
        "pending_weight_g",
        "pending_height_cm",
        "pending_baby_key",
    }
)

# Allowed enrollment-state step tokens and the columns the stash may carry.
# Same whitelist-before-SQL discipline as onboarding: column names are only
# ever these literals, values are always bound parameters.
ENROLLMENT_STEPS: frozenset[str] = frozenset({"awaiting_name"})

ENROLLMENT_PENDING_COLUMNS: frozenset[str] = frozenset({"pending_text"})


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

    def init_schema(
        self,
        *,
        default_group_id: int | None = None,
        default_tz: str = "UTC",
        family_name: str | None = None,
    ) -> None:
        """Apply all pending forward-only migrations (see :mod:`agent.migrations`).

        The optional ``default_*`` arguments are the operator's single
        configured group, threaded into the backfill migration so it can stamp
        a legacy install's previously un-scoped rows with the right
        ``family_id``. They are ignored once the backfill has already run.
        """
        context = MigrationContext(
            now_iso=self._clock.now().isoformat(),
            default_group_id=default_group_id,
            default_tz=default_tz,
            family_name=family_name,
        )
        run_migrations(self._conn, context)

    # --- events -----------------------------------------------------------

    def insert_event(
        self, family_id: int, *, baby: str, logged_by: str, args: LogEventArgs
    ) -> StoredEvent:
        created_at = self._clock.now().isoformat()
        ts = args.ts.isoformat()
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO events
                  (family_id, baby, ts, logged_by, type,
                   amount_ml, food, diaper, weight_g, note, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    family_id,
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
        return self._fetch_event(family_id, event_id)

    def update_event(self, family_id: int, event_id: int, fields: dict[str, Any]) -> StoredEvent:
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
        # be supplied by the caller — see DB_EDITABLE_COLUMNS check above. The
        # family_id term is the tenant guard: an event belonging to another
        # family is never updated, even if its id is supplied.
        sql = (
            "UPDATE events SET "  # noqa: S608  # nosec B608
            + ", ".join(set_clauses)
            + " WHERE id = ? AND family_id = ?"
        )
        values.extend([event_id, family_id])
        with self._conn:
            cur = self._conn.execute(sql, values)
        if cur.rowcount == 0:
            raise ValueError(f"no event with id {event_id}.")
        return self._fetch_event(family_id, event_id)

    def find_last_event(
        self, family_id: int, baby: str, type_: EventType | None
    ) -> StoredEvent | None:
        if type_ is None:
            row = self._conn.execute(
                "SELECT * FROM events WHERE family_id = ? AND baby = ? "
                "ORDER BY ts DESC, id DESC LIMIT 1",
                (family_id, baby),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT * FROM events WHERE family_id = ? AND baby = ? AND type = ? "
                "ORDER BY ts DESC, id DESC LIMIT 1",
                (family_id, baby, type_),
            ).fetchone()
        return _row_to_event(row) if row else None

    def find_dedupe_candidate(
        self, family_id: int, baby: str, type_: EventType, ts: datetime, window: timedelta
    ) -> StoredEvent | None:
        start = (ts - window).isoformat()
        end = (ts + window).isoformat()
        row = self._conn.execute(
            "SELECT * FROM events WHERE family_id = ? AND baby = ? AND type = ? "
            "AND ts BETWEEN ? AND ? ORDER BY ts DESC LIMIT 1",
            (family_id, baby, type_, start, end),
        ).fetchone()
        return _row_to_event(row) if row else None

    # --- queries ----------------------------------------------------------

    def daily_summary(
        self, family_id: int, baby: str, day: date, tz: ZoneInfo
    ) -> list[StoredEvent]:
        start, end = _day_bounds(day, tz)
        rows = self._conn.execute(
            "SELECT * FROM events WHERE family_id = ? AND baby = ? AND ts >= ? AND ts < ? "
            "ORDER BY ts",
            (family_id, baby, start.isoformat(), end.isoformat()),
        ).fetchall()
        return [_row_to_event(r) for r in rows]

    def events_in_range(
        self, family_id: int, baby: str, start: datetime, end: datetime
    ) -> list[StoredEvent]:
        """All events in ``[start, end)`` ordered by ts ascending.

        Used by the checkup summary to pair sleep blocks across day boundaries
        (an overnight sleep_start/sleep_end straddling midnight).
        """
        rows = self._conn.execute(
            "SELECT * FROM events WHERE family_id = ? AND baby = ? AND ts >= ? AND ts < ? "
            "ORDER BY ts, id",
            (family_id, baby, start.isoformat(), end.isoformat()),
        ).fetchall()
        return [_row_to_event(r) for r in rows]

    def feed_total_ml(self, family_id: int, baby: str, day: date, tz: ZoneInfo) -> float:
        start, end = _day_bounds(day, tz)
        row = self._conn.execute(
            "SELECT COALESCE(SUM(amount_ml), 0) AS total FROM events "
            "WHERE family_id = ? AND baby = ? AND type = 'feed' AND ts >= ? AND ts < ?",
            (family_id, baby, start.isoformat(), end.isoformat()),
        ).fetchone()
        return float(row["total"]) if row else 0.0

    def count_by_type(
        self, family_id: int, baby: str, day: date, type_: EventType, tz: ZoneInfo
    ) -> int:
        start, end = _day_bounds(day, tz)
        row = self._conn.execute(
            "SELECT COUNT(*) AS c FROM events "
            "WHERE family_id = ? AND baby = ? AND type = ? AND ts >= ? AND ts < ?",
            (family_id, baby, type_, start.isoformat(), end.isoformat()),
        ).fetchone()
        return int(row["c"]) if row else 0

    def time_since_last(self, family_id: int, baby: str, type_: EventType) -> timedelta | None:
        last = self.find_last_event(family_id, baby, type_)
        if last is None:
            return None
        return self._clock.now() - last.ts

    def recent_events(
        self, family_id: int, baby: str, type_: EventType, limit: int
    ) -> list[StoredEvent]:
        """The ``limit`` most recent events of ``type_``, newest first.

        Used by the insights engine to average recent intervals (e.g. typical
        gap between feeds). ``limit`` is clamped to a sane ceiling so a bad
        caller can never ask for an unbounded scan.
        """
        capped = max(0, min(limit, 200))
        if capped == 0:
            return []
        rows = self._conn.execute(
            "SELECT * FROM events WHERE family_id = ? AND baby = ? AND type = ? "
            "ORDER BY ts DESC, id DESC LIMIT ?",
            (family_id, baby, type_, capped),
        ).fetchall()
        return [_row_to_event(r) for r in rows]

    def count_wet_diapers(self, family_id: int, baby: str, start: datetime, end: datetime) -> int:
        """Count diapers indicating urine (``wet`` or ``both``) in ``[start, end)``.

        Wet-diaper count is the hydration proxy surfaced by the insights
        engine. ``both`` counts because it includes urine.
        """
        row = self._conn.execute(
            "SELECT COUNT(*) AS c FROM events "
            "WHERE family_id = ? AND baby = ? AND type = 'diaper' AND diaper IN ('wet', 'both') "
            "AND ts >= ? AND ts < ?",
            (family_id, baby, start.isoformat(), end.isoformat()),
        ).fetchone()
        return int(row["c"]) if row else 0

    def count_diapers(self, family_id: int, baby: str, start: datetime, end: datetime) -> int:
        """Count all diaper events (any kind) in ``[start, end)``.

        Used by the insights engine to tell "no diapers logged" apart from
        "low hydration" — a zero wet-count means nothing only if diapers were
        actually being logged.
        """
        row = self._conn.execute(
            "SELECT COUNT(*) AS c FROM events "
            "WHERE family_id = ? AND baby = ? AND type = 'diaper' AND ts >= ? AND ts < ?",
            (family_id, baby, start.isoformat(), end.isoformat()),
        ).fetchone()
        return int(row["c"]) if row else 0

    def sleep_duration(self, family_id: int, baby: str, day: date, tz: ZoneInfo) -> timedelta:
        events = self.daily_summary(family_id, baby, day, tz)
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

    def load_working_memory(
        self, family_id: int, chat_id: int, n_turns: int
    ) -> list[tuple[str, str]]:
        # Each turn = 1 user message + up to 1 assistant message → fetch 2*n rows.
        rows = self._conn.execute(
            "SELECT role, content FROM working_memory WHERE family_id = ? AND chat_id = ? "
            "ORDER BY ts DESC, rowid DESC LIMIT ?",
            (family_id, chat_id, n_turns * 2),
        ).fetchall()
        return [(r["role"], r["content"]) for r in reversed(rows)]

    def append_working_memory(self, family_id: int, chat_id: int, role: str, content: str) -> None:
        if role not in ("user", "assistant"):
            raise ValueError(f"unsupported memory role: {role!r}")
        ts = self._clock.now().isoformat()
        with self._conn:
            self._conn.execute(
                "INSERT INTO working_memory (family_id, chat_id, role, content, ts) "
                "VALUES (?, ?, ?, ?, ?)",
                (family_id, chat_id, role, content, ts),
            )

    def trim_working_memory(self, family_id: int, chat_id: int, max_chars: int) -> None:
        rows = self._conn.execute(
            "SELECT rowid, content FROM working_memory WHERE family_id = ? AND chat_id = ? "
            "ORDER BY ts ASC",
            (family_id, chat_id),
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

    def clear_pending_chat(self, family_id: int, chat_id: int) -> None:
        """Test helper — not used at runtime."""
        with self._conn:
            self._conn.execute(
                "DELETE FROM working_memory WHERE family_id = ? AND chat_id = ?",
                (family_id, chat_id),
            )

    # --- baby profile ----------------------------------------------------

    def get_baby_profile(self, family_id: int, baby_key: str) -> BabyProfile:
        """Return the profile row for ``(family_id, baby_key)``, creating it lazily.

        ``baby_key`` is the stable identifier used in the ``events.baby``
        column (typically ``Settings.BABY_NAME``); it is unique *within a
        family*, not globally. Display name is stored separately in
        ``consented_name`` and only after explicit consent.
        """
        row = self._conn.execute(
            "SELECT * FROM baby_profiles WHERE family_id = ? AND baby_key = ?",
            (family_id, baby_key),
        ).fetchone()
        if row is None:
            now_iso = self._clock.now().isoformat()
            with self._conn:
                cur = self._conn.execute(
                    "INSERT INTO baby_profiles (family_id, baby_key, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?)",
                    (family_id, baby_key, now_iso, now_iso),
                )
            profile_id = cur.lastrowid
            row = self._conn.execute(
                "SELECT * FROM baby_profiles WHERE id = ?", (profile_id,)
            ).fetchone()
        assert row is not None
        return _row_to_profile(row)

    def upsert_baby_profile(
        self, family_id: int, baby_key: str, fields: dict[str, Any]
    ) -> BabyProfile:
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
        self.get_baby_profile(family_id, baby_key)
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
            "setup_complete_at",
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
            + " WHERE family_id = ? AND baby_key = ?"
        )
        values.extend([family_id, baby_key])
        with self._conn:
            self._conn.execute(sql, values)
        return self.get_baby_profile(family_id, baby_key)

    def list_baby_profiles(self, family_id: int) -> list[BabyProfile]:
        """All profile rows for the family, ordered by id. Used to detect twins."""
        rows = self._conn.execute(
            "SELECT * FROM baby_profiles WHERE family_id = ? ORDER BY id ASC", (family_id,)
        ).fetchall()
        return [_row_to_profile(r) for r in rows]

    # --- onboarding state -------------------------------------------------

    def get_onboarding_state(
        self, family_id: int, chat_id: int, baby_key: str
    ) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM onboarding_state WHERE family_id = ? AND chat_id = ? AND baby_key = ?",
            (family_id, chat_id, baby_key),
        ).fetchone()
        if row is None:
            return None
        return dict(row)

    def upsert_onboarding_state(
        self,
        family_id: int,
        chat_id: int,
        baby_key: str,
        *,
        step: str,
        pending: dict[str, Any] | None = None,
    ) -> None:
        """Insert or update the per-(family, chat) onboarding row.

        ``step`` must be one of :data:`ONBOARDING_STEPS`. ``pending`` may
        carry a subset of :data:`ONBOARDING_PENDING_COLUMNS`. Both are
        whitelisted before any SQL is built — column names never come from
        the caller (or the model).
        """
        if step not in ONBOARDING_STEPS:
            raise ValueError(f"unknown onboarding step: {step!r}")
        pending = pending or {}
        unknown = set(pending) - ONBOARDING_PENDING_COLUMNS
        if unknown:
            raise ValueError(f"refusing to set unknown pending cols: {sorted(unknown)}")
        now_iso = self._clock.now().isoformat()
        existing = self.get_onboarding_state(family_id, chat_id, baby_key)
        with self._conn:
            if existing is None:
                cols = ["family_id", "chat_id", "baby_key", "step", *pending.keys(), "updated_at"]
                placeholders = ",".join("?" for _ in cols)
                # cols come from whitelist literals; values are bound.
                self._conn.execute(
                    f"INSERT INTO onboarding_state ({','.join(cols)}) "  # noqa: S608  # nosec B608
                    f"VALUES ({placeholders})",
                    [family_id, chat_id, baby_key, step, *pending.values(), now_iso],
                )
            else:
                set_clauses = ["step = ?"]
                values: list[Any] = [step]
                for col, value in pending.items():
                    set_clauses.append(f"{col} = ?")
                    values.append(value)
                set_clauses.append("updated_at = ?")
                values.append(now_iso)
                values.extend([family_id, chat_id, baby_key])
                self._conn.execute(
                    "UPDATE onboarding_state SET "  # noqa: S608  # nosec B608
                    + ", ".join(set_clauses)
                    + " WHERE family_id = ? AND chat_id = ? AND baby_key = ?",
                    values,
                )

    def clear_onboarding_state(self, family_id: int, chat_id: int, baby_key: str) -> None:
        with self._conn:
            self._conn.execute(
                "DELETE FROM onboarding_state WHERE family_id = ? AND chat_id = ? AND baby_key = ?",
                (family_id, chat_id, baby_key),
            )

    # --- family & caregivers ---------------------------------------------

    def get_or_create_family(self, group_id: int, *, name: str | None = None) -> Family:
        """Return the family row for ``group_id``, creating it lazily if absent.

        One family per running instance in practice (the configured group). A
        passed ``name`` is only applied when the row is first created.
        """
        row = self._conn.execute(
            "SELECT * FROM family WHERE telegram_group_id = ?", (group_id,)
        ).fetchone()
        if row is None:
            now_iso = self._clock.now().isoformat()
            with self._conn:
                cur = self._conn.execute(
                    "INSERT INTO family (name, telegram_group_id, enrollment_open, "
                    "created_at, updated_at) VALUES (?, ?, 1, ?, ?)",
                    (name, group_id, now_iso, now_iso),
                )
            row = self._conn.execute(
                "SELECT * FROM family WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
        assert row is not None
        return _row_to_family(row)

    def find_family_by_group(self, group_id: int) -> Family | None:
        """The family for ``group_id``, or ``None`` — a pure read (no creation).

        Used to resolve a chat to its tenant without provisioning. Multi-family
        provisioning is gated by ``authorize()`` (caps + rate limit), so the
        read path must never create a family as a side effect.
        """
        row = self._conn.execute(
            "SELECT * FROM family WHERE telegram_group_id = ?", (group_id,)
        ).fetchone()
        return _row_to_family(row) if row is not None else None

    def count_families(self) -> int:
        """Total number of families (the global cap is checked against this)."""
        row = self._conn.execute("SELECT COUNT(*) AS c FROM family").fetchone()
        return int(row["c"]) if row else 0

    def create_family(self, group_id: int, *, name: str | None = None) -> Family:
        """Provision a new family for ``group_id`` (must not already exist).

        The atomic provisioning entry point for auto-enroll. Raises if a family
        already owns ``group_id`` so a double-enroll race surfaces rather than
        silently creating a second tenant for the same chat.
        """
        now_iso = self._clock.now().isoformat()
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO family (name, telegram_group_id, enrollment_open, "
                "created_at, updated_at) VALUES (?, ?, 1, ?, ?)",
                (name, group_id, now_iso, now_iso),
            )
        row = self._conn.execute("SELECT * FROM family WHERE id = ?", (cur.lastrowid,)).fetchone()
        assert row is not None
        return _row_to_family(row)

    def find_caregiver(self, group_id: int, user_id: int) -> Caregiver | None:
        """Active caregiver for ``user_id`` in the family owning ``group_id``."""
        row = self._conn.execute(
            "SELECT c.* FROM caregivers c JOIN family f ON c.family_id = f.id "
            "WHERE f.telegram_group_id = ? AND c.telegram_user_id = ? AND c.status = 'active'",
            (group_id, user_id),
        ).fetchone()
        return _row_to_caregiver(row) if row else None

    def list_caregivers(self, group_id: int) -> list[Caregiver]:
        """Active caregivers for the family owning ``group_id``, oldest first."""
        rows = self._conn.execute(
            "SELECT c.* FROM caregivers c JOIN family f ON c.family_id = f.id "
            "WHERE f.telegram_group_id = ? AND c.status = 'active' ORDER BY c.id ASC",
            (group_id,),
        ).fetchall()
        return [_row_to_caregiver(r) for r in rows]

    def count_caregivers(self, group_id: int) -> int:
        """Number of active caregivers in the family owning ``group_id``."""
        row = self._conn.execute(
            "SELECT COUNT(*) AS c FROM caregivers cg JOIN family f ON cg.family_id = f.id "
            "WHERE f.telegram_group_id = ? AND cg.status = 'active'",
            (group_id,),
        ).fetchone()
        return int(row["c"]) if row else 0

    def enroll_caregiver(
        self,
        group_id: int,
        user_id: int,
        *,
        display_name: str,
        role: CaregiverRole | None = None,
    ) -> Caregiver:
        """Insert (or reactivate/rename) a caregiver. ``role`` is whitelisted.

        Idempotent on ``(family, telegram_user_id)``: a returning caregiver is
        reactivated and renamed rather than duplicated. ``display_name`` and
        ``role`` are values bound as parameters; ``role`` is checked against the
        :data:`agent.models.CAREGIVER_ROLES` whitelist before any write.
        """
        cleaned = display_name.strip()
        if not cleaned:
            raise ValueError("caregiver display_name must be non-empty.")
        if role is not None and role not in CAREGIVER_ROLES:
            raise ValueError(f"unknown caregiver role: {role!r}")
        family = self.get_or_create_family(group_id)
        now_iso = self._clock.now().isoformat()
        with self._conn:
            self._conn.execute(
                "INSERT INTO caregivers "
                "(family_id, telegram_user_id, display_name, role, enrolled_at, status) "
                "VALUES (?, ?, ?, ?, ?, 'active') "
                "ON CONFLICT(family_id, telegram_user_id) DO UPDATE SET "
                "display_name = excluded.display_name, role = excluded.role, status = 'active'",
                (family.id, user_id, cleaned, role, now_iso),
            )
        caregiver = self.find_caregiver(group_id, user_id)
        if caregiver is None:
            raise RuntimeError("enroll_caregiver did not persist a caregiver row")
        return caregiver

    def set_enrollment_open(self, group_id: int, is_open: bool) -> Family:
        """Open or close self-enrollment for the family (backs ``/lock``)."""
        family = self.get_or_create_family(group_id)
        now_iso = self._clock.now().isoformat()
        with self._conn:
            self._conn.execute(
                "UPDATE family SET enrollment_open = ?, updated_at = ? WHERE id = ?",
                (1 if is_open else 0, now_iso, family.id),
            )
        return self.get_or_create_family(group_id)

    # --- enrollment state (stash → ask → replay) --------------------------

    def get_enrollment_state(self, chat_id: int, user_id: int) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM enrollment_state WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        ).fetchone()
        if row is None:
            return None
        return dict(row)

    def upsert_enrollment_state(
        self,
        chat_id: int,
        user_id: int,
        *,
        step: str,
        pending: dict[str, Any] | None = None,
    ) -> None:
        """Insert or update the per-(chat, user) enrollment row.

        ``step`` must be in :data:`ENROLLMENT_STEPS`; ``pending`` keys must be in
        :data:`ENROLLMENT_PENDING_COLUMNS`. Both are whitelisted before any SQL
        is built — column names never come from the caller. Mirrors
        ``upsert_onboarding_state``.
        """
        if step not in ENROLLMENT_STEPS:
            raise ValueError(f"unknown enrollment step: {step!r}")
        pending = pending or {}
        unknown = set(pending) - ENROLLMENT_PENDING_COLUMNS
        if unknown:
            raise ValueError(f"refusing to set unknown pending cols: {sorted(unknown)}")
        now_iso = self._clock.now().isoformat()
        existing = self.get_enrollment_state(chat_id, user_id)
        with self._conn:
            if existing is None:
                cols = ["chat_id", "user_id", "step", *pending.keys(), "updated_at"]
                placeholders = ",".join("?" for _ in cols)
                # cols come from whitelist literals; values are bound.
                self._conn.execute(
                    f"INSERT INTO enrollment_state ({','.join(cols)}) "  # noqa: S608  # nosec B608
                    f"VALUES ({placeholders})",
                    [chat_id, user_id, step, *pending.values(), now_iso],
                )
            else:
                set_clauses = ["step = ?"]
                values: list[Any] = [step]
                for col, value in pending.items():
                    set_clauses.append(f"{col} = ?")
                    values.append(value)
                set_clauses.append("updated_at = ?")
                values.append(now_iso)
                values.extend([chat_id, user_id])
                self._conn.execute(
                    "UPDATE enrollment_state SET "  # noqa: S608  # nosec B608
                    + ", ".join(set_clauses)
                    + " WHERE chat_id = ? AND user_id = ?",
                    values,
                )

    def clear_enrollment_state(self, chat_id: int, user_id: int) -> None:
        with self._conn:
            self._conn.execute(
                "DELETE FROM enrollment_state WHERE chat_id = ? AND user_id = ?",
                (chat_id, user_id),
            )

    # --- proactive state --------------------------------------------------

    def get_proactive_sent_at(self, family_id: int, chat_id: int, slot: str) -> datetime | None:
        row = self._conn.execute(
            "SELECT sent_at FROM proactive_state WHERE family_id = ? AND chat_id = ? AND slot = ?",
            (family_id, chat_id, slot),
        ).fetchone()
        if row is None:
            return None
        try:
            return datetime.fromisoformat(row["sent_at"])
        except ValueError:
            return None

    def mark_proactive_sent(self, family_id: int, chat_id: int, slot: str, when: datetime) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO proactive_state (family_id, chat_id, slot, sent_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(family_id, chat_id, slot) DO UPDATE SET sent_at = excluded.sent_at",
                (family_id, chat_id, slot, when.isoformat()),
            )

    # --- nudge log --------------------------------------------------------

    def record_nudge(self, family_id: int, chat_id: int, rule: str, when: datetime) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO nudge_log (family_id, chat_id, rule, sent_at) VALUES (?, ?, ?, ?)",
                (family_id, chat_id, rule, when.isoformat()),
            )

    def count_nudges_since(self, family_id: int, chat_id: int, since: datetime) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS c FROM nudge_log "
            "WHERE family_id = ? AND chat_id = ? AND sent_at >= ?",
            (family_id, chat_id, since.isoformat()),
        ).fetchone()
        return int(row["c"]) if row else 0

    def last_nudge_at(
        self, family_id: int, chat_id: int, rule: str | None = None
    ) -> datetime | None:
        """Most recent nudge time for the chat, optionally filtered to one rule."""
        if rule is None:
            row = self._conn.execute(
                "SELECT MAX(sent_at) AS ts FROM nudge_log WHERE family_id = ? AND chat_id = ?",
                (family_id, chat_id),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT MAX(sent_at) AS ts FROM nudge_log "
                "WHERE family_id = ? AND chat_id = ? AND rule = ?",
                (family_id, chat_id, rule),
            ).fetchone()
        if row is None or not row["ts"]:
            return None
        try:
            return datetime.fromisoformat(row["ts"])
        except ValueError:
            return None

    def find_last_wet_diaper(self, family_id: int, baby: str) -> StoredEvent | None:
        """Most recent diaper indicating urine (``wet`` or ``both``)."""
        row = self._conn.execute(
            "SELECT * FROM events WHERE family_id = ? AND baby = ? AND type = 'diaper' "
            "AND diaper IN ('wet', 'both') ORDER BY ts DESC, id DESC LIMIT 1",
            (family_id, baby),
        ).fetchone()
        return _row_to_event(row) if row else None

    def get_last_chat_activity(self, family_id: int, chat_id: int) -> datetime | None:
        """Most recent activity timestamp seen for ``(family_id, chat_id)``.

        Combines ``working_memory.ts`` (any caregiver message routed through
        the pipeline) and ``events.ts`` (logged events). The proactive
        scheduler uses this to decide whether silence has lasted long
        enough to fire a slot.
        """
        row = self._conn.execute(
            "SELECT MAX(ts) AS ts FROM working_memory WHERE family_id = ? AND chat_id = ?",
            (family_id, chat_id),
        ).fetchone()
        latest: datetime | None = None
        if row is not None and row["ts"]:
            try:
                latest = datetime.fromisoformat(row["ts"])
            except ValueError:
                latest = None
        # `events` are baby-scoped; we keep the chat-level activity check
        # to working_memory which is keyed by chat_id directly.
        return latest

    # --- internals --------------------------------------------------------

    def _fetch_event(self, family_id: int, event_id: int) -> StoredEvent:
        row = self._conn.execute(
            "SELECT * FROM events WHERE id = ? AND family_id = ?", (event_id, family_id)
        ).fetchone()
        if row is None:
            raise LookupError(f"event {event_id} not found")
        return _row_to_event(row)


# The plan (§8.1/§15) names the SQLite implementation of the StorageBackend
# protocol ``SqliteBackend``. It is exactly today's ``Database`` — kept under
# both names so existing imports keep working while the seam reads as intended.
SqliteBackend = Database


def _row_to_profile(row: sqlite3.Row) -> BabyProfile:
    def _parse_dt(v: object) -> datetime | None:
        if not isinstance(v, str) or not v:
            return None
        try:
            return datetime.fromisoformat(v)
        except ValueError:
            return None

    keys = row.keys()
    setup_at = _parse_dt(row["setup_complete_at"]) if "setup_complete_at" in keys else None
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
        setup_complete_at=setup_at,
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
    )


def _row_to_family(row: sqlite3.Row) -> Family:
    return Family(
        id=row["id"],
        name=row["name"],
        telegram_group_id=row["telegram_group_id"],
        enrollment_open=bool(row["enrollment_open"]),
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
    )


def _row_to_caregiver(row: sqlite3.Row) -> Caregiver:
    return Caregiver(
        id=row["id"],
        family_id=row["family_id"],
        telegram_user_id=row["telegram_user_id"],
        display_name=row["display_name"],
        role=row["role"],
        enrolled_at=datetime.fromisoformat(row["enrolled_at"]),
        status=row["status"],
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
