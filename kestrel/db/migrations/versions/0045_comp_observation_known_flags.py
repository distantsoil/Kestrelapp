"""comp_observation.currency_known and interval_known: whether the observed pay's currency and
period were stated (D-SCORE-920)

The similar-roles numbers on the Role page and the comp corpus range pool only pay whose posting
stated its currency (owner, 2026-12-07: "only compare pay stated in dollars"), and a day rate only
when the posting stated the day, so each observation records both, as the posting's own
comp_currency_known (migration 0037) and comp_interval_known (migration 0040) do. Two nullable
boolean columns, plain ALTER TABLE.

Existing rows: a row takes its posting's comp_currency_known and comp_interval_known only while
that posting still holds exactly the observed pay (same minimum, maximum, currency and period).
Every other existing row stays NULL: no posting linked, the pay changed since (the record describes
newer pay), or a posting from before 0037 or 0040. NULL reads as not stated and is left out of
every pool that needs the flag. The record copied is the posting's record now: Kestrel kept no
history of it, so this cannot prove what the posting said when the observation was written (owner,
2026-12-07: "No, trust the postings current record"). A backup from before this revision is
migrated the same way when it is restored (services.backup._work_copy). Downgrade drops both
columns and keeps every row; upgrading again rebuilds only what this rule can, so a mark whose
posting changed its pay since is lost (owner: "Yes, accept it").

Also here, once: the stored pre_score of every kept role that carries a posted figure, as it is
now, under the setting `tier0_pay_share.pre_score` (a map of role id to value). Until this
upgrade Tier 0 added a pay soft signal (`comp_above_target`) on pay in any currency or period, and
after it Tier 0 does not, so a role's stored value either holds that share or does not, and
nothing on the role says which. This record is the only moment that is known: every role in it was
scored before. The change 2 correction (D-SCORE-921) reads it, takes the share off only a role
that is still at the recorded value, and so can never take it off a role Tier 0 scored after this
upgrade, however often or however far it runs. Nothing in change 1 reads it. A second upgrade
(after a downgrade) keeps the first record, and a downgrade leaves it. With nothing to record (a
new install) no row is written.

Revision ID: 0045
Revises: 0044
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision = "0045"
down_revision = "0044"
branch_labels = None
depends_on = None

# Spelled the same in kestrel.pipeline.prescore (change 2); a migration never imports product code.
_PRE_SCORE_KEY = "tier0_pay_share.pre_score"

# The linked posting, only while it still shows exactly the observed pay.
_SAME_PAY = (
    " FROM opportunity o"
    " WHERE o.id = comp_observation.opportunity_id"
    " AND o.comp_min IS comp_observation.min AND o.comp_max IS comp_observation.max"
    " AND o.comp_currency IS comp_observation.currency"
    " AND o.comp_interval IS comp_observation.interval"
)


def upgrade() -> None:
    op.add_column("comp_observation", sa.Column("currency_known", sa.Boolean(), nullable=True))
    op.add_column("comp_observation", sa.Column("interval_known", sa.Boolean(), nullable=True))
    op.execute(
        "UPDATE comp_observation SET"
        f" currency_known = (SELECT o.comp_currency_known{_SAME_PAY}),"
        f" interval_known = (SELECT o.comp_interval_known{_SAME_PAY})"
        " WHERE opportunity_id IS NOT NULL"
    )
    bind = op.get_bind()
    rows = bind.execute(sa.text(
        "SELECT id, COALESCE(pre_score, 0.0) FROM opportunity"
        " WHERE stage NOT IN ('new', 't0_reject', 't1_reject')"
        " AND (comp_min IS NOT NULL OR comp_max IS NOT NULL) ORDER BY id"
    )).fetchall()
    if not rows:
        return  # a new install, or no kept role has a figure: nothing to record
    bind.execute(
        sa.text(
            "INSERT INTO setting (key, value, updated_at) VALUES (:k, :v, :u)"
            " ON CONFLICT(key) DO NOTHING"
        ),
        {"k": _PRE_SCORE_KEY, "v": json.dumps({str(i): float(p) for i, p in rows}),
         "u": datetime.now(UTC).isoformat(timespec="microseconds")},
    )


def downgrade() -> None:
    # The pre_score record stays: a later upgrade keeps it, and nothing else reads it.
    op.drop_column("comp_observation", "interval_known")
    op.drop_column("comp_observation", "currency_known")
