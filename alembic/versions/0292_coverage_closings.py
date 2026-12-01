"""Freeze coverage plans on term versions and retain funded facilities."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from alembic import op

revision = "0292_coverage_closings"
down_revision = "0291_paydown_rules_version"
branch_labels = None
depends_on = None


def upgrade():
    for table in ("application_term_sheets", "production_term_sheets"):
        op.add_column(table, sa.Column("coverage_plan_snapshot", pg.JSONB(), nullable=True))
    op.create_table(
        "coverage_closings",
        sa.Column("id", pg.UUID(), primary_key=True),
        sa.Column(
            "profile_id",
            pg.UUID(),
            sa.ForeignKey("application_profiles.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("term_kind", sa.String(32), nullable=False),
        sa.Column("term_sheet_id", pg.UUID(), nullable=False),
        sa.Column("term_sheet_version", sa.Integer(), nullable=False),
        sa.Column(
            "offer_item_id",
            pg.UUID(),
            sa.ForeignKey("application_offer_delivery_items.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("decision_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("terms", pg.JSONB(), nullable=False),
        sa.Column("payoffs", pg.JSONB(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("closing_date", sa.Date()),
        sa.Column("first_payment_date", sa.Date()),
        sa.Column("creditor_name", sa.String(180)),
        sa.Column("closed_at", sa.DateTime(timezone=True)),
        sa.Column("closed_by_user_id", pg.UUID(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("closing_reference", sa.String(240)),
        sa.Column(
            "debt_id", pg.UUID(), sa.ForeignKey("dos_debts.id", ondelete="RESTRICT"), unique=True
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("term_kind", "term_sheet_id", name="uq_coverage_closing_sheet"),
        sa.CheckConstraint(
            "term_kind IN ('application_term_sheet','production_term_sheet')",
            name="ck_coverage_closing_kind",
        ),
        sa.CheckConstraint(
            "status IN ('accepted','declined','scheduled','closed')",
            name="ck_coverage_closing_status",
        ),
        sa.CheckConstraint(
            "first_payment_date IS NULL OR first_payment_date > closing_date",
            name="ck_coverage_closing_dates",
        ),
    )
    op.create_index("ix_coverage_closings_profile_id", "coverage_closings", ["profile_id"])


def downgrade():
    op.drop_table("coverage_closings")
    for table in ("production_term_sheets", "application_term_sheets"):
        op.drop_column(table, "coverage_plan_snapshot")
