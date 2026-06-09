"""The tenant-scoped persistence seam.

Phase 1 of the multi-tenant plan (``docs/plans/MULTI_TENANT_PLAN.md`` §8.1,
§15) introduces a repository that is **constructed with a ``family_id``** so
that every query physically carries its tenant filter — a call site cannot
forget it, because the value lives on the repository instance, not in the
method signature.

- :class:`StorageBackend` is the protocol the persistence layer satisfies. Its
  tenant-scoped methods all take ``family_id`` as their first argument. Today
  the only implementation is :class:`agent.db.Database` (the SQLite backend);
  the Postgres backend joins it at the later Postgres phase, behind the same
  protocol.
- :class:`FamilyRepository` wraps a backend together with one ``family_id`` and
  exposes the *same* data methods **without** the ``family_id`` argument,
  injecting it on every call. Pipeline and tools hold a ``FamilyRepository``,
  never a raw backend, so cross-family reads/writes are impossible by
  construction.

Phase 1 keeps the persistence layer **synchronous** (stdlib ``sqlite3``, one
shared connection). No async conversion happens here; that is the Postgres
phase's concern.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from agent.models import BabyProfile, EventType, LogEventArgs, StoredEvent


class StorageBackend(Protocol):
    """Tenant-scoped persistence. Every data method takes ``family_id`` first.

    This is the dual-mode seam: :class:`agent.db.Database` (SQLite) satisfies it
    today; a Postgres backend satisfies it later. Admin/resolution methods
    (family lookup, caregiver enrolment) are intentionally *not* part of this
    protocol — they are cross-family and live on the concrete backend.
    """

    # --- events ---
    def insert_event(
        self, family_id: int, *, baby: str, logged_by: str, args: LogEventArgs
    ) -> StoredEvent: ...
    def update_event(
        self, family_id: int, event_id: int, fields: dict[str, Any]
    ) -> StoredEvent: ...
    def find_last_event(
        self, family_id: int, baby: str, type_: EventType | None
    ) -> StoredEvent | None: ...
    def find_dedupe_candidate(
        self, family_id: int, baby: str, type_: EventType, ts: datetime, window: timedelta
    ) -> StoredEvent | None: ...
    def find_last_wet_diaper(self, family_id: int, baby: str) -> StoredEvent | None: ...

    # --- queries ---
    def daily_summary(
        self, family_id: int, baby: str, day: date, tz: ZoneInfo
    ) -> list[StoredEvent]: ...
    def events_in_range(
        self, family_id: int, baby: str, start: datetime, end: datetime
    ) -> list[StoredEvent]: ...
    def feed_total_ml(self, family_id: int, baby: str, day: date, tz: ZoneInfo) -> float: ...
    def count_by_type(
        self, family_id: int, baby: str, day: date, type_: EventType, tz: ZoneInfo
    ) -> int: ...
    def time_since_last(self, family_id: int, baby: str, type_: EventType) -> timedelta | None: ...
    def recent_events(
        self, family_id: int, baby: str, type_: EventType, limit: int
    ) -> list[StoredEvent]: ...
    def count_wet_diapers(
        self, family_id: int, baby: str, start: datetime, end: datetime
    ) -> int: ...
    def count_diapers(self, family_id: int, baby: str, start: datetime, end: datetime) -> int: ...
    def sleep_duration(self, family_id: int, baby: str, day: date, tz: ZoneInfo) -> timedelta: ...

    # --- working memory ---
    def load_working_memory(
        self, family_id: int, chat_id: int, n_turns: int
    ) -> list[tuple[str, str]]: ...
    def append_working_memory(
        self, family_id: int, chat_id: int, role: str, content: str
    ) -> None: ...
    def trim_working_memory(self, family_id: int, chat_id: int, max_chars: int) -> None: ...
    def clear_pending_chat(self, family_id: int, chat_id: int) -> None: ...
    def get_last_chat_activity(self, family_id: int, chat_id: int) -> datetime | None: ...

    # --- baby profile ---
    def get_baby_profile(self, family_id: int, baby_key: str) -> BabyProfile: ...
    def upsert_baby_profile(
        self, family_id: int, baby_key: str, fields: dict[str, Any]
    ) -> BabyProfile: ...
    def list_baby_profiles(self, family_id: int) -> list[BabyProfile]: ...

    # --- onboarding state ---
    def get_onboarding_state(
        self, family_id: int, chat_id: int, baby_key: str
    ) -> dict[str, Any] | None: ...
    def upsert_onboarding_state(
        self,
        family_id: int,
        chat_id: int,
        baby_key: str,
        *,
        step: str,
        pending: dict[str, Any] | None = None,
    ) -> None: ...
    def clear_onboarding_state(self, family_id: int, chat_id: int, baby_key: str) -> None: ...

    # --- proactive state ---
    def get_proactive_sent_at(self, family_id: int, chat_id: int, slot: str) -> datetime | None: ...
    def mark_proactive_sent(
        self, family_id: int, chat_id: int, slot: str, when: datetime
    ) -> None: ...

    # --- nudge log ---
    def record_nudge(self, family_id: int, chat_id: int, rule: str, when: datetime) -> None: ...
    def count_nudges_since(self, family_id: int, chat_id: int, since: datetime) -> int: ...
    def last_nudge_at(
        self, family_id: int, chat_id: int, rule: str | None = None
    ) -> datetime | None: ...


class FamilyRepository:
    """A storage backend bound to exactly one ``family_id``.

    Mirrors the backend's tenant-scoped data methods, minus the ``family_id``
    argument, which it supplies from ``self._family_id`` on every call. Hold one
    of these per message (constructed once the chat is resolved to a family) and
    route *all* reads/writes through it — that is the Phase 1 isolation
    invariant.
    """

    __slots__ = ("_backend", "_family_id")

    def __init__(self, backend: StorageBackend, family_id: int) -> None:
        self._backend = backend
        self._family_id = family_id

    @property
    def family_id(self) -> int:
        return self._family_id

    # --- events ---
    def insert_event(self, *, baby: str, logged_by: str, args: LogEventArgs) -> StoredEvent:
        return self._backend.insert_event(
            self._family_id, baby=baby, logged_by=logged_by, args=args
        )

    def update_event(self, event_id: int, fields: dict[str, Any]) -> StoredEvent:
        return self._backend.update_event(self._family_id, event_id, fields)

    def find_last_event(self, baby: str, type_: EventType | None) -> StoredEvent | None:
        return self._backend.find_last_event(self._family_id, baby, type_)

    def find_dedupe_candidate(
        self, baby: str, type_: EventType, ts: datetime, window: timedelta
    ) -> StoredEvent | None:
        return self._backend.find_dedupe_candidate(self._family_id, baby, type_, ts, window)

    def find_last_wet_diaper(self, baby: str) -> StoredEvent | None:
        return self._backend.find_last_wet_diaper(self._family_id, baby)

    # --- queries ---
    def daily_summary(self, baby: str, day: date, tz: ZoneInfo) -> list[StoredEvent]:
        return self._backend.daily_summary(self._family_id, baby, day, tz)

    def events_in_range(self, baby: str, start: datetime, end: datetime) -> list[StoredEvent]:
        return self._backend.events_in_range(self._family_id, baby, start, end)

    def feed_total_ml(self, baby: str, day: date, tz: ZoneInfo) -> float:
        return self._backend.feed_total_ml(self._family_id, baby, day, tz)

    def count_by_type(self, baby: str, day: date, type_: EventType, tz: ZoneInfo) -> int:
        return self._backend.count_by_type(self._family_id, baby, day, type_, tz)

    def time_since_last(self, baby: str, type_: EventType) -> timedelta | None:
        return self._backend.time_since_last(self._family_id, baby, type_)

    def recent_events(self, baby: str, type_: EventType, limit: int) -> list[StoredEvent]:
        return self._backend.recent_events(self._family_id, baby, type_, limit)

    def count_wet_diapers(self, baby: str, start: datetime, end: datetime) -> int:
        return self._backend.count_wet_diapers(self._family_id, baby, start, end)

    def count_diapers(self, baby: str, start: datetime, end: datetime) -> int:
        return self._backend.count_diapers(self._family_id, baby, start, end)

    def sleep_duration(self, baby: str, day: date, tz: ZoneInfo) -> timedelta:
        return self._backend.sleep_duration(self._family_id, baby, day, tz)

    # --- working memory ---
    def load_working_memory(self, chat_id: int, n_turns: int) -> list[tuple[str, str]]:
        return self._backend.load_working_memory(self._family_id, chat_id, n_turns)

    def append_working_memory(self, chat_id: int, role: str, content: str) -> None:
        self._backend.append_working_memory(self._family_id, chat_id, role, content)

    def trim_working_memory(self, chat_id: int, max_chars: int) -> None:
        self._backend.trim_working_memory(self._family_id, chat_id, max_chars)

    def clear_pending_chat(self, chat_id: int) -> None:
        self._backend.clear_pending_chat(self._family_id, chat_id)

    def get_last_chat_activity(self, chat_id: int) -> datetime | None:
        return self._backend.get_last_chat_activity(self._family_id, chat_id)

    # --- baby profile ---
    def get_baby_profile(self, baby_key: str) -> BabyProfile:
        return self._backend.get_baby_profile(self._family_id, baby_key)

    def upsert_baby_profile(self, baby_key: str, fields: dict[str, Any]) -> BabyProfile:
        return self._backend.upsert_baby_profile(self._family_id, baby_key, fields)

    def list_baby_profiles(self) -> list[BabyProfile]:
        return self._backend.list_baby_profiles(self._family_id)

    # --- onboarding state ---
    def get_onboarding_state(self, chat_id: int, baby_key: str) -> dict[str, Any] | None:
        return self._backend.get_onboarding_state(self._family_id, chat_id, baby_key)

    def upsert_onboarding_state(
        self,
        chat_id: int,
        baby_key: str,
        *,
        step: str,
        pending: dict[str, Any] | None = None,
    ) -> None:
        self._backend.upsert_onboarding_state(
            self._family_id, chat_id, baby_key, step=step, pending=pending
        )

    def clear_onboarding_state(self, chat_id: int, baby_key: str) -> None:
        self._backend.clear_onboarding_state(self._family_id, chat_id, baby_key)

    # --- proactive state ---
    def get_proactive_sent_at(self, chat_id: int, slot: str) -> datetime | None:
        return self._backend.get_proactive_sent_at(self._family_id, chat_id, slot)

    def mark_proactive_sent(self, chat_id: int, slot: str, when: datetime) -> None:
        self._backend.mark_proactive_sent(self._family_id, chat_id, slot, when)

    # --- nudge log ---
    def record_nudge(self, chat_id: int, rule: str, when: datetime) -> None:
        self._backend.record_nudge(self._family_id, chat_id, rule, when)

    def count_nudges_since(self, chat_id: int, since: datetime) -> int:
        return self._backend.count_nudges_since(self._family_id, chat_id, since)

    def last_nudge_at(self, chat_id: int, rule: str | None = None) -> datetime | None:
        return self._backend.last_nudge_at(self._family_id, chat_id, rule)


__all__ = ["FamilyRepository", "StorageBackend"]
