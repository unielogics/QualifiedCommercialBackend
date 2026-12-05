"""A file's AI review follows the file.

When a file's documents or answers change, the last review is out of date and
(for a document change) hidden, so Live intelligence went blank until someone
pressed Re-run. ``services/auto_review.py`` queues the next review by itself.
These tests pin when it does and, as importantly, when it does not:

* a review that read the file as it stands is up to date, and a review never
  looks like a change to its own inputs;
* a new document, a new reading of one, or a changed answer is a reason, and
  the reason is said in words;
* ten uploads make one review: the file must go quiet and its documents must
  finish being read first;
* one file is reviewed at most every few minutes and a few times a day, the
  same file state at most twice, and all files together within a daily total;
* a closed file, a file with no documents and an MCA refinance held for the
  desk are never reviewed by themselves, and looking at a file never changes it.

The real ORM runs against an on-disk SQLite copy of the schema
(app/tests/_sqlite_schema.py). Every name here is made up.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.models.app_settings import AppSettings
from app.models.application_profile import ApplicationProfile
from app.models.bucket import (
    Bucket,
    BucketActivityLog,
    BucketAIReview,
    BucketFile,
    BucketFileAnalysis,
)
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.routers import dealer_ai_intake as core
from app.schemas.settings import AppSettingsData, AppSettingsUpdate, AutoReviewSettings
from app.services import auto_review
from app.tests._sqlite_schema import sqlite_session, sqlite_template

NOW = datetime(2026, 11, 30, 15, 0, tzinfo=UTC)
#: The real selection, kept before the fixture below stands in for it.
REAL_SOURCE_FILES = auto_review.source_files
QUIET = timedelta(minutes=auto_review.DEFAULT_QUIET_MINUTES)
LONG_AGO = NOW - timedelta(hours=3)


@pytest.fixture(scope="module")
def template_database(tmp_path_factory):
    return sqlite_template(tmp_path_factory, "auto_review")


@pytest.fixture
async def db(template_database, tmp_path):
    async with sqlite_session(template_database, tmp_path) as session:
        yield session


@pytest.fixture(autouse=True)
def _fresh_memory():
    auto_review.forget()
    yield
    auto_review.forget()


@pytest.fixture(autouse=True)
def _own_documents_only(monkeypatch):
    # Which documents a review reads is decided by the financial workspace
    # (current versions, files linked from other rooms). Its own tests cover
    # that; here a file's documents are simply the ones uploaded to its room.
    async def uploaded(_db, intake):
        return [file for file in intake.bucket.files if file.status == "uploaded" and file.deleted_at is None]

    monkeypatch.setattr(auto_review, "source_files", uploaded)


# ── builders ────────────────────────────────────────────────────────────────


async def _file(db, name="Sample Fabrication LLC", *, variant="dealer_gatekeeper_v1", state=None, at=LONG_AGO, **fields):
    room = Bucket(name=f"{name} room")
    db.add(room)
    await db.flush()
    intake = PublicUnderwritingIntake(
        bucket_id=room.id,
        token_hash=uuid.uuid4().hex,
        full_name="Jordan Sample",
        email=f"{uuid.uuid4().hex[:8]}@example.com",
        business_name=name,
        variant=variant,
        status=fields.pop("status", "reviewing"),
        outcome_status=fields.pop("outcome", "submitted"),
        loan_purpose="Working capital",
        requested_loan_amount=fields.pop("requested_loan_amount", 250000),
        intake_state={"messages": [], **(state or {})},
        **fields,
    )
    intake.created_at = at
    intake.updated_at = at
    db.add(intake)
    await db.flush()
    db.add(ApplicationProfile(intake_id=intake.id, primary_bucket_id=room.id, underwriting_status="in_underwriting"))
    await db.flush()
    # Plain ids: the tests reload rows the way the sweep does, which expires these objects.
    return SimpleNamespace(id=intake.id, bucket_id=room.id)


async def _document(db, intake, name="Bank statement June.pdf", *, at=LONG_AGO, read=True, slot=None):
    file = BucketFile(
        bucket_id=intake.bucket_id, file_name=name, s3_key=f"k/{uuid.uuid4().hex}.pdf", status="uploaded",
        requested_document_id=slot,
    )
    file.created_at = at
    file.updated_at = at
    db.add(file)
    await db.flush()
    handle = SimpleNamespace(id=file.id, bucket_id=file.bucket_id, requested_document_id=slot)
    if read:
        await _reading(db, handle, at=at)
    return handle


async def _reading(db, file, *, status="completed", at=LONG_AGO, content=None, classification="bank_statement"):
    row = BucketFileAnalysis(
        bucket_file_id=file.id, bucket_id=file.bucket_id,
        content_hash=content or f"sha:{uuid.uuid4().hex[:20]}", status=status,
        classification=classification if status == "completed" else None,
        analyzed_at=at if status in {"completed", "failed", "skipped"} else None,
    )
    row.created_at = at
    row.updated_at = at
    db.add(row)
    await db.flush()
    return row


async def _loaded(db, intake):
    """The file as the sweep and the endpoint load it."""
    await db.flush()
    db.expire_all()
    return await auto_review.load(db, intake.id)


async def _review(db, intake, *, status="completed", at=LONG_AGO, stamped=True, flags=None, automatic=False):
    """A review of the file as it stands at this moment."""
    row = await _loaded(db, intake)
    stamp = await auto_review.fingerprint(db, row, await auto_review.source_files(db, row))
    review = BucketAIReview(
        bucket_id=intake.bucket_id, status=status,
        context_snapshot={
            "review_type": "dealer_gatekeeper_v1",
            **({auto_review.INPUTS_KEY: stamp} if stamped else {}),
            **({auto_review.MARK_KEY: {"reasons": [], "state": auto_review.state_digest(stamp)}} if automatic else {}),
            **(flags or {}),
        },
        result={"probability_status": "Promising but needs one clarification"} if status == "completed" else None,
        completed_at=at if status in {"completed", "failed"} else None,
    )
    review.created_at = at
    review.updated_at = at
    db.add(review)
    await db.flush()
    return SimpleNamespace(id=review.id, completed_at=at), stamp


async def _line(db, intake, stamp, *, at):
    db.add(
        BucketActivityLog(
            id=uuid.uuid4(), bucket_id=intake.bucket_id, action=auto_review.QUEUED_ACTION,
            actor_name=auto_review.ACTOR_NAME, actor_role="system",
            detail=f"{auto_review.state_digest(stamp)} Review started by itself", created_at=at,
        )
    )
    await db.flush()


async def _standing(db, intake, *, now=NOW, changed_at=LONG_AGO, config=None):
    row = await _loaded(db, intake)
    return await auto_review.check(
        db, row, now=now, config=config or auto_review.Config(), seen=auto_review.Activity(files_at=changed_at)
    )


# ── the fingerprint ─────────────────────────────────────────────────────────


def _answers(**state):
    return SimpleNamespace(
        variant="dealer_gatekeeper_v1", business_name="Sample Fabrication LLC", loan_purpose="Working capital",
        requested_loan_amount=250000, estimated_credit_score=None, asset_rows=[],
        intake_state={"dealer_details": {"owners": 2}, **state},
    )


def test_the_answers_fingerprint_follows_the_answers() -> None:
    base = auto_review.answers_digest(_answers())
    assert auto_review.answers_digest(_answers()) == base
    assert auto_review.answers_digest(_answers(dealer_details={"owners": 3})) != base
    assert auto_review.answers_digest(_answers(desk_facts={"years_in_business": 9})) != base
    assert auto_review.answers_digest(_answers(credit_pull={"fico": 712, "status": "completed"})) != base
    changed = _answers()
    changed.requested_loan_amount = 300000
    assert auto_review.answers_digest(changed) != base


def test_a_review_never_looks_like_a_change_to_its_own_inputs() -> None:
    # Everything a finished review (or the mail that follows it) writes back.
    base = auto_review.answers_digest(_answers())
    after = _answers(
        loan_program_fit={"best": "sba_7a"}, loan_program_fit_request_revision=4,
        super_admin_decision_emails=[{"sent_at": "2026-11-30T15:00:00Z"}],
        mca_refinance_policy={"review_mode": "automated_review"},
        messages=[{"role": "assistant", "content": "Thanks"}],
        resume_email_deliveries=[{"at": "2026-11-30T15:00:00Z"}],
    )
    after.status, after.result_snapshot, after.completed_at = "reviewed", {"probability_status": "x"}, NOW
    assert auto_review.answers_digest(after) == base


def test_empty_answers_read_the_same_as_absent_ones() -> None:
    assert auto_review.answers_digest(_answers(chat_facts=[], desk_facts={})) == auto_review.answers_digest(_answers())


def test_the_documents_fingerprint_follows_the_documents_and_their_checklist_item() -> None:
    first, second, slot = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    file = lambda identifier, item=None: SimpleNamespace(id=identifier, requested_document_id=item)  # noqa: E731
    base = auto_review.documents_digest([file(first), file(second)])
    assert auto_review.documents_digest([file(second), file(first)]) == base  # order is not a change
    assert auto_review.documents_digest([file(first)]) != base
    assert auto_review.documents_digest([file(first), file(second, slot)]) != base


async def test_the_readings_fingerprint_follows_the_latest_finished_reading(db) -> None:
    intake = await _file(db)
    file = await _document(db, intake, read=False)
    unread = await auto_review.readings_digest(db, [file])
    await _reading(db, file, status="pending", content="pending:1", at=NOW - timedelta(hours=2))
    assert await auto_review.readings_digest(db, [file]) == unread  # a reading still to come is not one yet
    await _reading(db, file, content="sha:first", at=NOW - timedelta(hours=1))
    first = await auto_review.readings_digest(db, [file])
    assert first != unread
    assert await auto_review.readings_digest(db, [file]) == first
    await _reading(db, file, content="sha:second", at=NOW - timedelta(minutes=30))
    assert await auto_review.readings_digest(db, [file]) != first


# ── what the review worker records ──────────────────────────────────────────


def test_a_starting_review_keeps_the_answers_that_were_fixed_when_it_was_queued() -> None:
    queued = {auto_review.INPUTS_KEY: {"answers": "fixed when queued"}}
    assert auto_review.started_inputs(queued, _answers()) == {"answers": "fixed when queued"}
    # A review started some other way reads the file as it is now.
    assert auto_review.started_inputs({"review_type": "x"}, _answers()) == {
        "answers": auto_review.answers_digest(_answers())
    }
    # A plain room with no file behind it has no answers to record.
    assert auto_review.started_inputs(None, None) == {}


async def test_a_finished_review_records_everything_it_read_and_the_file_is_then_up_to_date(db) -> None:
    intake = await _file(db)
    await _document(db, intake)
    row = await _loaded(db, intake)
    files = await auto_review.source_files(db, row)

    context = await auto_review.finished_context(
        db, {"review_type": "dealer_gatekeeper_v1", "funding_request_stale": False},
        auto_review.started_inputs(None, row), files,
    )

    assert context["review_type"] == "dealer_gatekeeper_v1" and context["funding_request_stale"] is False
    assert context[auto_review.INPUTS_KEY] == await auto_review.fingerprint(db, row, files)
    review = BucketAIReview(
        bucket_id=intake.bucket_id, status="completed", context_snapshot=context,
        completed_at=NOW - timedelta(minutes=30),
    )
    review.created_at = NOW - timedelta(minutes=31)
    db.add(review)
    assert (await _standing(db, intake)).state == auto_review.CURRENT


async def test_a_review_that_read_documents_for_the_first_time_does_not_owe_itself_a_second_run(db) -> None:
    # The review reads an unread document itself. Its fingerprint is taken
    # after that, so its own reading is not mistaken for a later change.
    intake = await _file(db)
    unread = await _document(db, intake, read=False)
    row = await _loaded(db, intake)
    files = await auto_review.source_files(db, row)
    started = auto_review.started_inputs(None, row)
    await _reading(db, unread, content="sha:read-by-the-review", at=NOW - timedelta(minutes=40))

    context = await auto_review.finished_context(db, {}, started, files)

    review = BucketAIReview(
        bucket_id=intake.bucket_id, status="completed", context_snapshot=context,
        completed_at=NOW - timedelta(minutes=30),
    )
    review.created_at = NOW - timedelta(minutes=45)
    db.add(review)
    assert (await _standing(db, intake)).state == auto_review.CURRENT


async def test_bookkeeping_that_fails_never_costs_the_review(db, monkeypatch, caplog) -> None:
    def broken(_intake):
        raise RuntimeError("answers cannot be read")

    monkeypatch.setattr(auto_review, "answers_digest", broken)
    assert auto_review.started_inputs({"review_type": "x"}, _answers()) == {}

    async def no_readings(_db, _files):
        raise RuntimeError("readings cannot be read")

    monkeypatch.setattr(auto_review, "readings_digest", no_readings)
    context = await auto_review.finished_context(db, {"review_type": "x", auto_review.INPUTS_KEY: {"answers": "a"}}, {"answers": "a"}, [])
    # No half fingerprint is left behind: such a review is simply trusted until flagged.
    assert context == {"review_type": "x"}
    assert "could not fingerprint" in caplog.text


def test_a_review_someone_started_is_always_announced_and_an_automatic_one_only_when_its_verdict_moved() -> None:
    manual, automatic = {"review_type": "x"}, {auto_review.MARK_KEY: {"reasons": []}}
    said = "Promising but needs one clarification"
    last = {"probability_status": said, "_document_versions_stale": True}
    assert auto_review.completion_title(manual, last, said) == f"Review completed: {said}"
    assert auto_review.completion_title(manual, None, "") == "Review completed"
    assert auto_review.completion_title(automatic, last, said) is None
    assert auto_review.completion_title(automatic, last, "Good probability - book call") == (
        "Review updated by itself: Good probability - book call"
    )
    # The first review of a file is news, whoever started it.
    assert auto_review.completion_title(automatic, {}, "Not enough evidence yet") == (
        "Review completed: Not enough evidence yet"
    )


async def test_the_fingerprint_and_the_automatic_mark_never_reach_the_model() -> None:
    import json
    from unittest.mock import AsyncMock, Mock, patch

    from app.services import application_programs, bucket_ai
    from app.tests.test_program_screen_context import _review_fixture

    db, review, _bucket, _intake = _review_fixture(with_intake=True)
    review.context_snapshot = {
        **review.context_snapshot,
        auto_review.MARK_KEY: {"reasons": [auto_review.REASON_DOCUMENTS], "state": "abc"},
        auto_review.INPUTS_KEY: {"answers": "fixed when queued"},
    }
    with patch.object(bucket_ai, "log_bucket_ai_activity", AsyncMock()), patch(
        "app.services.operator_file_links.selected_files_for_intake", AsyncMock(return_value=[])
    ), patch("app.services.document_qualification_review.review_bucket_checks", AsyncMock()), patch.object(
        application_programs, "profile_for_chat_scope", AsyncMock(return_value=None)
    ), patch.object(bucket_ai, "get_client", Mock(return_value=object())), patch.object(
        bucket_ai, "model_light", Mock(return_value="model-light")
    ), patch.object(
        bucket_ai, "tracked_messages_create", AsyncMock(side_effect=RuntimeError("stop before the model"))
    ) as model, patch.object(bucket_ai, "_persist_review_failure", AsyncMock(return_value=review)):
        await bucket_ai.run_bucket_ai_review(db, review.id)

    payload = json.loads(model.await_args.kwargs["messages"][0]["content"][0]["text"])
    assert payload["ai_context"]["review_type"] == "main_street_v1"
    assert auto_review.MARK_KEY not in payload["ai_context"] and auto_review.INPUTS_KEY not in payload["ai_context"]
    assert "fixed when queued" not in json.dumps(payload)


async def test_the_documents_a_review_reads_are_the_uploaded_ones_left_in_the_room(db) -> None:
    # The real selection (the fixture above stands in for it everywhere else).
    intake = await _file(db)
    kept = await _document(db, intake)
    removed = await _document(db, intake, "Removed.pdf")
    (await db.get(BucketFile, removed.id)).deleted_at = NOW
    pending = BucketFile(bucket_id=intake.bucket_id, file_name="Not arrived.pdf", s3_key="k/pending.pdf", status="pending")
    db.add(pending)
    row = await _loaded(db, intake)

    files = await REAL_SOURCE_FILES(db, row)

    assert [file.id for file in files] == [kept.id]


async def test_a_review_that_started_by_itself_never_piles_suggestions_on_ones_still_waiting(db) -> None:
    from app.models.bucket import BucketAIActionItem
    from app.services import bucket_ai

    intake = await _file(db)
    room = await db.get(Bucket, intake.bucket_id)
    automatic = SimpleNamespace(id=uuid.uuid4(), context_snapshot={auto_review.MARK_KEY: {"reasons": []}})
    by_hand = SimpleNamespace(id=uuid.uuid4(), context_snapshot={"review_type": "x"})
    first = {"recommended_next_document_requests": [{"title": "Ask for the 2025 business return", "instructions": "Upload the full return."}]}
    reworded = {"recommended_next_document_requests": [{"title": "Request the 2025 business tax return", "instructions": "Upload the full return."}]}

    # The first set is filed, whoever started the review.
    (filed,) = await bucket_ai._create_review_recommendation_actions(db, bucket=room, review=automatic, result=first)
    assert filed.status == "proposed"
    # While it waits, an automatic review adds nothing, however it words the same advice.
    assert await bucket_ai._create_review_recommendation_actions(db, bucket=room, review=automatic, result=reworded) == []
    # A review a person asked for still files what is new to the queue.
    (asked,) = await bucket_ai._create_review_recommendation_actions(db, bucket=room, review=by_hand, result=reworded)
    assert asked.title == "Request the 2025 business tax return"
    # Once the desk has answered them, the next automatic review may file again.
    for item in (await db.execute(select(BucketAIActionItem).where(BucketAIActionItem.bucket_id == room.id))).scalars():
        item.status = "rejected"
    await db.flush()
    again = {"recommended_next_document_requests": [{"title": "Ask for the debt schedule", "instructions": "Upload it."}]}
    assert len(await bucket_ai._create_review_recommendation_actions(db, bucket=room, review=automatic, result=again)) == 1


# ── where one file stands ───────────────────────────────────────────────────


async def test_a_file_with_documents_and_no_review_is_reviewed_once_it_has_gone_quiet(db) -> None:
    intake = await _file(db)
    await _document(db, intake)

    waiting = await _standing(db, intake, changed_at=NOW - timedelta(seconds=30))
    assert waiting.state == auto_review.WAITING
    assert waiting.starts_at == NOW - timedelta(seconds=30) + QUIET
    assert waiting.reasons == [auto_review.REASON_FIRST]

    due = await _standing(db, intake, changed_at=NOW - QUIET)
    assert due.state == auto_review.DUE
    assert due.message == "The file has documents and has not been reviewed yet. A new review is starting."


async def test_a_review_that_read_the_file_as_it_stands_is_up_to_date(db) -> None:
    intake = await _file(db)
    await _document(db, intake)
    review, _ = await _review(db, intake, at=NOW - timedelta(hours=1))

    standing = await _standing(db, intake)

    assert standing.state == auto_review.CURRENT
    assert standing.reasons == []
    assert standing.reviewed_at == review.completed_at


async def test_a_new_document_a_new_reading_and_a_changed_answer_are_each_a_reason(db) -> None:
    intake = await _file(db)
    first = await _document(db, intake)
    await _review(db, intake)

    await _document(db, intake, "Tax return 2025.pdf")
    assert (await _standing(db, intake)).reasons == [auto_review.REASON_DOCUMENTS, auto_review.REASON_READINGS]

    await _review(db, intake, at=NOW - timedelta(hours=2))
    assert (await _standing(db, intake)).state == auto_review.CURRENT

    await _reading(db, first, content="sha:read-again", at=NOW - timedelta(hours=1))
    assert (await _standing(db, intake)).reasons == [auto_review.REASON_READINGS]

    await _review(db, intake, at=NOW - timedelta(minutes=50))
    row = await db.get(PublicUnderwritingIntake, intake.id)
    row.intake_state = {**row.intake_state, "desk_facts": {"years_in_business": 9}}
    standing = await _standing(db, intake)
    assert standing.reasons == [auto_review.REASON_ANSWERS]
    assert standing.state == auto_review.DUE
    assert standing.message == "The file's answers changed. A new review is starting."


async def test_a_removed_document_is_a_reason(db) -> None:
    intake = await _file(db)
    await _document(db, intake)
    extra = await _document(db, intake, "Duplicate.pdf")
    await _review(db, intake)

    (await db.get(BucketFile, extra.id)).deleted_at = NOW - timedelta(hours=1)

    assert auto_review.REASON_DOCUMENTS in (await _standing(db, intake)).reasons


async def test_a_review_flagged_out_of_date_is_owed_again_whatever_its_fingerprint(db) -> None:
    intake = await _file(db)
    await _document(db, intake)
    await _review(db, intake, flags={"funding_request_stale": True})

    standing = await _standing(db, intake)

    assert standing.state == auto_review.DUE
    assert standing.reasons == [auto_review.REASON_REQUEST]
    assert standing.reviewed_at is None  # a flagged review is not shown, so there is nothing to date


async def test_a_review_from_before_fingerprints_is_trusted_until_something_flags_it(db) -> None:
    intake = await _file(db)
    await _document(db, intake)
    await _review(db, intake, stamped=False)
    assert (await _standing(db, intake)).state == auto_review.CURRENT

    other = await _file(db, "Example Freight LLC")
    await _document(db, other)
    await _review(db, other, stamped=False, flags={"document_versions_stale": True})
    assert (await _standing(db, other)).reasons == [auto_review.REASON_DOCUMENTS]


async def test_documents_still_being_read_hold_the_review_back_but_not_for_ever(db) -> None:
    intake = await _file(db)
    await _document(db, intake)
    unread = await _document(db, intake, "Tax return 2025.pdf", read=False)
    await _reading(db, unread, status="pending", content="pending:tax", at=NOW - timedelta(minutes=5))

    reading = await _standing(db, intake, changed_at=NOW - timedelta(minutes=5))
    assert reading.state == auto_review.READING
    assert reading.starts_at is None

    assert (await _standing(db, intake, changed_at=NOW - auto_review.MAX_READING_WAIT)).state == auto_review.DUE


async def test_a_placeholder_the_reader_already_took_does_not_count_as_still_reading(db) -> None:
    intake = await _file(db)
    file = await _document(db, intake)
    await _reading(db, file, status="pending", content="consumed:abc", at=NOW - timedelta(minutes=5))

    assert (await _standing(db, intake, changed_at=NOW - timedelta(minutes=5))).state == auto_review.DUE


async def test_a_review_in_flight_is_reported_and_nothing_else_is_asked(db) -> None:
    intake = await _file(db)
    await _document(db, intake)
    running = BucketAIReview(
        bucket_id=intake.bucket_id, status="running", context_snapshot={},
        progress={"stage": "analyzing", "label": "Analyzing Bank statement June.pdf…", "percent": 40},
    )
    running.created_at = NOW - timedelta(seconds=20)
    db.add(running)
    await db.flush()
    running_id = running.id

    standing = await _standing(db, intake)

    assert standing.state == auto_review.RUNNING
    assert standing.review_id == running_id
    assert standing.progress["percent"] == 40


async def test_closed_files_and_files_without_documents_are_left_alone(db) -> None:
    lost = await _file(db, "Example Freight LLC", status="closed_lost", outcome="closed")
    await _document(db, lost)
    assert (await _standing(db, lost)).state == auto_review.CLOSED

    empty = await _file(db, "Sample Diner LLC")
    standing = await _standing(db, empty)
    assert standing.state == auto_review.EMPTY
    assert standing.message == "No documents yet. The review starts by itself once documents arrive."


async def test_an_mca_refinance_held_for_the_desk_is_never_reviewed_by_itself_and_looking_changes_nothing(db) -> None:
    intake = await _file(
        db, "Sample Diner LLC", variant="mca_refi_v1",
        state={"mca_qualification": {"active_mca_count": 4, "requested_amount": 200000}},
    )
    await _document(db, intake)
    await db.commit()
    before = dict((await db.get(PublicUnderwritingIntake, intake.id)).intake_state)

    standing = await _standing(db, intake, changed_at=LONG_AGO)

    assert standing.state == auto_review.BLOCKED
    assert standing.message == (
        "Automatic review is off for this file because it has more than 2 active MCAs. "
        "Under the MCA refinance rules the desk reviews it by hand."
    )
    # The desk's hold is written by the routes that decide it, never by a look.
    assert not db.dirty
    assert dict((await db.get(PublicUnderwritingIntake, intake.id)).intake_state) == before


async def test_a_kind_of_file_with_no_review_context_of_its_own_is_left_to_the_desk(db) -> None:
    # A foreclosure rescue would be reviewed with the dealer's questions.
    rescue = await _file(db, "Example Holdings LLC", variant="commercial_foreclosure_bailout_v1")
    await _document(db, rescue)
    await db.commit()

    assert (await _standing(db, rescue)).state == auto_review.OFF
    assert (await auto_review.sweep(db, now=NOW)) == {"looked_at": 0, "queued": 0, "waiting": 0}
    assert await _reviews_of(db, rescue) == []


async def test_an_mca_refinance_says_which_rule_holds_it_and_one_missing_an_answer_only_waits(db) -> None:
    over = await _file(
        db, "Example Freight LLC", variant="mca_refi_v1",
        state={"mca_qualification": {"active_mca_count": 1, "requested_amount": 500000, "requested_term_months": 180}},
    )
    await _document(db, over)
    held = await _standing(db, over)
    assert held.state == auto_review.BLOCKED
    assert held.reasons == [
        "the amount is above the program's $350,000 maximum",
        "the term is longer than the program's 10 years",
    ]

    unanswered = await _file(db, "Sample Diner LLC", variant="mca_refi_v1", requested_loan_amount=None)
    await _document(db, unanswered)
    waiting = await _standing(db, unanswered)
    assert waiting.state == auto_review.NEEDS_ANSWERS
    assert waiting.message == (
        "Confirm the number of active MCAs and the requested amount on this file. "
        "The review starts by itself once that is done."
    )

    # Once the answers are on the file it is an ordinary file again.
    row = await db.get(PublicUnderwritingIntake, unanswered.id)
    row.intake_state = {**row.intake_state, "mca_qualification": {"active_mca_count": 2, "requested_amount": 150000}}
    assert (await _standing(db, unanswered)).state == auto_review.DUE


async def test_one_file_is_reviewed_at_most_every_few_minutes_and_a_few_times_a_day(db) -> None:
    intake = await _file(db)
    await _document(db, intake)
    row = await _loaded(db, intake)
    stamp = await auto_review.fingerprint(db, row, await auto_review.source_files(db, row))
    other = {**stamp, "answers": "an earlier state of the file"}

    # One automatic review four minutes ago: the next waits out the interval.
    await _line(db, intake, other, at=NOW - timedelta(minutes=4))
    waiting = await _standing(db, intake)
    assert waiting.state == auto_review.WAITING
    assert waiting.starts_at == NOW - timedelta(minutes=4) + timedelta(minutes=auto_review.DEFAULT_MIN_INTERVAL_MINUTES)

    # The day's limit for one file.
    for hour in range(1, auto_review.DEFAULT_DAILY_LIMIT):
        await _line(db, intake, other, at=NOW - timedelta(hours=hour))
    paused = await _standing(db, intake)
    assert paused.state == auto_review.PAUSED
    assert f"reviewed {auto_review.DEFAULT_DAILY_LIMIT} times in the last day" in paused.message

    # Lines older than a day no longer count.
    assert (await _standing(db, intake, now=NOW + timedelta(hours=25), changed_at=LONG_AGO)).state == auto_review.DUE


async def test_the_same_file_state_is_tried_twice_and_then_waits_for_a_person(db) -> None:
    intake = await _file(db)
    await _document(db, intake)
    row = await _loaded(db, intake)
    stamp = await auto_review.fingerprint(db, row, await auto_review.source_files(db, row))
    await _line(db, intake, stamp, at=NOW - timedelta(hours=2))
    assert (await _standing(db, intake)).state == auto_review.DUE  # a second try is allowed

    await _line(db, intake, stamp, at=NOW - timedelta(hours=1))
    paused = await _standing(db, intake)
    assert paused.state == auto_review.PAUSED
    assert "ran twice on the file as it stands" in paused.message

    # Any change to the file is a new state, and the count starts again.
    await _document(db, intake, "Tax return 2025.pdf")
    assert (await _standing(db, intake)).state == auto_review.DUE


async def test_a_failed_review_is_tried_again(db) -> None:
    intake = await _file(db)
    await _document(db, intake)
    await _review(db, intake, status="failed")

    standing = await _standing(db, intake)

    assert standing.state == auto_review.DUE
    assert standing.reasons == [auto_review.REASON_RETRY]


async def test_switched_off_in_settings_nothing_is_looked_at(db) -> None:
    intake = await _file(db)
    await _document(db, intake)
    db.add(AppSettings(singleton=True, data={auto_review.SETTINGS_KEY: {"enabled": False}}))
    await db.flush()

    standing = await auto_review.check(db, await _loaded(db, intake), now=NOW)
    assert standing.state == auto_review.OFF
    assert await auto_review.sweep(db, now=NOW) == {"looked_at": 0, "queued": 0, "waiting": 0}


async def test_while_ai_is_paused_in_settings_no_review_is_queued_to_fail(db) -> None:
    intake = await _file(db)
    await _document(db, intake)
    db.add(AppSettings(singleton=True, data={"ai_spend": {"master_enabled": True, "document_scanning_enabled": False}}))
    await db.flush()

    standing = await auto_review.check(db, await _loaded(db, intake), now=NOW)

    assert standing.state == auto_review.OFF
    assert standing.message.startswith("AI is paused in Settings (AI spend)")
    assert (await auto_review.sweep(db, now=NOW))["queued"] == 0
    # Switches that are simply absent mean on.
    assert (await auto_review.load_config(db)).enabled is False
    row = (await db.execute(select(AppSettings))).scalar_one()
    row.data = {"ai_spend": {"daily_warning_usd": 10}}
    await db.flush()
    assert (await auto_review.load_config(db)).enabled is True


# ── the endpoints the panels ask ────────────────────────────────────────────


async def test_the_desk_endpoint_reports_the_standing_and_hides_archived_files(db) -> None:
    from fastapi import HTTPException

    from app.enums import Role

    intake = await _file(db)
    await _document(db, intake)
    await _review(db, intake, at=NOW - timedelta(hours=1))
    await db.commit()
    desk = SimpleNamespace(id=uuid.uuid4(), role=Role.LOAN_EXEC)

    standing = await core.dealer_ai_lead_review_standing(intake.id, user=desk, db=db)

    assert standing.state == auto_review.CURRENT and standing.reviewed_at is not None
    assert not db.dirty and not db.new  # asking never writes

    with pytest.raises(HTTPException) as refused:
        await core.dealer_ai_lead_review_standing(intake.id, user=SimpleNamespace(id=uuid.uuid4(), role=Role.CLIENT), db=db)
    assert refused.value.status_code == 403
    (await db.get(Bucket, intake.bucket_id)).archived_at = NOW
    await db.flush()
    for missing in (intake.id, uuid.uuid4()):
        with pytest.raises(HTTPException) as gone:
            await core.dealer_ai_lead_review_standing(missing, user=desk, db=db)
        assert gone.value.status_code == 404


async def test_a_partner_can_ask_about_their_own_file_only(db, monkeypatch) -> None:
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from app.enums import Role
    from app.routers.dealer_ai_intake_routes import broker
    from app.services import partner_workspace

    monkeypatch.setattr(core, "_require_dealer_partner", AsyncMock())
    partner, stranger = (SimpleNamespace(id=uuid.uuid4(), role=Role.DEALER_PARTNER) for _ in range(2))
    # This fixture pins the review-standing route, not agreement/grant storage.
    # Real firm ownership and authority are covered in partner-client security
    # tests. Keep the dependency scoped rather than granting every caller.
    access = AsyncMock(side_effect=lambda _db, item, user: item.broker_id == user.id)
    grant = AsyncMock()
    monkeypatch.setattr(partner_workspace, "allowed", access)
    monkeypatch.setattr(broker, "_require_authority", grant)
    intake = await _file(db, broker_id=partner.id)
    await db.commit()

    standing = await core.broker_dealer_lead_review_standing(intake.id, user=partner, db=db)
    assert standing.state == auto_review.EMPTY

    with pytest.raises(HTTPException) as hidden:
        await core.broker_dealer_lead_review_standing(intake.id, user=stranger, db=db)
    assert hidden.value.status_code == 404
    assert [call.args[2] for call in access.await_args_list] == [partner, stranger]
    grant.assert_awaited_once()
    assert grant.await_args.args[1].id == intake.id
    assert grant.await_args.args[2:] == (partner, "view_financial_documents")


# ── settings ────────────────────────────────────────────────────────────────


def test_settings_read_with_defaults_and_refuse_values_out_of_range() -> None:
    assert auto_review.config_from(None) == auto_review.Config()
    custom = auto_review.config_from({"enabled": False, "quiet_minutes": 5, "min_interval_minutes": 30, "daily_limit": 4, "daily_total_limit": 50})
    assert custom == auto_review.Config(False, timedelta(minutes=5), timedelta(minutes=30), 4, 50)
    # A hand-edited value that makes no sense falls back; it never stops the sweep.
    assert auto_review.config_from({"enabled": "yes", "quiet_minutes": 0, "daily_limit": True, "min_interval_minutes": "ten"}) == auto_review.Config()


def test_the_settings_page_can_read_and_change_the_section() -> None:
    assert AppSettingsData().auto_review == AutoReviewSettings()
    assert AutoReviewSettings().model_dump() == {
        "enabled": True, "quiet_minutes": auto_review.DEFAULT_QUIET_MINUTES,
        "min_interval_minutes": auto_review.DEFAULT_MIN_INTERVAL_MINUTES,
        "daily_limit": auto_review.DEFAULT_DAILY_LIMIT, "daily_total_limit": auto_review.DEFAULT_DAILY_TOTAL_LIMIT,
    }
    update = AppSettingsUpdate(auto_review={"enabled": False, "quiet_minutes": 3})
    assert update.auto_review.enabled is False and update.auto_review.quiet_minutes == 3
    with pytest.raises(ValueError):
        AutoReviewSettings(quiet_minutes=0)


# ── the sweep ───────────────────────────────────────────────────────────────


async def _reviews_of(db, intake):
    return list(
        (await db.execute(select(BucketAIReview).where(BucketAIReview.bucket_id == intake.bucket_id))).scalars()
    )


async def test_the_sweep_queues_one_review_for_a_changed_file_marks_it_and_says_why(db) -> None:
    intake = await _file(db)
    await _document(db, intake)
    await db.commit()

    report = await auto_review.sweep(db, now=NOW)

    assert report == {"looked_at": 1, "queued": 1, "waiting": 0}
    answers_now = auto_review.answers_digest(await _loaded(db, intake))
    [review] = await _reviews_of(db, intake)
    assert review.status == "queued" and review.requested_by_user_id is None
    mark = review.context_snapshot[auto_review.MARK_KEY]
    assert mark["reasons"] == [auto_review.REASON_FIRST]
    # The answers it will read are fixed at the moment it is queued.
    assert review.context_snapshot[auto_review.INPUTS_KEY] == {"answers": answers_now}
    # None of the bookkeeping is written to the room's own AI context, where
    # the next review would inherit it.
    room = await db.get(Bucket, intake.bucket_id)
    assert auto_review.MARK_KEY not in room.ai_context and auto_review.INPUTS_KEY not in room.ai_context
    line = (
        await db.execute(select(BucketActivityLog).where(BucketActivityLog.action == auto_review.QUEUED_ACTION))
    ).scalar_one()
    assert line.actor_name == auto_review.ACTOR_NAME and line.actor_role == "system" and line.actor_user_id is None
    assert line.target_id == str(review.id)
    assert line.detail == (
        f"{mark['state']} Review started by itself: the file has documents and has not been reviewed yet"
    )


async def test_the_sweep_never_queues_a_second_review_while_one_is_waiting_or_running(db) -> None:
    intake = await _file(db)
    await _document(db, intake)
    await db.commit()

    assert (await auto_review.sweep(db, now=NOW))["queued"] == 1
    assert await auto_review.sweep(db, now=NOW + timedelta(minutes=1)) == {"looked_at": 0, "queued": 0, "waiting": 0}
    assert len(await _reviews_of(db, intake)) == 1


async def test_the_sweep_leaves_alone_files_nobody_has_touched_lately(db) -> None:
    old = NOW - auto_review.RECENT - timedelta(hours=1)
    intake = await _file(db, at=old)
    await _document(db, intake, at=old)
    await db.commit()

    assert await auto_review.sweep(db, now=NOW) == {"looked_at": 0, "queued": 0, "waiting": 0}
    assert await _reviews_of(db, intake) == []


async def test_the_sweep_skips_closed_files_and_held_mca_files(db) -> None:
    lost = await _file(db, "Example Freight LLC", status="closed_lost", outcome="closed")
    await _document(db, lost)
    held = await _file(
        db, "Sample Diner LLC", variant="mca_refi_v1",
        state={"mca_qualification": {"active_mca_count": 4, "requested_amount": 200000}},
    )
    await _document(db, held)
    await db.commit()

    report = await auto_review.sweep(db, now=NOW)

    assert report["queued"] == 0
    assert await _reviews_of(db, lost) == [] and await _reviews_of(db, held) == []


async def test_all_files_together_stay_within_the_daily_total(db) -> None:
    db.add(AppSettings(singleton=True, data={auto_review.SETTINGS_KEY: {"daily_total_limit": 1}}))
    first = await _file(db, "Sample Fabrication LLC")
    await _document(db, first)
    second = await _file(db, "Example Freight LLC")
    await _document(db, second)
    await db.commit()

    report = await auto_review.sweep(db, now=NOW)

    assert report["queued"] == 1
    assert len(await _reviews_of(db, first)) + len(await _reviews_of(db, second)) == 1


async def test_a_settled_file_is_not_looked_at_again_until_it_changes(db) -> None:
    intake = await _file(db)
    await _document(db, intake)
    await _review(db, intake)
    await db.commit()

    assert (await auto_review.sweep(db, now=NOW))["looked_at"] == 1  # found up to date
    assert (await auto_review.sweep(db, now=NOW + timedelta(minutes=1)))["looked_at"] == 0

    added = await _document(db, intake, "Tax return 2025.pdf", at=NOW)
    await db.commit()
    report = await auto_review.sweep(db, now=NOW + timedelta(minutes=5))
    assert report == {"looked_at": 1, "queued": 1, "waiting": 0}
    assert added.id is not None


async def test_a_file_waiting_out_its_quiet_time_is_looked_at_again_next_minute(db) -> None:
    intake = await _file(db, at=NOW)
    await _document(db, intake, at=NOW)
    await db.commit()

    assert await auto_review.sweep(db, now=NOW + timedelta(seconds=30)) == {"looked_at": 1, "queued": 0, "waiting": 1}
    assert (await auto_review.sweep(db, now=NOW + QUIET + timedelta(seconds=1)))["queued"] == 1


async def test_one_file_that_cannot_be_looked_at_does_not_stop_the_others(db, monkeypatch, caplog) -> None:
    broken = await _file(db, "Example Freight LLC", at=NOW - timedelta(hours=1))
    await _document(db, broken)
    fine = await _file(db, "Sample Fabrication LLC", at=NOW - timedelta(hours=2))
    await _document(db, fine)
    await db.commit()
    broken_id = broken.id
    real = auto_review.check

    async def check(db, intake, **options):
        if intake.id == broken_id:
            raise RuntimeError("this file cannot be read")
        return await real(db, intake, **options)

    monkeypatch.setattr(auto_review, "check", check)

    report = await auto_review.sweep(db, now=NOW)

    assert report["queued"] == 1
    assert len(await _reviews_of(db, fine)) == 1
    assert caplog.text.count("could not look at intake") == 1
    # The same failure is not logged again every minute: only when the file next changes.
    await auto_review.sweep(db, now=NOW + timedelta(minutes=1))
    assert caplog.text.count("could not look at intake") == 1
