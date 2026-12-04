"""Measure removed read work while retaining the same authoritative save receipt."""
import json
from time import perf_counter
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select

from app.models.financial_form_version import FinancialFormVersion
from app.services import debt_balance_edit, debt_payoff_edit
from app.services import financial_workspace as workspace
from app.tests import test_debt_balance_edit as fixtures
from app.tests.test_debt_payoff_edit import payload as payoff_payload

template_database = fixtures.template_database
db = fixtures.db
env = fixtures.env


@pytest.mark.parametrize("editor", ["balance", "payoff"])
@pytest.mark.parametrize("include_workspace", [True, False], ids=["previous-response-work", "narrow-response"])
async def test_narrow_save_omits_unused_workspace_but_keeps_version_and_cockpit(db, env, monkeypatch, editor, include_workspace):
    publish = workspace.publish_version
    async def measured_publish(*args, **kwargs):
        kwargs["include_workspace"] = include_workspace
        return await publish(*args, **kwargs)
    monkeypatch.setattr(workspace, "publish_version", measured_publish)
    assembled = AsyncMock(wraps=workspace.load_workspace)
    monkeypatch.setattr(workspace, "load_workspace", assembled)
    service = debt_balance_edit if editor == "balance" else debt_payoff_edit
    request = await fixtures._payload(db, env) if editor == "balance" else await payoff_payload(db, env)
    statements = []
    def capture(_connection, _cursor, statement, *_):
        statements.append(statement)
    engine = db.bind.sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    start = perf_counter()
    try:
        saved = await service.save(db, env.profile, env.first.id, request, env.actor)
    finally:
        elapsed = perf_counter() - start
        event.remove(engine, "before_cursor_execute", capture)
    assert assembled.await_count == int(include_workspace)
    assert saved["profile_id"] == env.profile.id and saved["row_id"] == env.first.id
    assert saved["version_number"] == 1 and saved["replayed"] is False
    assert saved["cockpit"]["profile_id"] == str(env.profile.id)
    versions = (await db.execute(select(FinancialFormVersion))).scalars().all()
    assert len(versions) == 1 and versions[0].pdf_file_id and versions[0].pdf_sha256
    assert versions[0].id == saved["saved_version_id"]
    print("save_measurement " + json.dumps({"editor": editor, "include_workspace": include_workspace,
        "sql_statements": len(statements), "elapsed_seconds": round(elapsed, 4),
        "response_keys": sorted(saved)}))


async def test_payoff_read_loads_balance_source_once_and_keeps_source_receipt(db, env, monkeypatch):
    state = AsyncMock(wraps=debt_balance_edit._state)
    monkeypatch.setattr(debt_balance_edit, "_state", state)
    result = await debt_payoff_edit.read(db, env.profile, env.first.id)
    state.assert_awaited_once_with(db, env.profile, env.first.id)
    assert result["payoff_amount"] == 59000 and result["balance"] == 60000
    assert result["currency"] == "USD" and result["source_digest"]
