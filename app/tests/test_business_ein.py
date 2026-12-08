"""Fictional, database-free business EIN projection contracts."""
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.services.business_ein import normalize_ein, project

BUSINESS = "Example Fabrication LLC"
EIN = "12-3456789"
OTHER_EIN = "98-7654321"


def manual(value, **changes):
    fields = dict(
        id=uuid4(), field_key="business_ein", extraction_method="staff_manual",
        status="accepted", value={"value": value},
    )
    return SimpleNamespace(**{**fields, **changes})


def source(payload=None, *, name=BUSINESS, ein=EIN, file_changes=None, analysis_changes=None):
    file = SimpleNamespace(
        id=uuid4(), file_name="Example Fabrication business return.pdf", content_hash="a" * 64,
        deleted_at=None, status="uploaded", document_version_status="current", is_current_document_version=True,
    )
    for key, value in (file_changes or {}).items():
        setattr(file, key, value)
    analysis = SimpleNamespace(
        id=uuid4(), status="completed", content_hash=file.content_hash,
        analysis=deepcopy(payload if payload is not None else {
            "business_identity": {"legal_name": name, "ein": ein},
        }),
    )
    for key, value in (analysis_changes or {}).items():
        setattr(analysis, key, value)
    return file, analysis


@pytest.mark.parametrize("value", ["123456789", EIN, " \t12-3456789\r\n"])
def test_normalize_ein_accepts_only_supported_text_forms(value):
    assert normalize_ein(value) == EIN


@pytest.mark.parametrize("value", [None, "", " \t\r\n"])
def test_normalize_ein_blank_values_explicitly_clear(value):
    assert normalize_ein(value) is None


def test_normalize_ein_preserves_leading_zeroes():
    assert normalize_ein("001234567") == "00-1234567"


@pytest.mark.parametrize("value", [
    True, False, 123456789, 123456789.0, [], {}, "12345678", "1234567890",
    "1-23456789", "123-456789", "12 3456789", "12-345-6789", "12–3456789",
    "EIN 12-3456789", "12-3456789.", "XX-XXX6789", "**-***6789", "000000000", "00-0000000",
    "١٢٣٤٥٦٧٨٩", "１２３４５６７８９",
])
def test_normalize_ein_rejects_invalid_partial_and_non_ascii_identifiers(value):
    with pytest.raises(ValueError):
        normalize_ein(value)


@pytest.mark.parametrize("payload", [
    {"business_identity": {"legal_name": BUSINESS, "ein": "123456789"}},
    {"profile_facts": {"legal_entity_name": {"value": BUSINESS}, "ein": {"value": EIN}}},
    {"profile_facts": {"legal_entity_name": {"value": BUSINESS}, "business_ein": {"value": EIN}}},
    {"key_facts": {"business_name": BUSINESS, "ein": EIN}},
    {"key_facts": {"business_name": BUSINESS, "business_ein": EIN}},
    {"key_facts": {"entity_name": BUSINESS, "ein": EIN}},
    {"key_facts": {"entity_name": BUSINESS, "business_ein": EIN}},
])
def test_matching_business_ein_is_projected_from_supported_payloads(payload):
    result = project(BUSINESS, [], [source(payload)])
    assert result.ein == EIN
    assert result.source == "file"
    assert result.source_label
    assert result.conflict is False


def test_business_matching_normalizes_punctuation_case_and_legal_suffix():
    result = project(BUSINESS, [], [source(name="EXAMPLE FABRICATION, L.L.C.")])
    assert result.ein == EIN
    assert result.conflict is False


@pytest.mark.parametrize("expected,observed", [
    (BUSINESS, "Other Fictional Fabrication LLC"),
    ("AB C LLC", "A BC LLC"),
    ("A and B LLC", "A B LLC"),
    (BUSINESS, None), (None, BUSINESS), ("", BUSINESS), ("  ", BUSINESS),
])
def test_business_ein_requires_a_known_exact_normalized_business(expected, observed):
    result = project(expected, [], [source(name=observed)])
    assert result.ein is None
    assert result.conflict is False


@pytest.mark.parametrize("payload", [
    {"key_facts": {"owner_name": BUSINESS, "ein": EIN}},
    {"key_facts": {"borrower_name": BUSINESS, "ein": EIN}},
    {"key_facts": {"business_name": BUSINESS, "ssn": "123456789"}},
    {"key_facts": {"business_name": BUSINESS, "tax_id": "123456789"}},
    {"business_identity": {"legal_name": BUSINESS, "tax_id": "123456789"}},
    {"profile_facts": {"legal_entity_name": {"value": BUSINESS}, "ssn": {"value": "123456789"}}},
    {"key_facts": {"business_name": BUSINESS, "owners": [{"ein": EIN, "ssn": "123456789"}]}},
])
def test_owner_identity_ssn_and_generic_tax_id_never_establish_a_business_ein(payload):
    result = project(BUSINESS, [], [source(payload)])
    assert result.ein is None
    assert result.conflict is False


@pytest.mark.parametrize("ein", ["XX-XXX6789", "**-***6789", "1234", "1234567890", "１２３４５６７８９"])
def test_invalid_document_ein_remains_unknown(ein):
    result = project(BUSINESS, [], [source(ein=ein)])
    assert result.ein is None
    assert result.conflict is False


@pytest.mark.parametrize("file_changes,analysis_changes", [
    ({"deleted_at": datetime(2026, 1, 1, tzinfo=UTC)}, {}),
    ({"status": "deleted"}, {}),
    ({"document_version_status": "superseded"}, {}),
    ({"is_current_document_version": False}, {}),
    ({"document_version_status": "pending"}, {}),
    ({"document_version_status": "duplicate"}, {}),
    ({}, {"status": "processing"}),
    ({}, {"status": "failed"}),
    ({}, {"status": None}),
    ({}, {"content_hash": "b" * 64}),
    ({"content_hash": None}, {}),
    ({"content_hash": ""}, {}),
    ({}, {"content_hash": None}),
])
def test_only_current_completed_exact_source_bytes_can_supply_an_ein(file_changes, analysis_changes):
    candidate = source(file_changes=file_changes, analysis_changes=analysis_changes)
    result = project(BUSINESS, [], [candidate])
    assert result.ein is None
    assert result.conflict is False


def test_newest_accepted_manual_ein_wins_over_older_values_and_conflicting_documents():
    result = project(BUSINESS, [manual(EIN), manual(OTHER_EIN)], [source(ein=OTHER_EIN)])
    assert result.ein == EIN
    assert result.source == "manual"
    assert result.source_label
    assert result.conflict is False


def test_explicit_manual_clear_suppresses_older_manual_and_document_values():
    result = project(BUSINESS, [manual(None), manual(EIN)], [source(ein=OTHER_EIN)])
    assert result.ein is None
    assert result.source == "manual"
    assert result.source_label
    assert result.conflict is False


@pytest.mark.parametrize("changes", [
    {"status": "rejected"}, {"status": "suggested"},
    {"extraction_method": "ai"}, {"field_key": "legal_entity_name"},
])
def test_unaccepted_nonmanual_or_unrelated_facts_do_not_override_the_accepted_value(changes):
    result = project(BUSINESS, [manual(OTHER_EIN, **changes), manual(EIN)], [source(ein=OTHER_EIN)])
    assert result.ein == EIN
    assert result.conflict is False


def test_unaccepted_manual_fact_does_not_hide_usable_document_evidence():
    result = project(BUSINESS, [manual(OTHER_EIN, status="rejected")], [source()])
    assert result.ein == EIN
    assert result.source == "file"


def test_agreeing_documents_do_not_create_a_conflict():
    candidate = source()
    result = project(BUSINESS, [], [candidate, source(ein="123456789"), candidate])
    assert result.ein == EIN
    assert result.source == "file"
    assert result.conflict is False


@pytest.mark.parametrize("values", [(EIN, OTHER_EIN), (OTHER_EIN, EIN)])
def test_disagreeing_valid_matched_documents_require_manual_resolution(values):
    result = project(BUSINESS, [], [source(ein=value) for value in values])
    assert result.ein is None
    assert result.conflict is True


def test_invalid_wrong_business_and_stale_sources_do_not_create_false_conflicts():
    result = project(BUSINESS, [], [
        source(), source(name="Other Fictional Business LLC", ein=OTHER_EIN),
        source(ein="XX-XXX6789"),
        source(ein=OTHER_EIN, file_changes={"document_version_status": "superseded"}),
    ])
    assert result.ein == EIN
    assert result.conflict is False


@pytest.mark.parametrize("payload", [
    {"business_identity": {"legal_name": BUSINESS},
     "key_facts": {"business_name": "Other Fictional Business LLC", "ein": OTHER_EIN}},
    {"business_identity": {"ein": OTHER_EIN}, "key_facts": {"business_name": BUSINESS}},
])
def test_business_name_and_ein_are_never_combined_across_payload_blocks(payload):
    result = project(BUSINESS, [], [source(payload)])
    assert result.ein is None
    assert result.conflict is False


def test_conflicting_ein_fields_in_one_matched_source_are_not_silently_selected():
    candidate = source({"key_facts": {"business_name": BUSINESS, "ein": EIN, "business_ein": OTHER_EIN}})
    result = project(BUSINESS, [], [candidate])
    assert result.ein is None
    assert result.conflict is True


def test_projection_leaves_manual_facts_and_document_payloads_unchanged():
    fact = manual(EIN)
    candidate = source()
    original = deepcopy((fact.__dict__, candidate[0].__dict__, candidate[1].__dict__))
    project(BUSINESS, [fact], [candidate])
    assert (fact.__dict__, candidate[0].__dict__, candidate[1].__dict__) == original


@pytest.mark.parametrize("payload", [
    {"profile_facts": {"legal_entity_name": {"value": BUSINESS},
                       "ein": {"value": EIN}, "business_ein": {"value": OTHER_EIN}}},
    {"business_identity": {"legal_name": BUSINESS, "ein": EIN},
     "key_facts": {"entity_name": BUSINESS, "ein": OTHER_EIN}},
])
def test_conflicting_valid_eins_within_one_file_require_resolution(payload):
    result = project(BUSINESS, [], [source(payload)])
    assert result.ein is None
    assert result.conflict is True


@pytest.mark.parametrize("payload", [
    None, [], "Unstructured financial document text",
    {"business_identity": "Unstructured business identity"},
    {"profile_facts": [{"legal_entity_name": BUSINESS, "ein": EIN}]},
    {"profile_facts": {"legal_entity_name": {"value": [BUSINESS]}, "ein": {"value": EIN}}},
    {"key_facts": {"business_name": BUSINESS, "ein": {"value": [EIN]}}},
])
def test_malformed_analysis_blocks_remain_unknown_instead_of_guessing(payload):
    result = project(BUSINESS, [], [source(analysis_changes={"analysis": payload})])
    assert result.ein is None
    assert result.conflict is False

@pytest.mark.parametrize("status", ["denied", "stale"])
def test_denied_or_stale_association_excludes_otherwise_matching_ein(status):
    candidate = source()
    associations = {str(candidate[0].id): {"status": status}}
    result = project(BUSINESS, [], [candidate], associations=associations)
    assert result.ein is None
    assert result.conflict is False


def test_accepted_association_does_not_waive_exact_business_identity():
    candidate = source(name="Other Fictional Business LLC")
    associations = {str(candidate[0].id): {"status": "accepted"}}
    result = project(BUSINESS, [], [candidate], associations=associations)
    assert result.ein is None
    assert result.conflict is False


def test_accepted_matching_association_allows_valid_business_ein():
    candidate = source()
    associations = {str(candidate[0].id): {"status": "accepted"}}
    result = project(BUSINESS, [], [candidate], associations=associations)
    assert result.ein == EIN
    assert result.source == "file"
    assert result.conflict is False


def test_denied_source_cannot_conflict_with_a_second_matching_allowed_source():
    denied = source(ein=OTHER_EIN)
    allowed = source()
    associations = {str(denied[0].id): {"status": "denied"}, str(allowed[0].id): {"status": "accepted"}}
    result = project(BUSINESS, [], [denied, allowed], associations=associations)
    assert result.ein == EIN
    assert result.source == "file"
    assert result.conflict is False



@pytest.mark.parametrize("ein_key", ["ein", "business_ein"])
def test_legacy_key_facts_entity_supplies_an_explicit_matching_business_ein(ein_key):
    payload = {"key_facts": {"entity": "EXAMPLE FABRICATION, L.L.C.", ein_key: EIN}}
    result = project(BUSINESS, [], [source(payload)])
    assert result.ein == EIN and result.source == "file" and not result.conflict


@pytest.mark.parametrize("names", [
    {"entity": BUSINESS, "business_name": "Other Fictional Business LLC"},
    {"entity": "Other Fictional Business LLC", "business_name": BUSINESS},
    {"entity": BUSINESS, "entity_name": "Other Fictional Business LLC"},
    {"entity": "Other Fictional Business LLC", "entity_name": BUSINESS},
])
def test_legacy_key_facts_entity_requires_agreement_with_every_other_printed_business_name(names):
    result = project(BUSINESS, [], [source({"key_facts": {**names, "ein": EIN}})])
    assert result.ein is None and result.source is None and not result.conflict


def test_legacy_key_facts_entity_does_not_supply_an_ein_for_another_business():
    result = project(BUSINESS, [], [source({"key_facts": {"entity": "Other Fictional Business LLC", "ein": EIN}})])
    assert result.ein is None and result.source is None


@pytest.mark.parametrize("identifier_key", ["ssn", "itin", "tax_id"])
def test_legacy_key_facts_entity_never_promotes_personal_or_generic_identifiers(identifier_key):
    result = project(BUSINESS, [], [source({"key_facts": {"entity": BUSINESS, identifier_key: "123456789"}})])
    assert result.ein is None and result.source is None


@pytest.mark.parametrize("status", ["denied", "stale"])
def test_legacy_key_facts_entity_preserves_source_association_exclusions(status):
    item = source({"key_facts": {"entity": BUSINESS, "ein": EIN}})
    result = project(BUSINESS, [], [item], associations={str(item[0].id): {"status": status}})
    assert result.ein is None and result.source is None


def test_legacy_key_facts_entity_does_not_override_a_manual_clear():
    result = project(BUSINESS, [manual(None)], [source({"key_facts": {"entity": BUSINESS, "ein": EIN}})])
    assert result.ein is None and result.source == "manual" and not result.conflict


def test_legacy_key_facts_entity_accepts_consistent_names_after_normalization():
    facts = {"entity": "EXAMPLE FABRICATION, L.L.C.", "business_name": BUSINESS, "entity_name": "Example Fabrication", "ein": EIN}
    result = project(BUSINESS, [], [source({"key_facts": facts})])
    assert result.ein == EIN and result.source == "file" and not result.conflict
