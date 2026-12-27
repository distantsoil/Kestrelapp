"""Alembic environment. No __file__ arithmetic (SPEC-INTERFACES.md 1.4): script_location and the
sync sqlite:// URL are supplied programmatically by kestrel.db.migrate. target_metadata comes from
importing the models so every table is registered on Base.metadata."""

from __future__ import annotations

from alembic import context
from sqlalchemy import engine_from_config, event, pool

import kestrel.db.models  # noqa: F401  (registers all tables on Base.metadata)
from kestrel.db.base import Base
from kestrel.db.engine import _apply_pragmas

config = context.config
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        render_as_batch=True,  # SQLite needs batch mode for ALTER
    )
    with context.begin_transaction():
        context.run_migrations()


def _driver_leaves_transactions_alone(dbapi_conn, _record) -> None:
    """Each migration and its version stamp are one transaction (D-DB-39601). Left alone, the
    sqlite3 driver opens a transaction only before INSERT, UPDATE and DELETE, so a CREATE or ALTER
    was saved the moment it ran and the stamp was a separate write: a kill between the two left
    a column added under the old revision, and every later start failed on "duplicate column".
    With the driver's own handling off, _begin opens the transaction and SQLite rolls schema
    changes back with the rest. Runs after _apply_pragmas, so foreign keys are already on:
    PRAGMA foreign_keys has no effect inside a transaction, and no migration sets it."""
    dbapi_conn.isolation_level = None


def _work_to_do(connection) -> bool:
    """Whether this run has a migration to apply: the database is not at the revision asked for."""
    from alembic.migration import MigrationContext

    asked = context.get_revision_argument()
    asked = set(asked) if isinstance(asked, tuple) else {asked} - {None}
    return set(MigrationContext.configure(connection).get_current_heads()) != asked


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    # Set WAL/busy_timeout at CONNECT time (pre-transaction). Running these as statements on an
    # open connection begins an implicit transaction that breaks Alembic's version stamping.
    event.listen(connectable, "connect", _apply_pragmas)
    event.listen(connectable, "connect", _driver_leaves_transactions_alone)
    locks = {"write": False}

    def _begin(conn) -> None:
        # IMMEDIATE takes the write lock here, where the connection's busy timeout applies: an
        # upgrade that starts while another Kestrel process writes waits for it. A plain BEGIN
        # fails at once when it later turns from reading to writing (D-DB-39604).
        conn.exec_driver_sql("BEGIN IMMEDIATE" if locks["write"] else "BEGIN")

    event.listen(connectable, "begin", _begin)
    with connectable.connect() as connection:
        # A start with nothing to apply only reads, so it never waits on a busy database
        # (D-DB-39607). With work to do, Alembic reads the revision again inside the write lock:
        # a second start that waited here finds the work done and applies nothing.
        locks["write"] = _work_to_do(connection)
        connection.rollback()
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
