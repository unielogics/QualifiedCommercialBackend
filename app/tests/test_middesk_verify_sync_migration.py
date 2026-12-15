"""Exercise the sync migration against existing, synthetic production-style receipts."""

import importlib.util
from pathlib import Path
from uuid import uuid4

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


def test_upgrade_backfills_only_bound_outstanding_orders_and_downgrade_retains_receipts():
    path = Path(__file__).resolve().parents[2] / "alembic/versions/0337_middesk_verify_sync.py"
    spec = importlib.util.spec_from_file_location("verify_sync_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    runs = sa.Table(
        "middesk_verify_runs", sa.MetaData(),
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("provider_business_id", sa.Uuid()),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("research", sa.JSON(none_as_null=True)),
    )
    risks = ("tax_liens", "ucc_liens", "litigations", "bankruptcies")
    pending = {"product_states": {key: {"status": "pending"} for key in risks}}
    settled = {"product_states": {key: {"status": "complete", "count": 0} for key in risks}}
    cases = [
        ("base", "pending", None),
        ("legacy", "complete", {"ucc": {"status": "pending"}}),
        ("four", "needs_review", pending),
        ("unbound", "pending", pending),
        ("settled", "complete", settled),
        ("failed", "failed", None),
        ("uncertain", "complete", {"product_states": {"litigations": {"status": "submission_unconfirmed"}}}),
    ]
    with sa.create_engine("sqlite://").begin() as db:
        runs.create(db)
        db.execute(runs.insert(), [
            dict(id=key, status=status, research=research, provider_business_id=None if key == "unbound" else uuid4())
            for key, status, research in cases
        ])
        originals = db.execute(sa.select(runs).order_by(runs.c.id)).all()
        migration.op = Operations(MigrationContext.configure(db))
        migration.upgrade()

        upgraded = sa.Table(runs.name, sa.MetaData(), autoload_with=db)
        rows = db.execute(sa.select(upgraded)).all()
        assert {row.id for row in rows if row.next_sync_at is not None} == {
            "base", "legacy", "four", "uncertain",
        }
        assert all(row.last_synced_at is None and row.sync_lease_until is None and row.sync_failures == 0 for row in rows)
        assert sa.inspect(db).has_table("middesk_verify_events")
        assert any(idx["column_names"] == ["next_sync_at"] for idx in sa.inspect(db).get_indexes(runs.name))
        assert db.execute(sa.select(runs).order_by(runs.c.id)).all() == originals

        migration.downgrade()
        assert not sa.inspect(db).has_table("middesk_verify_events")
        assert not sa.inspect(db).get_indexes(runs.name)
        assert {col["name"] for col in sa.inspect(db).get_columns(runs.name)} == set(runs.c.keys())
        assert db.execute(sa.select(runs).order_by(runs.c.id)).all() == originals
