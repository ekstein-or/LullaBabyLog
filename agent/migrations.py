"""Forward-only SQLite schema migrations.

A tiny, dependency-free migration runner for the self-host SQLite backend. It
replaces the old literal ``_SCHEMA`` string plus the ad-hoc
``_migrate_add_column`` in :mod:`agent.db`.

Design (see ``docs/plans/MULTI_TENANT_PLAN.md`` §9):

- **Forward-only.** There are no downgrades. SQLite's limited ``ALTER`` makes a
  faithful downgrade a footgun on a user's only data file; recover instead by
  restoring a copy of the DB file taken before the migration ran.
- **Applied exactly once.** Each migration is recorded in
  ``schema_migrations``; the runner skips any version already present.
- **Transactional.** Every migration runs inside a single ``BEGIN``/``COMMIT``;
  a failure rolls the whole migration back and re-raises, so a partially
  applied migration can never be recorded.

A migration that needs the SQLite *table-rebuild dance* (create-new, copy,
drop-old, rename — the only way to add a ``NOT NULL`` column or change a
primary key) sets :attr:`Migration.foreign_keys_off`. ``PRAGMA foreign_keys``
cannot change inside a transaction, so the runner toggles it off *before*
``BEGIN`` and back on *after* ``COMMIT``, running ``PRAGMA foreign_key_check``
to confirm referential integrity before declaring success — exactly the
procedure SQLite documents for table rebuilds.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MigrationContext:
    """Operator-supplied data a migration may need that isn't in the DB.

    The backfill migration (§18 Phase 1) must stamp the pre-existing,
    un-scoped rows with a ``family_id``. *Which* family those rows belong to is
    not derivable from the database alone for a legacy install — it is the
    operator's single configured group (``TELEGRAM_GROUP_ID`` / ``TZ`` from
    ``.env``). This carries that side-channel. ``now_iso`` is populated by the
    runner's caller (:meth:`agent.db.Database.init_schema`) from the injected
    clock so migrations never read the host wall-clock directly.
    """

    now_iso: str
    default_group_id: int | None = None
    default_tz: str = "UTC"
    family_name: str | None = None


# A migration mutates the connection in place. It must not commit — the runner
# owns the surrounding transaction.
MigrationFn = Callable[[sqlite3.Connection, MigrationContext], None]


@dataclass(frozen=True)
class Migration:
    """One forward-only schema step, applied at most once."""

    version: int
    name: str
    apply: MigrationFn
    # Table-rebuild migrations need foreign keys disabled for the drop/rename;
    # the runner toggles the pragma outside the transaction (it is a no-op
    # inside one) and runs foreign_key_check before committing.
    foreign_keys_off: bool = False


def exec_script(conn: sqlite3.Connection, script: str) -> None:
    """Run a multi-statement DDL/DML ``script`` *inside the current transaction*.

    Unlike :meth:`sqlite3.Connection.executescript`, this does NOT issue an
    implicit ``COMMIT`` first — so it is safe to call between the runner's
    ``BEGIN`` and ``COMMIT``. The script is a module-private literal; splitting
    on ``;`` is safe because no statement embeds a semicolon.
    """
    for statement in script.split(";"):
        stripped = statement.strip()
        if stripped:
            conn.execute(stripped)


def add_column_if_missing(conn: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    """Idempotently add ``column`` to ``table``.

    SQLite has no ``ADD COLUMN IF NOT EXISTS``; we check ``PRAGMA table_info``
    first. ``table``/``column``/``decl`` are migration-private literals from
    this module, never caller or model input — the S608/B608 interpolation
    warnings are false positives here.
    """
    cur = conn.execute(f"PRAGMA table_info({table})")  # nosec B608
    existing = {row["name"] for row in cur.fetchall()}
    if column in existing:
        return
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")  # nosec B608


def _ensure_migrations_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        "  version    INTEGER PRIMARY KEY,"
        "  name       TEXT    NOT NULL,"
        "  applied_at TEXT    NOT NULL"
        ")"
    )


def current_version(conn: sqlite3.Connection) -> int:
    """Highest applied migration version, or ``0`` on a virgin database."""
    _ensure_migrations_table(conn)
    row = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
    return int(row["v"]) if row is not None and row["v"] is not None else 0


def run_migrations(
    conn: sqlite3.Connection,
    context: MigrationContext,
    *,
    migrations: Sequence[Migration] | None = None,
) -> list[int]:
    """Apply every migration whose version exceeds the recorded one, in order.

    Returns the versions applied this call (empty when already up to date).
    Each migration runs in its own transaction; a raising migration rolls back
    and is *not* recorded, so re-running resumes from the last good version.
    """
    pending = sorted(migrations if migrations is not None else MIGRATIONS, key=lambda m: m.version)
    applied: list[int] = []
    current = current_version(conn)
    for migration in pending:
        if migration.version <= current:
            continue
        _apply_one(conn, migration, context)
        applied.append(migration.version)
        logger.info("applied migration %04d %s", migration.version, migration.name)
    return applied


def _apply_one(conn: sqlite3.Connection, migration: Migration, context: MigrationContext) -> None:
    # PRAGMA foreign_keys is a no-op inside a transaction, so toggle it here,
    # around the BEGIN/COMMIT, for table-rebuild migrations.
    if migration.foreign_keys_off:
        conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN")
        try:
            migration.apply(conn, context)
            if migration.foreign_keys_off:
                violations = conn.execute("PRAGMA foreign_key_check").fetchall()
                if violations:
                    raise RuntimeError(
                        f"migration {migration.version:04d} left "
                        f"{len(violations)} foreign-key violation(s)"
                    )
            conn.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                (migration.version, migration.name, context.now_iso),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        if migration.foreign_keys_off:
            conn.execute("PRAGMA foreign_keys=ON")


# ---------------------------------------------------------------------------
# 0001 — faithful capture of the pre-multi-tenant schema.
#
# Byte-for-byte the schema the old ``Database.init_schema`` produced: the
# literal ``_SCHEMA`` plus the idempotent ``setup_complete_at`` add-column. On
# an already-deployed database (tables present, no ``schema_migrations`` row)
# this is a no-op — every statement is ``CREATE ... IF NOT EXISTS`` and the
# column check short-circuits — and the runner simply records version 1.
# ---------------------------------------------------------------------------

_SCHEMA_0001 = """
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
    setup_complete_at       TEXT,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS onboarding_state (
    chat_id           INTEGER NOT NULL,
    baby_key          TEXT    NOT NULL,
    step              TEXT    NOT NULL,
    pending_name      TEXT,
    pending_gender    TEXT,
    pending_dob       TEXT,
    pending_weight_g  REAL,
    pending_height_cm REAL,
    pending_baby_key  TEXT,
    updated_at        TEXT    NOT NULL,
    PRIMARY KEY (chat_id, baby_key)
);

CREATE TABLE IF NOT EXISTS proactive_state (
    chat_id   INTEGER NOT NULL,
    slot      TEXT    NOT NULL,
    sent_at   TEXT    NOT NULL,
    PRIMARY KEY (chat_id, slot)
);

CREATE TABLE IF NOT EXISTS nudge_log (
    chat_id INTEGER NOT NULL,
    rule    TEXT    NOT NULL,
    sent_at TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_nudge_chat_ts ON nudge_log(chat_id, sent_at);

CREATE TABLE IF NOT EXISTS family (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    name              TEXT,
    telegram_group_id INTEGER NOT NULL UNIQUE,
    enrollment_open   INTEGER NOT NULL DEFAULT 1,
    created_at        TEXT    NOT NULL,
    updated_at        TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS caregivers (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    family_id        INTEGER NOT NULL REFERENCES family(id),
    telegram_user_id INTEGER NOT NULL,
    display_name     TEXT    NOT NULL,
    role             TEXT,
    enrolled_at      TEXT    NOT NULL,
    status           TEXT    NOT NULL DEFAULT 'active',
    UNIQUE (family_id, telegram_user_id)
);

CREATE INDEX IF NOT EXISTS idx_caregivers_lookup
    ON caregivers(family_id, telegram_user_id);

CREATE TABLE IF NOT EXISTS enrollment_state (
    chat_id      INTEGER NOT NULL,
    user_id      INTEGER NOT NULL,
    step         TEXT    NOT NULL,
    pending_text TEXT,
    updated_at   TEXT    NOT NULL,
    PRIMARY KEY (chat_id, user_id)
);
"""


def _migration_0001_initial(conn: sqlite3.Connection, context: MigrationContext) -> None:
    exec_script(conn, _SCHEMA_0001)
    # Older deployments predate setup_complete_at; the executescript above only
    # creates the table when absent, so add the column for an existing one.
    add_column_if_missing(conn, "baby_profiles", "setup_complete_at", "TEXT")


# ---------------------------------------------------------------------------
# 0002 — multi-tenant family_id on the six data tables (+ backfill).
#
# SQLite cannot add a NOT NULL foreign-key column to a populated table in one
# ALTER, and two tables need their primary key widened, so each table is
# rebuilt: create the new shape, INSERT … SELECT stamping a constant family_id,
# drop the old, rename. The whole migration runs with foreign_keys briefly OFF
# (set by the runner) and is verified by row counts + PRAGMA foreign_key_check.
#
# The stamped family_id is the operator's single existing family — resolved
# from the `family` table when there is exactly one row, else materialised from
# the configured group (MigrationContext.default_group_id). A legacy install
# that has care data but no resolvable family is a hard error, not a silent
# orphaning.
# ---------------------------------------------------------------------------

# The six per-tenant data tables, in dependency-safe rebuild order.
DATA_TABLES: tuple[str, ...] = (
    "events",
    "working_memory",
    "baby_profiles",
    "onboarding_state",
    "proactive_state",
    "nudge_log",
)


@dataclass(frozen=True)
class _TableRebuild:
    """One table's rebuild spec for migration 0002. All identifiers literal."""

    table: str
    new_ddl: str  # creates ``{table}__new``
    insert_cols: tuple[str, ...]  # columns of the new table, in order
    select_cols: tuple[str, ...]  # SELECT expressions from the old table ("?" = family_id)
    indexes: tuple[str, ...] = ()


_REBUILDS: tuple[_TableRebuild, ...] = (
    _TableRebuild(
        table="events",
        new_ddl=(
            "CREATE TABLE events__new ("
            "  id          INTEGER PRIMARY KEY AUTOINCREMENT,"
            "  family_id   INTEGER NOT NULL REFERENCES family(id),"
            "  baby        TEXT NOT NULL,"
            "  ts          TEXT NOT NULL,"
            "  logged_by   TEXT NOT NULL,"
            "  type        TEXT NOT NULL,"
            "  amount_ml   REAL,"
            "  food        TEXT,"
            "  diaper      TEXT,"
            "  weight_g    REAL,"
            "  note        TEXT,"
            "  created_at  TEXT NOT NULL"
            ")"
        ),
        insert_cols=(
            "id",
            "family_id",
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
        ),
        select_cols=(
            "id",
            "?",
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
        ),
        indexes=(
            "CREATE INDEX idx_events_fam_baby_ts      ON events(family_id, baby, ts)",
            "CREATE INDEX idx_events_fam_baby_type_ts ON events(family_id, baby, type, ts)",
        ),
    ),
    _TableRebuild(
        table="working_memory",
        new_ddl=(
            "CREATE TABLE working_memory__new ("
            "  family_id INTEGER NOT NULL REFERENCES family(id),"
            "  chat_id   INTEGER NOT NULL,"
            "  role      TEXT NOT NULL,"
            "  content   TEXT NOT NULL,"
            "  ts        TEXT NOT NULL"
            ")"
        ),
        insert_cols=("family_id", "chat_id", "role", "content", "ts"),
        select_cols=("?", "chat_id", "role", "content", "ts"),
        indexes=("CREATE INDEX idx_memory_fam_chat_ts ON working_memory(family_id, chat_id, ts)",),
    ),
    _TableRebuild(
        table="baby_profiles",
        new_ddl=(
            "CREATE TABLE baby_profiles__new ("
            "  id                      INTEGER PRIMARY KEY AUTOINCREMENT,"
            "  family_id               INTEGER NOT NULL REFERENCES family(id),"
            "  baby_key                TEXT NOT NULL,"
            "  consented_name          TEXT,"
            "  name_consented_at       TEXT,"
            "  name_offer_declined_at  TEXT,"
            "  gender                  TEXT,"
            "  dob                     TEXT,"
            "  weight_g                REAL,"
            "  height_cm               REAL,"
            "  optional_fields_offered_at TEXT,"
            "  setup_complete_at       TEXT,"
            "  created_at              TEXT NOT NULL,"
            "  updated_at              TEXT NOT NULL,"
            "  UNIQUE (family_id, baby_key)"
            ")"
        ),
        insert_cols=(
            "id",
            "family_id",
            "baby_key",
            "consented_name",
            "name_consented_at",
            "name_offer_declined_at",
            "gender",
            "dob",
            "weight_g",
            "height_cm",
            "optional_fields_offered_at",
            "setup_complete_at",
            "created_at",
            "updated_at",
        ),
        select_cols=(
            "id",
            "?",
            "baby_key",
            "consented_name",
            "name_consented_at",
            "name_offer_declined_at",
            "gender",
            "dob",
            "weight_g",
            "height_cm",
            "optional_fields_offered_at",
            "setup_complete_at",
            "created_at",
            "updated_at",
        ),
    ),
    _TableRebuild(
        table="onboarding_state",
        new_ddl=(
            "CREATE TABLE onboarding_state__new ("
            "  family_id         INTEGER NOT NULL REFERENCES family(id),"
            "  chat_id           INTEGER NOT NULL,"
            "  baby_key          TEXT    NOT NULL,"
            "  step              TEXT    NOT NULL,"
            "  pending_name      TEXT,"
            "  pending_gender    TEXT,"
            "  pending_dob       TEXT,"
            "  pending_weight_g  REAL,"
            "  pending_height_cm REAL,"
            "  pending_baby_key  TEXT,"
            "  updated_at        TEXT    NOT NULL,"
            "  PRIMARY KEY (family_id, chat_id, baby_key)"
            ")"
        ),
        insert_cols=(
            "family_id",
            "chat_id",
            "baby_key",
            "step",
            "pending_name",
            "pending_gender",
            "pending_dob",
            "pending_weight_g",
            "pending_height_cm",
            "pending_baby_key",
            "updated_at",
        ),
        select_cols=(
            "?",
            "chat_id",
            "baby_key",
            "step",
            "pending_name",
            "pending_gender",
            "pending_dob",
            "pending_weight_g",
            "pending_height_cm",
            "pending_baby_key",
            "updated_at",
        ),
    ),
    _TableRebuild(
        table="proactive_state",
        new_ddl=(
            "CREATE TABLE proactive_state__new ("
            "  family_id INTEGER NOT NULL REFERENCES family(id),"
            "  chat_id   INTEGER NOT NULL,"
            "  slot      TEXT    NOT NULL,"
            "  sent_at   TEXT    NOT NULL,"
            "  PRIMARY KEY (family_id, chat_id, slot)"
            ")"
        ),
        insert_cols=("family_id", "chat_id", "slot", "sent_at"),
        select_cols=("?", "chat_id", "slot", "sent_at"),
    ),
    _TableRebuild(
        table="nudge_log",
        new_ddl=(
            "CREATE TABLE nudge_log__new ("
            "  family_id INTEGER NOT NULL REFERENCES family(id),"
            "  chat_id   INTEGER NOT NULL,"
            "  rule      TEXT    NOT NULL,"
            "  sent_at   TEXT    NOT NULL"
            ")"
        ),
        insert_cols=("family_id", "chat_id", "rule", "sent_at"),
        select_cols=("?", "chat_id", "rule", "sent_at"),
        indexes=("CREATE INDEX idx_nudge_fam_chat_ts ON nudge_log(family_id, chat_id, sent_at)",),
    ),
)


def _count_rows(conn: sqlite3.Connection, table: str) -> int:
    # `table` is a literal from DATA_TABLES, never caller input.
    row = conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()  # noqa: S608  # nosec B608
    return int(row["c"]) if row is not None else 0


def _any_data_rows(conn: sqlite3.Connection) -> bool:
    return any(_count_rows(conn, t) > 0 for t in DATA_TABLES)


def _existing_family_id_for_group(conn: sqlite3.Connection, group_id: int) -> int | None:
    row = conn.execute("SELECT id FROM family WHERE telegram_group_id = ?", (group_id,)).fetchone()
    return int(row["id"]) if row is not None else None


def _resolve_backfill_family_id(
    conn: sqlite3.Connection, context: MigrationContext, *, create: bool
) -> int | None:
    """The family_id to stamp onto legacy rows, or ``None`` if undecidable.

    Exactly one ``family`` row → that family. Otherwise fall back to the
    configured ``default_group_id`` (materialising the row when ``create`` is
    set). Returns ``None`` when nothing identifies the tenant — the caller
    treats that as an error only if data actually exists.
    """
    rows = conn.execute("SELECT id FROM family ORDER BY id").fetchall()
    if len(rows) == 1:
        return int(rows[0]["id"])
    if context.default_group_id is None:
        return None
    existing = _existing_family_id_for_group(conn, context.default_group_id)
    if existing is not None:
        return existing
    if not create:
        return None
    cur = conn.execute(
        "INSERT INTO family (name, telegram_group_id, enrollment_open, created_at, updated_at) "
        "VALUES (?, ?, 1, ?, ?)",
        (context.family_name, context.default_group_id, context.now_iso, context.now_iso),
    )
    return int(cur.lastrowid) if cur.lastrowid is not None else None


@dataclass(frozen=True)
class BackfillReport:
    """Read-only preview of what migration 0002 would do (the dry-run path)."""

    already_applied: bool
    data_rows_present: bool
    stamp_family_id: int | None
    will_create_family: bool
    row_counts: dict[str, int]


def backfill_report(conn: sqlite3.Connection, context: MigrationContext) -> BackfillReport:
    """Describe the backfill without mutating anything (dry run).

    Safe to call on any database. Reports the family that would be stamped,
    whether a family row would be created, and per-table row counts — so an
    operator can sanity-check before running the migration for real.
    """
    events_cols = {r["name"] for r in conn.execute("PRAGMA table_info(events)").fetchall()}
    already = "family_id" in events_cols
    counts = {t: _count_rows(conn, t) for t in DATA_TABLES}
    data_present = any(c > 0 for c in counts.values())
    stamp = _resolve_backfill_family_id(conn, context, create=False)
    will_create = (
        stamp is None
        and context.default_group_id is not None
        and _existing_family_id_for_group(conn, context.default_group_id) is None
        and len(conn.execute("SELECT id FROM family").fetchall()) != 1
    )
    return BackfillReport(
        already_applied=already,
        data_rows_present=data_present,
        stamp_family_id=stamp,
        will_create_family=will_create,
        row_counts=counts,
    )


def _rebuild_table(conn: sqlite3.Connection, spec: _TableRebuild, stamp_id: int | None) -> None:
    conn.execute(spec.new_ddl)
    insert_sql = (
        f"INSERT INTO {spec.table}__new ({', '.join(spec.insert_cols)}) "  # noqa: S608  # nosec B608
        f"SELECT {', '.join(spec.select_cols)} FROM {spec.table}"
    )
    conn.execute(insert_sql, (stamp_id,))
    conn.execute(f"DROP TABLE {spec.table}")  # nosec B608
    conn.execute(f"ALTER TABLE {spec.table}__new RENAME TO {spec.table}")  # nosec B608
    for index_sql in spec.indexes:
        conn.execute(index_sql)


def _migration_0002_family_id(conn: sqlite3.Connection, context: MigrationContext) -> None:
    events_cols = {r["name"] for r in conn.execute("PRAGMA table_info(events)").fetchall()}
    if "family_id" in events_cols:
        # Already migrated (defensive — the runner won't normally re-invoke).
        return
    before = {t: _count_rows(conn, t) for t in DATA_TABLES}
    data_exists = any(c > 0 for c in before.values())
    stamp_id = _resolve_backfill_family_id(conn, context, create=True)
    if data_exists and stamp_id is None:
        raise RuntimeError(
            "backfill: existing care data but no family to assign it to — "
            "configure the family's Telegram group before migrating"
        )
    for spec in _REBUILDS:
        _rebuild_table(conn, spec, stamp_id)
    for table in DATA_TABLES:
        after = _count_rows(conn, table)
        if after != before[table]:
            raise RuntimeError(
                f"backfill row-count mismatch for {table}: {before[table]} before, {after} after"
            )


MIGRATIONS: list[Migration] = [
    Migration(version=1, name="initial_schema", apply=_migration_0001_initial),
    Migration(
        version=2,
        name="family_id_multi_tenant",
        apply=_migration_0002_family_id,
        foreign_keys_off=True,
    ),
]


__all__ = [
    "DATA_TABLES",
    "MIGRATIONS",
    "BackfillReport",
    "Migration",
    "MigrationContext",
    "add_column_if_missing",
    "backfill_report",
    "current_version",
    "exec_script",
    "run_migrations",
]
