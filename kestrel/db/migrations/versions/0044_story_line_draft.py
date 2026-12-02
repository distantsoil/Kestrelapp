"""story_line_draft: resume lines drafted from the person's stories, pending their approval (#242)

SPEC-MODULES 1.7, D-DOC-964. A drafted line lives here, never in doc_variant or a render's config,
so the preview, the PDF and every export cannot include one by construction. `status` is
`pending` (offered on the Tailor page), `approved` (Use this line: `variant_id` names the new
doc_variant holding exactly the approved text) or `refused` (Not this: never offered again for
that story). `cited` holds the cited story sentences as sent, `marks` the sentence check's
suggestion marks. A new table; downgrade drops it. Renumbered from 0043 to 0044 at the Wave 6
merge, on top of #204's 0043_install_history (D-DB-4).

Revision ID: 0044
Revises: 0043
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0044"
down_revision = "0043"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "story_line_draft",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("opportunity_id", sa.Integer(),
                  sa.ForeignKey("opportunity.id", ondelete="CASCADE"), nullable=False),
        sa.Column("doc_render_id", sa.Integer(),
                  sa.ForeignKey("doc_render.id", ondelete="SET NULL"), nullable=True),
        sa.Column("story_id", sa.Integer(),
                  sa.ForeignKey("story.id", ondelete="SET NULL"), nullable=True),
        sa.Column("story_title", sa.String(), nullable=True),
        sa.Column("doc_section_id", sa.Integer(),
                  sa.ForeignKey("doc_section.id", ondelete="SET NULL"), nullable=True),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("cited", sa.JSON(), nullable=True),
        sa.Column("marks", sa.JSON(), nullable=True),
        sa.Column("status", sa.String(), nullable=False, server_default="pending"),
        sa.Column("variant_id", sa.Integer(),
                  sa.ForeignKey("doc_variant.id", ondelete="SET NULL"), nullable=True),
        sa.Column("prompt_version", sa.String(), nullable=True),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.Column("updated_at", sa.String(), nullable=False),
    )
    op.create_index("ix_story_line_draft_opportunity_id", "story_line_draft", ["opportunity_id"])
    op.create_index("ix_story_line_draft_story_id", "story_line_draft", ["story_id"])


def downgrade() -> None:
    op.drop_index("ix_story_line_draft_story_id", table_name="story_line_draft")
    op.drop_index("ix_story_line_draft_opportunity_id", table_name="story_line_draft")
    op.drop_table("story_line_draft")
