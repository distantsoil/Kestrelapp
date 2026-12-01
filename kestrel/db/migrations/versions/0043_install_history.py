"""install_history: the install ID's history on this computer (#204 part 2, D-INST-33)

One row per event the About this install page lists: the ID made (stored when it is first
replaced, so the first row survives a new ID), a restore, a backup made, a new ID. Only
kestrel.services.install_history writes it. A restore never imports the backup's rows: it keeps
this computer's history and adds one row that describes the backup as the backup gives it
(D-INST-34). Columns that do not apply to a kind are NULL. Downgrade drops the table.

Revision ID: 0043
Revises: 0042
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0043"
down_revision = "0042"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "install_history",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("kind", sa.String, nullable=False),
        sa.Column("at", sa.String, nullable=False),
        sa.Column("version", sa.String, nullable=True),
        sa.Column("source", sa.String, nullable=True),
        sa.Column("other_short", sa.String, nullable=True),
        sa.Column("file_name", sa.String, nullable=True),
        sa.Column("backup_at", sa.String, nullable=True),
        sa.Column("backup_version", sa.String, nullable=True),
        sa.Column("settings_count", sa.Integer, nullable=True),
        sa.Column("documents_count", sa.Integer, nullable=True),
    )


def downgrade() -> None:
    op.drop_table("install_history")
