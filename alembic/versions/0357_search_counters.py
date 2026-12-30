"""Isolate temporary Search deduplication and daily counters from audit records."""

import sqlalchemy as sa

from alembic import op

revision = "0357_search_counters"
down_revision = "0356_customer_doc_release"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "ultraflex_search_windows",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("first_seen", sa.DateTime(timezone=True), nullable=False, index=True),
        sa.Column("started", sa.DateTime(timezone=True)),
        sa.Column("bucket", sa.Uuid()),
        sa.Column("stages", sa.Integer(), nullable=False),
    )
    op.create_table(
        "ultraflex_search_days",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("day", sa.Date(), nullable=False, index=True),
        sa.Column("labels", sa.JSON(), nullable=False),
        *(
            sa.Column(name, sa.Integer(), nullable=False)
            for name in ("visits", "apply", "amount", "init", "contact")
        ),
    )


def downgrade():
    if op.get_bind().execute(sa.text("SELECT 1 FROM ultraflex_search_days LIMIT 1")).first():
        raise RuntimeError("Keep Search counters during an application rollback.")
    op.drop_table("ultraflex_search_days")
    op.drop_table("ultraflex_search_windows")
