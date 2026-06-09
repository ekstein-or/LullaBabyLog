"""Tests for the forward-only SQLite migration runner."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from agent.clock import FrozenClock
from agent.db import Database
from agent.migrations import (
    DATA_TABLES,
    MIGRATIONS,
    Migration,
    MigrationContext,
    backfill_report,
    current_version,
    run_migrations,
)

_INITIAL_ONLY = [MIGRATIONS[0]]
GROUP_ID = -100123456789

TZ = ZoneInfo("Asia/Jerusalem")
NOW = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)


def _conn(tmp_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "m.db", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _ctx() -> MigrationContext:
    return MigrationContext(now_iso=NOW.isoformat())


def _tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {r["name"] for r in rows}


def test_virgin_db_has_version_zero(tmp_path: Path) -> None:
    conn = _conn(tmp_path)
    assert current_version(conn) == 0


def test_run_migrations_applies_all_and_records_versions(tmp_path: Path) -> None:
    conn = _conn(tmp_path)
    applied = run_migrations(conn, _ctx())
    assert applied == [m.version for m in MIGRATIONS]
    assert current_version(conn) == max(m.version for m in MIGRATIONS)


def test_initial_migration_creates_expected_tables(tmp_path: Path) -> None:
    conn = _conn(tmp_path)
    run_migrations(conn, _ctx(), migrations=[MIGRATIONS[0]])
    tables = _tables(conn)
    for expected in (
        "events",
        "working_memory",
        "baby_profiles",
        "onboarding_state",
        "proactive_state",
        "nudge_log",
        "family",
        "caregivers",
        "enrollment_state",
        "schema_migrations",
    ):
        assert expected in tables, f"missing table {expected}"


def test_baby_profiles_has_setup_complete_at(tmp_path: Path) -> None:
    conn = _conn(tmp_path)
    run_migrations(conn, _ctx(), migrations=[MIGRATIONS[0]])
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(baby_profiles)").fetchall()}
    assert "setup_complete_at" in cols


def test_migrations_are_idempotent(tmp_path: Path) -> None:
    conn = _conn(tmp_path)
    first = run_migrations(conn, _ctx())
    second = run_migrations(conn, _ctx())
    assert first  # something applied the first time
    assert second == []  # nothing left to do
    count = conn.execute("SELECT COUNT(*) AS c FROM schema_migrations").fetchone()["c"]
    assert count == len(MIGRATIONS)


def test_already_deployed_db_records_initial_as_noop(tmp_path: Path) -> None:
    """A pre-migration DB (tables present, no schema_migrations) records v1 cleanly."""
    conn = _conn(tmp_path)
    # Simulate the old init_schema: create events the legacy way, no version row.
    conn.execute(
        "CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, baby TEXT NOT NULL, "
        "ts TEXT NOT NULL, logged_by TEXT NOT NULL, type TEXT NOT NULL, amount_ml REAL, "
        "food TEXT, diaper TEXT, weight_g REAL, note TEXT, created_at TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO events (baby, ts, logged_by, type, created_at) VALUES "
        "('baby', ?, 'Mom', 'feed', ?)",
        (NOW.isoformat(), NOW.isoformat()),
    )
    applied = run_migrations(conn, _ctx(), migrations=[MIGRATIONS[0]])
    assert applied == [1]
    # The pre-existing row survived the no-op create-if-not-exists.
    assert conn.execute("SELECT COUNT(*) AS c FROM events").fetchone()["c"] == 1


def test_failed_migration_rolls_back_and_is_not_recorded(tmp_path: Path) -> None:
    conn = _conn(tmp_path)
    run_migrations(conn, _ctx(), migrations=[MIGRATIONS[0]])

    def _boom(c: sqlite3.Connection, ctx: MigrationContext) -> None:
        c.execute("CREATE TABLE should_not_survive (x INTEGER)")
        raise RuntimeError("boom")

    bad = Migration(version=999, name="boom", apply=_boom)
    with pytest.raises(RuntimeError, match="boom"):
        run_migrations(conn, _ctx(), migrations=[bad])
    assert "should_not_survive" not in _tables(conn)
    assert current_version(conn) == 1


def test_database_init_schema_uses_runner(tmp_path: Path) -> None:
    db = Database(tmp_path / "x.db", FrozenClock(NOW))
    db.init_schema()
    assert current_version(db._conn) == max(m.version for m in MIGRATIONS)


# --- migration 0002: family_id backfill ------------------------------------


def _seed_legacy_family(conn: sqlite3.Connection, group_id: int = GROUP_ID) -> int:
    cur = conn.execute(
        "INSERT INTO family (name, telegram_group_id, enrollment_open, created_at, updated_at) "
        "VALUES (?, ?, 1, ?, ?)",
        ("Test", group_id, NOW.isoformat(), NOW.isoformat()),
    )
    assert cur.lastrowid is not None
    return cur.lastrowid


def _seed_legacy_data(conn: sqlite3.Connection) -> None:
    """Insert rows in the pre-0002 shape (no family_id) across the data tables."""
    conn.execute(
        "INSERT INTO events (baby, ts, logged_by, type, amount_ml, created_at) "
        "VALUES ('baby', ?, 'Mom', 'feed', 120, ?)",
        (NOW.isoformat(), NOW.isoformat()),
    )
    conn.execute(
        "INSERT INTO events (baby, ts, logged_by, type, created_at) "
        "VALUES ('baby', ?, 'Dad', 'diaper', ?)",
        (NOW.isoformat(), NOW.isoformat()),
    )
    conn.execute(
        "INSERT INTO working_memory (chat_id, role, content, ts) VALUES (?, 'user', 'hi', ?)",
        (GROUP_ID, NOW.isoformat()),
    )
    conn.execute(
        "INSERT INTO baby_profiles (baby_key, created_at, updated_at) VALUES ('baby', ?, ?)",
        (NOW.isoformat(), NOW.isoformat()),
    )
    conn.execute(
        "INSERT INTO onboarding_state (chat_id, baby_key, step, updated_at) "
        "VALUES (?, 'baby', 'name', ?)",
        (GROUP_ID, NOW.isoformat()),
    )
    conn.execute(
        "INSERT INTO proactive_state (chat_id, slot, sent_at) VALUES (?, 'morning', ?)",
        (GROUP_ID, NOW.isoformat()),
    )
    conn.execute(
        "INSERT INTO nudge_log (chat_id, rule, sent_at) VALUES (?, 'hydration', ?)",
        (GROUP_ID, NOW.isoformat()),
    )


def test_backfill_stamps_single_existing_family(tmp_path: Path) -> None:
    conn = _conn(tmp_path)
    run_migrations(conn, _ctx(), migrations=_INITIAL_ONLY)
    fid = _seed_legacy_family(conn)
    _seed_legacy_data(conn)
    before = {
        t: conn.execute(f"SELECT COUNT(*) AS c FROM {t}").fetchone()["c"] for t in DATA_TABLES
    }

    run_migrations(conn, _ctx(), migrations=[MIGRATIONS[1]])

    for table in DATA_TABLES:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        assert "family_id" in cols, f"{table} missing family_id"
        after = conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()["c"]
        assert after == before[table], f"{table} row count changed"
        distinct = conn.execute(f"SELECT DISTINCT family_id FROM {table}").fetchall()
        for row in distinct:
            assert row["family_id"] == fid


def test_backfill_materialises_family_from_group_when_none_exists(tmp_path: Path) -> None:
    conn = _conn(tmp_path)
    run_migrations(conn, _ctx(), migrations=_INITIAL_ONLY)
    _seed_legacy_data(conn)  # data but NO family row
    ctx = MigrationContext(now_iso=NOW.isoformat(), default_group_id=GROUP_ID, family_name="Fam")

    run_migrations(conn, ctx, migrations=[MIGRATIONS[1]])

    fam = conn.execute("SELECT id FROM family WHERE telegram_group_id = ?", (GROUP_ID,)).fetchone()
    assert fam is not None
    stamped = conn.execute("SELECT DISTINCT family_id FROM events").fetchall()
    assert [r["family_id"] for r in stamped] == [fam["id"]]


def test_backfill_data_without_resolvable_family_raises(tmp_path: Path) -> None:
    conn = _conn(tmp_path)
    run_migrations(conn, _ctx(), migrations=_INITIAL_ONLY)
    _seed_legacy_data(conn)  # data, no family, no default group
    with pytest.raises(RuntimeError, match="no family to assign"):
        run_migrations(conn, _ctx(), migrations=[MIGRATIONS[1]])
    # Rolled back: events still in the legacy (no family_id) shape.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(events)").fetchall()}
    assert "family_id" not in cols


def test_backfill_empty_db_adds_columns_without_family(tmp_path: Path) -> None:
    conn = _conn(tmp_path)
    run_migrations(conn, _ctx())  # full run on empty DB, no group configured
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(events)").fetchall()}
    assert "family_id" in cols
    assert conn.execute("SELECT COUNT(*) AS c FROM family").fetchone()["c"] == 0


def test_backfill_report_is_read_only(tmp_path: Path) -> None:
    conn = _conn(tmp_path)
    run_migrations(conn, _ctx(), migrations=_INITIAL_ONLY)
    fid = _seed_legacy_family(conn)
    _seed_legacy_data(conn)
    report = backfill_report(conn, _ctx())
    assert report.already_applied is False
    assert report.data_rows_present is True
    assert report.stamp_family_id == fid
    assert report.row_counts["events"] == 2
    # Read-only: events still un-migrated after the report.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(events)").fetchall()}
    assert "family_id" not in cols


def test_backfill_preserves_foreign_key_integrity(tmp_path: Path) -> None:
    conn = _conn(tmp_path)
    run_migrations(conn, _ctx(), migrations=_INITIAL_ONLY)
    _seed_legacy_family(conn)
    _seed_legacy_data(conn)
    run_migrations(conn, _ctx(), migrations=[MIGRATIONS[1]])
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
