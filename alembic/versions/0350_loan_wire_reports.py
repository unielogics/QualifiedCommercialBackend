"""Customer transfer reports, immutable evidence, preferences and support."""

import sqlalchemy as sa

from alembic import op

revision = "0350_loan_wire_reports"
down_revision = "0349_loan_portal_payments"
branch_labels = None
depends_on = None


def _id():
    return sa.Column("id", sa.Uuid(), primary_key=True)


def _fk(name, table="users", *, primary=False):
    return sa.Column(
        name, sa.Uuid(), sa.ForeignKey(f"{table}.id"), nullable=False, primary_key=primary
    )


def _time(name):
    return sa.Column(name, sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


def upgrade():
    op.create_table(
        "loan_wire_reports",
        _id(),
        _fk("facility_id", "coverage_closings"),
        _fk("user_id"),
        sa.Column("idempotency_key", sa.Uuid(), nullable=False),
        sa.Column("amount_cents", sa.BigInteger(), nullable=False),
        sa.Column("sent_on", sa.Date(), nullable=False),
        sa.Column("reference", sa.String(200), nullable=False),
        sa.Column("extra_to_principal", sa.Boolean(), nullable=False),
        _time("submitted_at"),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("note", sa.Text()),
        sa.Column("received_on", sa.Date()),
        sa.Column("received_cents", sa.BigInteger()),
        sa.Column("bank_reference", sa.String(200)),
        sa.Column("bank_key", sa.String(64)),
        sa.Column("payment_id", sa.Uuid(), unique=True),
        sa.Column("duplicate_of_id", sa.Uuid(), sa.ForeignKey("loan_wire_reports.id")),
        sa.UniqueConstraint("user_id", "idempotency_key", name="uq_loan_wire_submission"),
        sa.UniqueConstraint("bank_key", name="uq_loan_wire_bank"),
        sa.CheckConstraint("amount_cents > 0 AND (received_cents IS NULL OR received_cents > 0)"),
        sa.CheckConstraint(
            "status IN ('pending','needs_info','declined','duplicate','unapplied','confirmed','reversed')"
        ),
    )
    op.create_index(
        "ix_loan_wire_queue", "loan_wire_reports", ["facility_id", "status", "submitted_at"]
    )
    op.create_table(
        "loan_wire_files",
        _id(),
        _fk("report_id", "loan_wire_reports"),
        _fk("uploader_id"),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("media_type", sa.String(32), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("content", sa.LargeBinary(), nullable=False),
        _time("created_at"),
        sa.UniqueConstraint("report_id", "kind", name="uq_loan_wire_file_kind"),
        sa.CheckConstraint("kind IN ('proof', 'staff')"),
    )
    op.create_table(
        "loan_wire_reviews",
        _id(),
        _fk("report_id", "loan_wire_reports"),
        _fk("actor_id"),
        sa.Column("request_key", sa.Uuid(), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("action", sa.String(20), nullable=False),
        sa.Column("result", sa.String(20), nullable=False),
        sa.Column("note", sa.Text()),
        _time("created_at"),
        sa.UniqueConstraint("actor_id", "request_key", name="uq_loan_wire_review"),
    )
    op.create_index("ix_loan_wire_reviews_report_id", "loan_wire_reviews", ["report_id"])
    op.create_table(
        "loan_reminder_preferences",
        _fk("facility_id", "coverage_closings", primary=True),
        _fk("user_id", primary=True),
        sa.Column("email", sa.Boolean(), nullable=False),
        sa.Column("sms", sa.Boolean(), nullable=False),
        _time("updated_at"),
    )
    op.create_table(
        "loan_support_messages",
        _id(),
        _fk("facility_id", "coverage_closings"),
        _fk("customer_id"),
        _fk("sender_id"),
        sa.Column("body", sa.Text(), nullable=False),
        _time("sent_at"),
        sa.Column("seen_at", sa.DateTime(timezone=True)),
    )
    op.create_index(
        "ix_loan_support_thread", "loan_support_messages", ["facility_id", "customer_id", "sent_at"]
    )


def downgrade():
    # Rolling back the UI must never erase a report or remove a debit hold.
    if op.get_context().as_sql or any(
        op.get_bind().scalar(sa.text(f"SELECT 1 FROM {table} LIMIT 1"))
        for table in ("loan_wire_reports", "loan_support_messages", "loan_reminder_preferences")
    ):
        raise RuntimeError("Preserve servicing records. Disable the portal flag instead.")
    for table in (
        "loan_support_messages",
        "loan_reminder_preferences",
        "loan_wire_reviews",
        "loan_wire_files",
        "loan_wire_reports",
    ):
        op.drop_table(table)
