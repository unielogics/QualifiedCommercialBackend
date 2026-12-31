"""Optional encrypted details and a separate one-time reminder on the owner pilot."""

import sqlalchemy as sa

from alembic import op

revision = "0362_owner_draft_details"
down_revision = "0361_draft_suggestion"
branch_labels = None
depends_on = None

TABLE = "concierge_draft_suggestions"
FIELDS = (
    ("encrypted_details", sa.LargeBinary()),
    ("pilot_draft_id", sa.Uuid()),
    ("pilot_opt_in_at", sa.DateTime(timezone=True)),
    ("pilot_revoked_at", sa.DateTime(timezone=True)),
    ("pilot_reserved_at", sa.DateTime(timezone=True)),
)


def upgrade():
    for name, kind in FIELDS:
        op.add_column(TABLE, sa.Column(name, kind, nullable=True))


def downgrade():
    # Old binaries can run with all five nullable columns present. Do not
    # discard pending choices, contact withdrawals or send reservations.
    table = sa.table(TABLE, *(sa.column(name) for name, _ in FIELDS))
    query = sa.select(sa.literal(1)).select_from(table).where(
        sa.or_(*(column.is_not(None) for column in table.c))
    )
    if op.get_bind().scalar(query.limit(1)):
        raise RuntimeError("Preserve owner review and reminder evidence before rollback.")
    for name, _ in reversed(FIELDS):
        op.drop_column(TABLE, name)
