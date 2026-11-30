"""The property a real-estate file is about: one address, and the schedule row that follows it."""

from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.routers import dealer_ai_intake as core
from app.routers.dealer_ai_intake_routes import admin
from app.services import subject_property as service

HOME = "12 Sample Street, Tampa, FL 33602"
NEW = "48 Example Avenue, Tampa, FL 33606"


def intake(basics=None, rows=None, **state):
    return SimpleNamespace(
        intake_state={**({"funding_review_basics": basics} if basics is not None else {}), **state},
        asset_rows=rows,
    )


@pytest.mark.parametrize(("raw", "expected"), [
    (f"  {HOME}  ", HOME), ("12   Sample\tStreet,\n Tampa, FL 33602", HOME), ("", None), ("   ", None), (None, None),
])
def test_an_address_is_one_line_or_nothing(raw, expected):
    assert service.clean(raw) == expected


def test_a_very_long_address_is_cut_to_what_the_file_keeps():
    assert len(service.clean("9 " + "Long Road " * 60)) == service.MAX_ADDRESS


def test_the_address_is_read_from_the_files_real_estate_basics_only():
    assert service.of_intake(intake({"target_property_address": f" {HOME} "})) == HOME
    assert service.of_intake(intake({"target_property_address": ""})) is None
    assert service.of_intake(intake()) is None
    assert service.of_intake(SimpleNamespace(intake_state=None, asset_rows=None)) is None
    assert service.of_intake(SimpleNamespace(intake_state={"funding_review_basics": "not a record"}, asset_rows=None)) is None
    # A schedule row alone is another property the client owns, not this file's subject.
    assert service.of_intake(intake(rows=[{"address": HOME}])) is None


def test_a_first_address_goes_on_the_file_and_starts_its_schedule():
    row = intake(other={"kept": True})
    assert service.record(row, f" {HOME} ") is True
    assert row.intake_state["funding_review_basics"]["target_property_address"] == HOME
    assert row.intake_state["other"] == {"kept": True}
    assert row.asset_rows == [{"address": HOME, "notes": "Subject property"}]


def test_a_corrected_address_moves_its_own_schedule_row_and_no_other():
    row = intake(
        {"target_property_address": HOME, "transaction_type": "Purchase", "requested_amount": 375000},
        rows=[{"address": "7 Other Lane, Miami, FL 33101", "estimated_property_value": 300000}, {"address": HOME.upper(), "estimated_property_value": 500000, "notes": "kept"}],
    )
    assert service.record(row, NEW) is True
    basics = row.intake_state["funding_review_basics"]
    assert basics == {"target_property_address": NEW, "transaction_type": "Purchase", "requested_amount": 375000}
    assert row.asset_rows == [
        {"address": "7 Other Lane, Miami, FL 33101", "estimated_property_value": 300000},
        {"address": NEW, "estimated_property_value": 500000, "notes": "kept"},
    ]


def test_a_first_row_with_no_address_of_its_own_takes_the_files_address():
    row = intake({}, rows=[{"estimated_property_value": 500000}, {"address": "7 Other Lane, Miami, FL 33101"}])
    assert service.record(row, HOME) is True
    assert row.asset_rows[0] == {"estimated_property_value": 500000, "address": HOME}
    assert row.asset_rows[1] == {"address": "7 Other Lane, Miami, FL 33101"}


def test_a_schedule_of_other_properties_is_left_alone():
    rows = [{"address": "7 Other Lane, Miami, FL 33101"}, {"address": "9 Third Court, Orlando, FL 32801"}]
    row = intake(None, rows=[dict(item) for item in rows])
    assert service.record(row, HOME) is True
    assert service.of_intake(row) == HOME
    assert row.asset_rows == rows


def test_the_same_address_again_changes_nothing():
    row = intake({"target_property_address": HOME}, rows=[{"address": HOME}])
    before = (row.intake_state, row.asset_rows)
    assert service.record(row, f"  {HOME} ") is False
    assert (row.intake_state, row.asset_rows) == before
    assert row.intake_state is before[0] and row.asset_rows is before[1]


def test_clearing_the_address_clears_its_schedule_row_too():
    row = intake({"target_property_address": HOME}, rows=[{"address": HOME, "estimated_property_value": 500000}])
    assert service.record(row, None) is True
    assert service.of_intake(row) is None
    assert row.asset_rows == [{"address": None, "estimated_property_value": 500000}]
    # Clearing a file that never had one is not a change.
    assert service.record(intake(), "  ") is False


# --- where the desk and a converted folder put it ---------------------------------------------


async def _correct_contact(intake, payload):
    db = SimpleNamespace(commit=AsyncMock())
    with ExitStack() as stack:
        stack.enter_context(patch.object(core, "_require_governance_admin"))
        stack.enter_context(patch.object(core, "_load_admin_dealer_lead", AsyncMock(return_value=intake)))
        audit = stack.enter_context(patch.object(core, "_log", AsyncMock()))
        stack.enter_context(patch.object(core, "_response", AsyncMock(return_value="saved")))
        result = await admin.update_lead_contact(intake.id, payload, SimpleNamespace(), SimpleNamespace(), db)
    return result, audit, db


@pytest.mark.asyncio
async def test_the_desk_sets_the_property_address_of_a_real_estate_file_from_its_contact_details():
    row = SimpleNamespace(id=uuid4(), bucket_id=uuid4(), variant=core.FUNDING_VARIANT, asset_rows=[],
                          intake_state={"funding_review_basics": {"transaction_type": "Purchase"}, "business_profile": {"street": "123 Example Road"}})
    result, audit, db = await _correct_contact(row, core.AdminLeadContactUpdate(target_property_address=f" {HOME} "))
    assert result == "saved"
    assert row.intake_state["funding_review_basics"] == {"transaction_type": "Purchase", "target_property_address": HOME}
    assert row.intake_state["business_profile"] == {"street": "123 Example Road"}
    assert row.asset_rows == [{"address": HOME, "notes": "Subject property"}]
    # The record of the change names the field, never the address itself.
    assert audit.call_args.kwargs["detail"] == "Updated fields: target_property_address"
    db.commit.assert_awaited_once()

    # Saving the same address again is not a change.
    result, audit, _ = await _correct_contact(row, core.AdminLeadContactUpdate(target_property_address=HOME))
    assert audit.call_args.kwargs["detail"] == "Updated fields: No fields changed"


@pytest.mark.asyncio
async def test_a_file_that_is_not_real_estate_has_no_property_address_to_set():
    row = SimpleNamespace(id=uuid4(), bucket_id=uuid4(), variant=core.DEALER_VARIANT, asset_rows=[], intake_state={})
    with pytest.raises(HTTPException) as refused:
        await _correct_contact(row, core.AdminLeadContactUpdate(target_property_address=HOME))
    assert refused.value.status_code == 422
    assert row.intake_state == {} and row.asset_rows == []


@pytest.mark.asyncio
async def test_a_converted_real_estate_folder_carries_its_property_onto_the_file():
    bucket = SimpleNamespace(id=uuid4(), archived_at=None, upload_links=[], files=[], name="Sample documents")
    client = SimpleNamespace(id=uuid4(), email="jordan.sample@example.com", lead_intake={})
    created = []

    def add(row):
        if isinstance(row, PublicUnderwritingIntake):
            row.id = uuid4()
            created.append(row)

    found = [SimpleNamespace(scalar_one_or_none=lambda: bucket), SimpleNamespace(scalars=lambda: SimpleNamespace(first=lambda: None))]
    db = SimpleNamespace(add=add, flush=AsyncMock(), commit=AsyncMock(), execute=AsyncMock(side_effect=found))
    payload = core.AdminLeadFromBucketCreate(
        variant="real_estate", full_name="Jordan Sample", email=client.email, phone="2025550123",
        business_name="Sample Holdings LLC", target_property_address=HOME,
    )
    staff = SimpleNamespace(id=uuid4(), name="Sam Desk", email="sam.desk@example.com")
    with ExitStack() as stack:
        stack.enter_context(patch.object(core, "_require_super_admin"))
        stack.enter_context(patch.object(core, "_find_or_create_funding_client", AsyncMock(return_value=client)))
        stack.enter_context(patch.object(core.profiles_service, "provision_profile_for_intake", AsyncMock()))
        stack.enter_context(patch.object(core, "_active_files", Mock(return_value=[])))
        stack.enter_context(patch.object(core, "_log", AsyncMock()))
        stack.enter_context(patch.object(core, "_load_admin_dealer_lead", AsyncMock(side_effect=lambda *_: created[0])))
        stack.enter_context(patch.object(core, "_response", AsyncMock(return_value="created")))
        assert await admin.create_admin_ai_lead_from_bucket(bucket.id, payload, SimpleNamespace(), staff, db) == "created"
    row = created[0]
    assert row.variant == core.FUNDING_VARIANT
    assert row.intake_state["funding_review_basics"] == {"investor_name": "Sample Holdings LLC", "target_property_address": HOME}
    assert row.asset_rows == [{"address": HOME, "notes": "Subject property from the converted document room"}]
    assert "business_profile" not in row.intake_state
    assert service.of_intake(row) == HOME


def test_the_file_read_carries_the_property_address_field():
    assert "target_property_address" in core.DealerIntakeRead.model_fields
    assert core.DealerIntakeRead.model_fields["target_property_address"].default is None
