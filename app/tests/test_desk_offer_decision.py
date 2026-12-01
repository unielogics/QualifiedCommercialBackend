"""The desk decides on the exact current terms version with nothing sent to the client.

Every person and business here is made up.
"""

import hashlib
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError

from app.enums import Role
from app.models.application_offer_delivery import DESK_PROVIDER
from app.routers import application_offer_deliveries as routes
from app.schemas.application_offer_delivery import DeskOfferDecision
from app.services import application_offer_deliveries as offers
from app.services import coverage_closing as closing

PDF = b"%PDF-1.4 made-up financing terms, version 1"


class FakeDb:
    """Answers the two reads the decision makes and remembers what was added."""

    def __init__(self, *, decided=None, waiting=()):
        self.decided, self.waiting, self.added, self.flushed = decided, list(waiting), [], 0

    def add(self, row):
        self.added.append(row)

    async def flush(self):
        self.flushed += 1

    async def execute(self, statement):
        if "published_at IS NOT NULL" in str(statement):
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: self.waiting))
        return SimpleNamespace(scalar_one_or_none=lambda: self.decided)


def file_on_the_desk(*, kind="application_term_sheet", governed=False):
    profile = SimpleNamespace(
        id=uuid4(),
        underwriting_accepted_amount=None,
        underwriting_accepted_at=None,
        accepted_terms_ref=None,
        underwriting_updated_at=None,
        underwriting_status="collecting_docs",
    )
    user = SimpleNamespace(id=uuid4(), name="Sample Underwriter", role=Role.LOAN_EXEC)
    snapshot = {"retire": [], "payoffs": [], "blockers": [], "assumptions": {}} if governed else None
    source = SimpleNamespace(
        coverage_plan_snapshot=snapshot,
        amount=Decimal("266250.00"),
        approved_amount=Decimal("266250.00"),
        apr_pct=Decimal("22.31"),
        rate_pct=Decimal("22.31"),
        term_months=24,
    )
    resolved = offers.ResolvedOffer(
        kind=kind,
        source_id=uuid4(),
        version=1,
        source=source,
        label="Application financing terms v1",
        title="Financing Terms",
        file_name="financing-terms-v1.pdf",
        lines=["Amount: $266,250.00", "APR: 22.31%", "Term: 24 months"],
    )
    ref = SimpleNamespace(kind=kind, term_sheet_id=resolved.source_id, expected_version=1)
    return profile, user, resolved, ref


async def decide(db, profile, user, resolved, ref, *, response="accepted", basis="desk_approval", note=None, contact=None):
    with (
        patch.object(offers, "resolve_offers", AsyncMock(return_value=[resolved])) as resolve,
        patch.object(offers, "render_base_pdf", AsyncMock(return_value=PDF)),
        patch.object(offers, "archive_snapshot", AsyncMock(return_value="application-offers/frozen.pdf")),
        patch.object(offers.application_profiles, "log_profile_action", AsyncMock()) as audit,
    ):
        delivery, item = await offers.record_desk_decision(
            db,
            profile=profile,
            user=user,
            ref=ref,
            response=response,
            basis=basis,
            note=note,
            decision_contact_name=contact,
            idempotency_key=uuid4(),
            request_fingerprint="f" * 64,
            ip_address="203.0.113.7",
            user_agent="Made-up browser",
        )
    resolve.assert_awaited_once_with(db, profile, [ref], lock=True, declining_terms=response == "declined")
    return delivery, item, audit


@pytest.mark.parametrize("kind", ["application_term_sheet", "production_term_sheet"])
async def test_desk_approval_freezes_the_exact_version_and_accepts_it_without_any_delivery(kind):
    profile, user, resolved, ref = file_on_the_desk(kind=kind)
    db = FakeDb()
    delivery, item, audit = await decide(db, profile, user, resolved, ref, note="Agreed at the branch visit")

    # Never emailed, never published: no client surface can list or open it.
    assert offers.is_desk_record(delivery) and delivery.provider == DESK_PROVIDER
    assert delivery.sent_at is None and delivery.published_at is None
    assert delivery.recipient_emails == [] and delivery.room_link_id is None
    assert delivery.status == "completed" and db.added == [delivery] and db.flushed == 1
    assert delivery.subject == "Application financing terms v1 · decided without sending"

    # The decision answers one immutable copy of the exact version.
    assert (item.kind, item.source_id, item.source_version) == (kind, resolved.source_id, 1)
    assert item.sha256 == hashlib.sha256(PDF).hexdigest() and bytes(item.document_bytes) == PDF
    assert item.expires_at is None
    assert item.decision_status == "accepted" and item.response_channel == offers.DESK_CHANNEL
    assert item.responded_name == "Sample Underwriter" and item.response_user_id == user.id
    assert item.response_reason == "Agreed at the branch visit"
    assert item.response_attestation == (
        "Recorded by Sample Underwriter: the desk approved these terms itself and the client was not asked. "
        "Nothing was sent to the client with this decision."
    )

    # The file reads accepted through the same projection a client response fills.
    assert profile.underwriting_accepted_amount == Decimal("266250.00")
    ref_on_file = profile.accepted_terms_ref
    assert (ref_on_file["kind"], ref_on_file["id"], ref_on_file["version"]) == (kind, str(resolved.source_id), 1)
    assert ref_on_file["delivery_id"] == str(delivery.id) and ref_on_file["item_id"] == str(item.id)
    assert ref_on_file["snapshot_sha256"] == item.sha256
    assert profile.underwriting_status == "collecting_docs"

    actions = [call.args[3] for call in audit.await_args_list]
    assert actions == ["underwriting.accepted_amount_synced", "offer_delivery.desk_decision_recorded"]
    assert "nothing was sent to the client" in audit.await_args_list[0].args[4]
    recorded = audit.await_args_list[1].kwargs["metadata"]
    assert recorded["basis"] == "desk_approval" and recorded["client_notified"] is False
    assert recorded["channel"] == "desk" and recorded["note"] == "Agreed at the branch visit"


async def test_a_package_the_client_was_still_weighing_is_closed_by_the_desk_decision():
    profile, user, resolved, ref = file_on_the_desk()
    waiting = SimpleNamespace(id=uuid4(), decision_status="pending")
    _delivery, _item, audit = await decide(FakeDb(waiting=[waiting]), profile, user, resolved, ref)
    assert waiting.decision_status == "superseded"
    assert audit.await_args_list[-1].kwargs["metadata"]["superseded_client_items"] == [str(waiting.id)]


@pytest.mark.parametrize("already", ["accepted", "declined"])
async def test_a_version_that_already_has_a_decision_is_refused_before_anything_is_frozen(already):
    profile, user, resolved, ref = file_on_the_desk()
    db = FakeDb(decided=already)
    with pytest.raises(HTTPException) as refused:
        await decide(db, profile, user, resolved, ref)
    assert refused.value.status_code == 409 and already in refused.value.detail
    assert db.added == [] and profile.accepted_terms_ref is None


async def test_terms_with_a_coverage_plan_record_the_closing_decision_on_the_frozen_item():
    profile, user, resolved, ref = file_on_the_desk(governed=True)
    with patch.object(closing, "record_decision", AsyncMock()) as closing_decision:
        _delivery, item, _audit = await decide(FakeDb(), profile, user, resolved, ref)
    assert item.canonical_summary["coverage_plan_sha256"] == closing.plan_digest(resolved.source.coverage_plan_snapshot)
    closing_decision.assert_awaited_once_with(ANY, profile, item, "accepted", item.responded_at)


async def test_a_relayed_decline_is_recorded_and_leaves_the_file_unaccepted():
    profile, user, resolved, ref = file_on_the_desk()
    delivery, item, audit = await decide(
        FakeDb(), profile, user, resolved, ref, response="declined", basis="relayed_by_partner",
        note="Rate too high", contact="Example Representative"
    )
    assert item.decision_status == "declined" and delivery.status == "completed"
    staff = offers.item_read(item, base_url="/desk", operator=True)
    assert staff.decision_contact_name == "Example Representative"
    assert staff.response_basis == "relayed_by_partner" and staff.responded_name == user.name
    assert audit.await_args_list[-1].kwargs["metadata"]["decision_contact_name"] == "Example Representative"
    public = offers.item_read(item, base_url="/room")
    assert public.decision_contact_name is None and public.response_basis is None
    assert "a partner or representative relayed the client's decision" in item.response_attestation
    assert profile.underwriting_accepted_amount is None and profile.accepted_terms_ref is None
    assert [call.args[3] for call in audit.await_args_list] == ["offer_delivery.desk_decision_recorded"]


async def test_unreconciled_payoffs_block_delivery_and_acceptance_but_allow_a_decline():
    profile, _, resolved, ref = file_on_the_desk(governed=True)
    source = SimpleNamespace(
        **vars(resolved.source), id=ref.term_sheet_id, version=1, is_current=True,
        repayment_frequency="monthly", program_name="Example program", funder_type="bank",
        funder_name="Example funder", closing_estimate_days=5, periodic_payment=5000,
        dscr_before=None, dscr_after=None, conditions=[], expires_on=None,
    )
    source.coverage_plan_snapshot["blockers"] = ["Reconcile a selected payoff."]
    db = SimpleNamespace(get=AsyncMock(return_value=source))
    with (
        patch.object(offers, "_business_context", AsyncMock(return_value=("Example company", None))),
        patch.object(offers.application_terms, "current_term_sheet", AsyncMock(return_value=source)),
    ):
        with pytest.raises(HTTPException, match="Reconcile a selected payoff"):
            await offers.resolve_offers(db, profile, [ref])
        (declined,) = await offers.resolve_offers(db, profile, [ref], declining_terms=True)
    assert declined.canonical_summary()["coverage_plan_sha256"] == closing.plan_digest(source.coverage_plan_snapshot)
    assert "The selected payoff balances require review before acceptance." in declined.lines
    assert "Coverage plan: no existing loans selected for payoff." not in declined.lines


async def test_new_refinance_version_on_previously_funded_profile_has_its_own_decision():
    profile, user, resolved, ref = file_on_the_desk(governed=True)
    original = {"kind": resolved.kind, "id": str(uuid4()), "version": 1, "amount": 100000}
    profile.underwriting_status = "closed_won"
    profile.accepted_terms_ref = original.copy()
    profile.underwriting_funded_amount = Decimal("100000")
    resolved.version = ref.expected_version = 2
    with patch.object(closing, "record_decision", AsyncMock()) as opening:
        _, item, _ = await decide(FakeDb(), profile, user, resolved, ref, basis="client_outside_system")
    opening.assert_awaited_once_with(ANY, profile, item, "accepted", item.responded_at)
    assert profile.accepted_terms_ref["id"] == str(ref.term_sheet_id)
    assert profile.accepted_terms_ref["version"] == 2
    assert profile.underwriting_status == "closed_won"
    assert profile.underwriting_funded_amount == Decimal("100000")


def request_body(**changes):
    body = {
        "idempotency_key": str(uuid4()),
        "item": {"kind": "application_term_sheet", "term_sheet_id": str(uuid4()), "expected_version": 1},
        "response": "accepted",
        "basis": "desk_approval",
    }
    return {**body, **changes}


def test_the_request_takes_term_sheets_only_and_never_a_desk_decline():
    assert DeskOfferDecision.model_validate(request_body(note="   ")).note is None
    with pytest.raises(ValidationError, match="A decline comes from the client"):
        DeskOfferDecision.model_validate(request_body(response="declined"))
    assert DeskOfferDecision.model_validate(request_body(response="declined", basis="client_outside_system"))
    merchant = {"kind": "merchant_offer", "offer_id": str(uuid4()), "expected_version": 1}
    with pytest.raises(ValidationError):
        DeskOfferDecision.model_validate(request_body(item=merchant))
    with pytest.raises(ValidationError):
        DeskOfferDecision.model_validate(request_body(basis="because"))
    with pytest.raises(ValidationError):
        DeskOfferDecision.model_validate(request_body(decision_contact_name="Example contact"))


def test_historical_and_current_desk_request_fingerprints():
    request = DeskOfferDecision.model_validate(request_body(basis="client_outside_system"))
    original = request.model_dump(mode="json", exclude={"decision_contact_name"})
    old_hash = hashlib.sha256(json.dumps(original, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert routes._request_fingerprint(request) == old_hash
    with_name = request.model_copy(update={"decision_contact_name": "Example contact"})
    assert routes._request_fingerprint(with_name) != old_hash


async def test_only_the_desk_read_carries_who_recorded_the_decision_and_how():
    profile, user, resolved, ref = file_on_the_desk()
    delivery, _item, _audit = await decide(FakeDb(), profile, user, resolved, ref)
    desk = offers.delivery_read(delivery, base_url="/desk", operator=True)
    assert desk.origin == "desk_record" and desk.sent_at is None and desk.recipient_emails == []
    assert desk.items[0].response_channel == "desk" and desk.items[0].decision_status == "accepted"
    assert desk.items[0].response_statement.startswith("Recorded by Sample Underwriter: ")
    del _item.canonical_summary["decision_basis"]  # Legacy private receipt only stored the statement.
    assert offers.item_read(_item, base_url="/desk", operator=True).response_basis == "desk_approval"
    # Nothing here invites a client response: the record was never published.
    assert desk.items[0].response_label is None
    other = offers.delivery_read(delivery, base_url="/client")
    assert other.items[0].response_channel is None and other.items[0].response_statement is None

    emailed = SimpleNamespace(provider="gmail", published_at=delivery.created_at or 1)
    assert not offers.is_desk_record(emailed)
    assert not offers.is_desk_record(SimpleNamespace(provider=DESK_PROVIDER, published_at=1))


async def test_concurrent_retry_looks_up_the_receipt_after_the_terms_lock():
    profile, user, resolved, payload, request = route_fakes()
    delivery, _, _ = await decide(FakeDb(), profile, user, resolved, payload.item)
    locked = False

    async def acquire(_db, profile_id):
        nonlocal locked
        assert profile_id == profile.id
        locked = True

    async def winning_receipt(_db, _file, _payload):
        assert locked
        return delivery

    with (
        patch.object(routes, "_operator_profile", AsyncMock(return_value=profile)),
        patch.object(routes.offers, "lock_offer_profile", acquire),
        patch.object(routes, "_desk_decision_by_key", winning_receipt),
        patch.object(routes.offers, "record_desk_decision", AsyncMock()) as record,
    ):
        receipt = await routes.record_desk_offer_decision(profile.id, payload, request, user, FakeDb())
    assert receipt.delivery.id == delivery.id
    record.assert_not_awaited()


def route_fakes():
    profile, user, resolved, ref = file_on_the_desk()
    payload = DeskOfferDecision.model_validate(
        request_body(item={"kind": ref.kind, "term_sheet_id": str(ref.term_sheet_id), "expected_version": 1})
    )
    request = SimpleNamespace(headers={"user-agent": "Made-up browser"}, client=None)
    return profile, user, resolved, payload, request


async def test_the_route_records_once_tells_the_desk_and_answers_with_the_saved_record():
    profile, user, resolved, payload, request = route_fakes()
    delivery, item, _audit = await decide(FakeDb(), profile, user, resolved, payload.item)
    staff = [uuid4(), uuid4()]
    db = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: staff))),
        commit=AsyncMock(),
    )
    with (
        patch.object(routes, "_operator_profile", AsyncMock(return_value=profile)),
        patch.object(routes, "_desk_decision_by_key", AsyncMock(return_value=None)),
        patch.object(routes.offers, "record_desk_decision", AsyncMock(return_value=(delivery, item))) as record,
        patch.object(routes.notifications, "notify_users", AsyncMock()) as notify,
        patch.object(routes, "_load_delivery", AsyncMock(return_value=delivery)),
        patch.object(routes, "_ip", lambda _request: "203.0.113.7"),
    ):
        result = await routes.record_desk_offer_decision(profile.id, payload, request, user, db)
    sent = record.await_args.kwargs
    assert (sent["response"], sent["basis"], sent["ref"]) == ("accepted", "desk_approval", payload.item)
    assert sent["idempotency_key"] == payload.idempotency_key and len(sent["request_fingerprint"]) == 64
    told = notify.await_args.kwargs
    assert told["recipient_ids"] == set(staff) and told["email"] is False
    assert told["title"] == "Financing Terms accepted by desk decision"
    assert told["body"].startswith("Application financing terms v1. Recorded by Sample Underwriter: ")
    db.commit.assert_awaited_once()
    assert result.delivery.origin == "desk_record" and result.item.response_channel == "desk"


async def test_a_repeated_request_answers_with_the_first_record_and_decides_nothing_twice():
    profile, user, resolved, payload, request = route_fakes()
    delivery, _item, _audit = await decide(FakeDb(), profile, user, resolved, payload.item)
    db = SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock())
    with (
        patch.object(routes, "_operator_profile", AsyncMock(return_value=profile)),
        patch.object(routes, "_desk_decision_by_key", AsyncMock(return_value=delivery)),
        patch.object(routes.offers, "record_desk_decision", AsyncMock()) as record,
    ):
        result = await routes.record_desk_offer_decision(profile.id, payload, request, user, db)
    record.assert_not_awaited()
    db.commit.assert_not_awaited()
    assert str(result.delivery.id) == str(delivery.id)

    # Two clicks racing to one key: the loser answers with the winner's record,
    # and never reads the file object again (the rollback has expired it).
    class Expired:
        def __getattr__(self, name):
            raise AssertionError(f"read {name} of the file after the rollback")

    with (
        patch.object(routes, "_operator_profile", AsyncMock(return_value=Expired())),
        patch.object(routes, "_desk_decision_by_key", AsyncMock(side_effect=[None, delivery])),
        patch.object(routes.offers, "record_desk_decision", AsyncMock(side_effect=IntegrityError("", {}, Exception()))),
        patch.object(routes, "_ip", lambda _request: None),
    ):
        raced = await routes.record_desk_offer_decision(profile.id, payload, request, user, db)
    db.rollback.assert_awaited_once()
    assert str(raced.delivery.id) == str(delivery.id)


async def test_a_reused_key_for_another_request_or_file_is_refused():
    profile, user, resolved, payload, _request = route_fakes()
    delivery, _item, _audit = await decide(FakeDb(), profile, user, resolved, payload.item)
    delivery.request_fingerprint = routes._request_fingerprint(payload)

    def db_with(row):
        return SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: row)))

    assert await routes._desk_decision_by_key(db_with(None), profile.id, payload) is None
    assert await routes._desk_decision_by_key(db_with(delivery), profile.id, payload) is delivery
    changed = payload.model_copy(update={"basis": "signed_paperwork"})
    for other_file, body in [(profile.id, changed), (uuid4(), payload)]:
        with pytest.raises(HTTPException) as refused:
            await routes._desk_decision_by_key(db_with(delivery), other_file, body)
        assert refused.value.status_code == 409
    delivery.provider = "gmail"
    with pytest.raises(HTTPException):
        await routes._desk_decision_by_key(db_with(delivery), profile.id, payload)


async def test_closing_reads_a_desk_decision_on_terms_saved_before_coverage_plans_were_frozen():
    profile = SimpleNamespace(id=uuid4(), accepted_terms_ref=None)
    sheet = SimpleNamespace(id=uuid4(), version=3, coverage_plan_snapshot=None)
    seen = []

    async def scalars(statement):
        seen.append(str(statement.compile(dialect=postgresql.dialect())))
        return SimpleNamespace(all=lambda: ["declined"])

    with (
        patch.object(closing, "get_sheet", AsyncMock(return_value=sheet)),
        patch.object(closing, "get_facility", AsyncMock(return_value=None)),
        patch.object(closing, "read_state", lambda *_: {"status": "awaiting_decision", "blockers": []}),
    ):
        _facility, _sheet, state = await closing.context(
            SimpleNamespace(scalars=scalars), profile, closing.CLIENT, sheet.id
        )
    assert state["status"] == "declined"
    where = seen[0]
    assert "application_offer_deliveries.published_at IS NOT NULL OR application_offer_deliveries.provider =" in where
