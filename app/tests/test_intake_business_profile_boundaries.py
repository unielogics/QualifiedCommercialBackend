"""Required business answers apply to new operating-business files, never to
historical edits, and never to a real-estate file, which states its property."""

from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.routers import dealer_ai_intake as core
from app.routers.foreclosure_rescue import ForeclosureRescueIntakeCreate
from app.services import business_profile, subject_property
from app.services.business_profile import PROFILE_FIELDS
from app.tests._business_profile_fixture import BUSINESS_PROFILE

#: One file type each: the business answers are required fields of the model.
BUSINESS_MODELS = [core.DealerIntakeStart, core.McaRefiStart, core.CapitalReadinessClaimRequest, ForeclosureRescueIntakeCreate]
#: The file type is a value inside the payload, so the rule is a validator and
#: the fields stay optional: a real-estate file leaves them out.
VARIANT_MODELS = [core.AdminLeadCreate, core.BrokerLeadCreate, core.AdminLeadFromBucketCreate]
MODELS = [*BUSINESS_MODELS, *VARIANT_MODELS, core.FundingReviewStart]
CONTACT = {"full_name": "Example Owner", "email": "owner@example.com", "phone": "2025550123", "secure_room_pin": "729518"}
PROPERTY = "12 Sample Street, Tampa, FL 33602"


@pytest.mark.parametrize("model", BUSINESS_MODELS)
def test_every_operating_business_start_requires_all_business_profile_answers(model):
    assert all(model.model_fields[key].is_required() for key in PROFILE_FIELDS)
    for values in ({}, {key: "  " for key in PROFILE_FIELDS}):
        with pytest.raises(ValidationError) as error:
            model.model_validate(values)
        errors = {item["loc"][0] for item in error.value.errors()}
        assert set(PROFILE_FIELDS) <= errors


@pytest.mark.parametrize("model", VARIANT_MODELS)
@pytest.mark.parametrize("variant", ["dealer", "main_street", "mca_refinance"])
def test_every_staff_or_partner_completed_business_file_requires_all_business_profile_answers(model, variant):
    # Operator completion still requires every business answer; the staff
    # invitation mode intentionally defers them to the applicant.
    for values in ({}, {key: "  " for key in PROFILE_FIELDS}):
        with pytest.raises(ValidationError) as error:
            model.model_validate({**values, **CONTACT, "variant": variant})
        errors = {item["loc"][0] for item in error.value.errors()}
        assert set(PROFILE_FIELDS) <= errors


@pytest.mark.parametrize("key", PROFILE_FIELDS)
def test_operator_boundary_cannot_be_bypassed_by_omitting_a_single_business_fact(key):
    values = {**BUSINESS_PROFILE, "full_name": "Owner", "email": "owner@example.com", "phone": "2025550123", "secure_room_pin": "729518"}
    values.pop(key)
    with pytest.raises(ValidationError):
        core.AdminLeadCreate.model_validate(values)
    invited = core.AdminLeadCreate.model_validate({**values, "application_completion": "client"})
    assert getattr(invited, key) is None
    # A partner states the answers however the file is completed afterwards.
    with pytest.raises(ValidationError):
        core.BrokerLeadCreate.model_validate({**values, "application_completion": "client"})


@pytest.mark.parametrize("model", [model for model in MODELS if model is not ForeclosureRescueIntakeCreate])
def test_complete_explicit_profile_is_accepted_by_all_create_variants(model):
    row = model.model_validate({
        **BUSINESS_PROFILE, "full_name": "Example Owner", "business_name": "Example Services LLC",
        "email": "owner@example.com", "phone": "2025550123", "secure_room_pin": "729518",
        "terms_accepted": True, "privacy_accepted": True, "idempotency_key": uuid4(),
        "capital_readiness_diagnostic": {
            "version": 1, "source": "capital_readiness_diagnostic", "verification_status": "self_reported_unverified",
            "locale": "en", "answers": {"businessType": "main_street"},
            "result": {"band": "insufficient", "score": 0, "coverage": 0},
        },
    })
    assert row.industry == "other"
    assert row.business_website == "N/A"
    assert row.business_state == "NJ" and row.business_zip == "07102"


def test_contact_correction_remains_partial_for_files_created_before_these_questions():
    assert core.AdminLeadContactUpdate(email="corrected@example.com").model_dump(exclude_unset=True) == {"email": "corrected@example.com"}
    assert core.AdminLeadContactUpdate(business_city=None).model_dump(exclude_unset=True) == {"business_city": None}
    for key in PROFILE_FIELDS:
        assert not core.AdminLeadContactUpdate.model_fields[key].is_required()
        assert not core.DealerIntakeRead.model_fields[key].is_required()


def test_business_address_is_not_replaced_by_target_property_address():
    row = core.FundingReviewStart(**BUSINESS_PROFILE, full_name="Example Owner", email="owner@example.com", phone="2025550123", target_property_address="987 Collateral Avenue, Tampa, FL")
    assert row.business_street == "123 Example Road"
    assert row.business_city == "Newark" and row.business_state == "NJ"
    assert row.target_property_address == "987 Collateral Avenue, Tampa, FL"


# --- real estate: a property, not a business profile -----------------------------------------


def test_only_real_estate_is_exempt_from_the_business_profile():
    for kind in ("real_estate", "real_estate_dscr_v1", " Real_Estate "):
        assert business_profile.applies_to(kind) is False
    for kind in ("dealer", "main_street", "mca", "mca_refinance", "foreclosure_rescue", "dealer_gatekeeper_v1", "", None):
        assert business_profile.applies_to(kind) is True


@pytest.mark.parametrize("model", VARIANT_MODELS)
def test_a_real_estate_file_states_its_property_and_no_business_profile(model):
    row = model.model_validate({**CONTACT, "variant": "real_estate", "target_property_address": f"  {PROPERTY.replace(' Sample', '   Sample')}  "})
    assert row.target_property_address == PROPERTY
    assert all(getattr(row, key) is None for key in PROFILE_FIELDS)
    assert row.business_phone is None and row.employee_count is None


@pytest.mark.parametrize("model", VARIANT_MODELS)
@pytest.mark.parametrize("address", [None, "", "   "])
def test_a_real_estate_file_without_its_property_is_refused_on_that_field(model, address):
    values = {**CONTACT, "variant": "real_estate"} if address is None else {**CONTACT, "variant": "real_estate", "target_property_address": address}
    with pytest.raises(ValidationError) as error:
        model.model_validate(values)
    problems = error.value.errors()
    # One plain sentence on the property field, and no business answer is asked for.
    assert [item["loc"] for item in problems] == [("target_property_address",)]
    assert problems[0]["msg"] == subject_property.REQUIRED_MESSAGE
    assert problems[0]["type"] == "property_address_required"


@pytest.mark.parametrize("model", VARIANT_MODELS)
def test_business_answers_sent_with_a_real_estate_file_are_checked_and_kept(model):
    row = model.model_validate({**CONTACT, **BUSINESS_PROFILE, "variant": "real_estate", "target_property_address": PROPERTY})
    assert row.business_street == "123 Example Road" and row.industry == "other"
    with pytest.raises(ValidationError):
        model.model_validate({**CONTACT, "variant": "real_estate", "target_property_address": PROPERTY, "business_state": "ZZ"})
    with pytest.raises(ValidationError):
        model.model_validate({**CONTACT, "variant": "real_estate", "target_property_address": PROPERTY, "business_phone": "Jordan Sample"})


def test_a_staff_invitation_leaves_the_property_to_the_client_and_a_referral_does_not():
    invited = core.AdminLeadCreate.model_validate({**CONTACT, "variant": "real_estate", "application_completion": "client"})
    assert invited.target_property_address is None
    with pytest.raises(ValidationError) as error:
        core.BrokerLeadCreate.model_validate({**CONTACT, "variant": "real_estate", "application_completion": "client"})
    assert error.value.errors()[0]["loc"] == ("target_property_address",)


def test_adopting_an_existing_record_never_demands_a_property_address():
    adopted = business_profile._legacy_adapter(core.AdminLeadCreate, **CONTACT, variant="real_estate")
    assert adopted.target_property_address is None and adopted.business_street is None
    assert business_profile._legacy_adapter(core.FundingReviewStart, full_name="Example Owner", email="owner@example.com", phone="2025550123").target_property_address is None


def test_the_public_real_estate_start_asks_for_no_business_answer():
    assert not any(core.FundingReviewStart.model_fields[key].is_required() for key in PROFILE_FIELDS)
    row = core.FundingReviewStart(full_name="Example Owner", email="owner@example.com", phone="2025550123")
    assert all(getattr(row, key) is None for key in PROFILE_FIELDS)
    # The property is asked for and, at this first step, may still be unknown.
    assert row.target_property_address is None
    assert core.FundingReviewStart(full_name="Example Owner", email="owner@example.com", phone="2025550123", target_property_address="   ").target_property_address is None
    # Whatever is sent is still checked on the way in.
    with pytest.raises(ValidationError):
        core.FundingReviewStart(full_name="Example Owner", email="owner@example.com", phone="2025550123", business_phone="Example Owner")


def test_the_desk_can_set_or_clear_the_property_address_in_a_contact_correction():
    assert core.AdminLeadContactUpdate(target_property_address=f" {PROPERTY} ").model_dump(exclude_unset=True) == {"target_property_address": PROPERTY}
    assert core.AdminLeadContactUpdate(target_property_address="").model_dump(exclude_unset=True) == {"target_property_address": None}
    assert not core.DealerIntakeRead.model_fields["target_property_address"].is_required()
