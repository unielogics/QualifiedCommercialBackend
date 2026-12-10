"""The house number a person typed survives an address lookup that only knows the street.

A client typed a full address on an application, picked the suggestion the
lookup offered, and the file ended up with the street and no house number: the
provider knew the street but not the building, answered with the street alone,
and that answer replaced what was typed. These tests pin the repair
(services/typed_address.py and its use in services/property_intelligence.py):

* a street-only answer gets the typed number back, in the suggestion the
  person sees and in the address that is saved;
* an answer that has its own house number, or is a named place, is left as it is;
* a number is only kept for the street that was typed, and a ZIP typed first
  is not a house number;
* a typed unit ("Apt 4B") is kept the same way;
* a client that picks a suggestion by its id alone (the mobile app) keeps the
  number too, because the id carries what was typed.

Every address here is made up.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.schemas.analysis import AddressParts, AddressResolveRequest
from app.services import property_intelligence as lookup
from app.services import typed_address as typed

STREET = {
    "result_type": "street",
    "street": "Sample Street",
    "address_line1": "Sample Street",
    "address_line2": "Tampa, FL 33602, United States of America",
    "formatted": "Sample Street, Tampa, FL 33602, United States of America",
    "city": "Tampa",
    "state_code": "FL",
    "postcode": "33602",
    "lat": 27.95,
    "lon": -82.45,
    "place_id": "street-1",
}
BUILDING = {
    **STREET,
    "result_type": "building",
    "housenumber": "12",
    "address_line1": "12 Sample Street",
    "formatted": "12 Sample Street, Tampa, FL 33602, United States of America",
    "place_id": "building-12",
}
NAMED_PLACE = {
    **STREET,
    "result_type": "amenity",
    "name": "One Sample Center",
    "address_line1": "One Sample Center",
    "formatted": "One Sample Center, Sample Street, Tampa, FL 33602, United States of America",
    "place_id": "place-1",
}
NUMBERED_PLACE = {
    **BUILDING,
    "result_type": "amenity",
    "name": "Sample Coffee",
    "address_line1": "Sample Coffee",
    "address_line2": "12 Sample Street, Tampa, FL 33602, United States of America",
    "formatted": "Sample Coffee, 12 Sample Street, Tampa, FL 33602, United States of America",
    "place_id": "coffee-12",
}


# ── reading what was typed ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("12 Sample Street", ("12", "Sample Street")),
        ("  12A Sample St, Tampa", ("12A", "Sample St, Tampa")),
        ("100-12 Sample Avenue", ("100-12", "Sample Avenue")),
        ("12 1/2 Sample Street", ("12 1/2", "Sample Street")),
        ("12, Sample Street", ("12", "Sample Street")),
        # A street that is itself numbered is not a house number.
        ("5th Avenue", None),
        ("22nd Street Tampa", None),
        ("Sample Street 12", None),
        ("12", None),
        ("", None),
        (None, None),
    ],
)
def test_a_leading_house_number_is_read_and_an_ordinal_street_is_not(text, expected) -> None:
    assert typed.leading_house_number(text) == expected


@pytest.mark.parametrize(
    ("said", "street", "same"),
    [
        ("Sample Street Tampa FL", "Sample Street", True),
        ("S Durand Pl", "South Durand Place", True),  # abbreviations
        ("Dura", "South Durand Place", True),  # still being typed
        ("durand", "South Durand Place", True),
        ("5th Ave New York", "5th Avenue", True),
        ("North St", "North Street", True),  # a name made only of generic words
        ("Main Street", "Martin Luther King Jr Boulevard", False),
        ("Oak Avenue", "Sample Street", False),
        ("", "Sample Street", False),
        ("Sample Street", "", False),
    ],
)
def test_what_was_typed_is_matched_to_the_street_by_its_name(said, street, same) -> None:
    assert typed.names_same_street(said, street) is same


def test_a_number_is_kept_only_for_the_street_that_was_typed() -> None:
    assert typed.number_for_street("12 Sample Street", "Sample Street") == "12"
    assert typed.number_for_street("12 Sample St Tampa FL", "Sample Street", zip_code="33602") == "12"
    assert typed.number_for_street("12 Oak Avenue", "Sample Street") is None
    assert typed.number_for_street("Sample Street", "Sample Street") is None
    # A ZIP code typed first is not a house number.
    assert typed.number_for_street("33602 Sample Street", "Sample Street", zip_code="33602") is None
    assert typed.number_for_street("33602 Sample Street", "Sample Street", zip_code="33602-1234") is None


def test_the_number_goes_in_front_of_its_street_and_nowhere_else() -> None:
    line = "Sample Street, Tampa, FL 33602, United States of America"
    assert typed.with_number(line, "12", "Sample Street") == f"12 {line}"
    # Already numbered, or a line that does not start with that street: untouched.
    assert typed.with_number(f"12 {line}", "12", "Sample Street") == f"12 {line}"
    assert typed.with_number("One Sample Center, Tampa, FL", "12", "Oak Avenue") == "One Sample Center, Tampa, FL"
    assert typed.with_number("", "12", "Sample Street") == "12 Sample Street"


@pytest.mark.parametrize(
    ("text", "unit"),
    [
        ("12 Sample Street Apt 4B, Tampa", "Apt 4B"),
        ("12 Sample Street, Suite 200", "Suite 200"),
        ("12 Sample Street #3 Tampa FL", "#3"),
        ("12 Sample Street unit 7", "unit 7"),
        # A state and ZIP are not a floor, and a street name is not a unit.
        ("12 Sample Street Tampa FL 33602", None),
        ("12 Unity Street", None),
        ("12 Sample Street", None),
    ],
)
def test_a_typed_unit_is_read(text, unit) -> None:
    assert typed.typed_unit(text) == unit


# ── the lookup's answer ─────────────────────────────────────────────────────


def test_a_street_only_answer_gets_the_typed_number_back() -> None:
    parts = lookup._address_from_geoapify_properties(STREET, "12 Sample Street Tampa")

    assert parts.street == "12 Sample Street"
    assert parts.full == "12 Sample Street, Tampa, FL 33602, United States of America"
    assert (parts.city, parts.state, parts.zip) == ("Tampa", "FL", "33602")
    # The position is still the street's: nothing about the lookup is invented.
    assert (parts.latitude, parts.longitude) == (27.95, -82.45)


def test_without_typed_text_the_answer_is_exactly_the_providers() -> None:
    parts = lookup._address_from_geoapify_properties(STREET)
    assert parts.street == "Sample Street"
    assert parts.full == "Sample Street, Tampa, FL 33602, United States of America"


def test_an_answer_with_its_own_house_number_is_left_as_it_is() -> None:
    # The person typed 21; the provider found building 12. That is the provider's answer.
    parts = lookup._address_from_geoapify_properties(BUILDING, "21 Sample Street")
    assert parts.street == "12 Sample Street"
    assert parts.full == "12 Sample Street, Tampa, FL 33602, United States of America"


def test_a_named_place_is_never_given_a_house_number() -> None:
    parts = lookup._address_from_geoapify_properties(NAMED_PLACE, "1 Sample Center")
    assert parts.street == "One Sample Center"
    assert parts.full.startswith("One Sample Center")


@pytest.mark.parametrize("typed_text", [None, "21 Sample Street", "12 Sample Street Suite 200"])
def test_a_numbered_poi_uses_its_structured_street_and_preserves_a_typed_unit(typed_text) -> None:
    parts = lookup._address_from_geoapify_properties(NUMBERED_PLACE, typed_text)
    assert parts.street == "12 Sample Street"
    assert parts.line2 == ("Suite 200" if typed_text and "Suite 200" in typed_text else None)
    assert parts.full.startswith("Sample Coffee")
    assert (parts.city,parts.state,parts.zip) == ("Tampa","FL","33602")


def test_a_number_typed_for_another_street_is_not_moved_onto_this_one() -> None:
    parts = lookup._address_from_geoapify_properties(STREET, "12 Oak Avenue")
    assert parts.street == "Sample Street"
    assert parts.full == "Sample Street, Tampa, FL 33602, United States of America"


def test_a_typed_unit_is_kept_with_a_restored_number_and_with_a_known_building() -> None:
    restored = lookup._address_from_geoapify_properties(STREET, "12 Sample Street Apt 4B, Tampa")
    assert restored.street == "12 Sample Street"
    assert restored.line2 == "Apt 4B"
    assert restored.full == "12 Sample Street Apt 4B, Tampa, FL 33602, United States of America"

    known = lookup._address_from_geoapify_properties(BUILDING, "12 Sample Street Suite 200")
    assert known.street == "12 Sample Street" and known.line2 == "Suite 200"
    assert known.full == "12 Sample Street Suite 200, Tampa, FL 33602, United States of America"

    # A unit is not attached to a street nobody gave a number for.
    bare = lookup._address_from_geoapify_properties(STREET, "Sample Street Apt 4B")
    assert bare.line2 is None and bare.street == "Sample Street"


def test_google_keeps_the_typed_number_on_a_street_result_only() -> None:
    components = [
        {"types": ["route"], "longText": "Sample Street"},
        {"types": ["locality"], "longText": "Tampa"},
        {"types": ["administrative_area_level_1"], "shortText": "FL", "longText": "Florida"},
        {"types": ["postal_code"], "longText": "33602"},
    ]
    street = lookup._address_from_google_components(
        components, "Sample St, Tampa, FL 33602, USA", typed="12 Sample St", is_street=True
    )
    assert street.street == "12 Sample Street"
    assert street.full == "12 Sample St, Tampa, FL 33602, USA"

    # A place that is not the street itself (an establishment with no number) is left alone.
    place = lookup._address_from_google_components(components, "Sample Center, Tampa, FL", typed="12 Sample St")
    assert place.street == "Sample Street" and place.full == "Sample Center, Tampa, FL"

    numbered = lookup._address_from_google_components(
        [{"types": ["street_number"], "longText": "12"}, *components], "12 Sample St, Tampa, FL 33602, USA", typed="21 Sample St"
    )
    assert numbered.street == "12 Sample Street"


# ── through the provider calls ──────────────────────────────────────────────


class _Reply:
    def __init__(self, body):
        self._body = body

    def raise_for_status(self) -> None:
        return None

    def json(self):
        return self._body


class _Client:
    """Stands in for httpx.AsyncClient: answers by the URL that was asked."""

    def __init__(self, replies):
        self.replies = replies
        self.asked: list[tuple[str, dict]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc) -> None:
        return None

    async def get(self, url, params=None, **_kwargs):
        self.asked.append((url, params or {}))
        return _Reply(self.replies[url])


def _provider(replies):
    client = _Client(replies)
    settings = SimpleNamespace(geoapify_api_key="test-key", address_provider="geoapify", google_server_api_key=None)
    return client, (
        patch.object(lookup, "runtime_settings", AsyncMock(return_value=settings)),
        patch.object(lookup.httpx, "AsyncClient", lambda **_kwargs: client),
    )


async def test_the_suggestion_list_shows_the_typed_number_on_a_street_and_leaves_the_rest() -> None:
    client, patches = _provider({lookup.GEOAPIFY_AUTOCOMPLETE: {"results": [STREET, BUILDING, NAMED_PLACE]}})
    with patches[0], patches[1]:
        rows = await lookup.geoapify_autocomplete(None, "12 Sample Street", None)

    assert [row["text"] for row in rows] == [
        "12 Sample Street, Tampa, FL 33602, United States of America",  # the street, with what was typed
        "12 Sample Street, Tampa, FL 33602, United States of America",  # the building the provider knows
        "One Sample Center, Sample Street, Tampa, FL 33602, United States of America",
    ]
    assert rows[0]["place_id"] == "geoapify:street-1"
    assert client.asked[0][1]["text"] == "12 Sample Street"

    client, patches = _provider({lookup.GEOAPIFY_AUTOCOMPLETE: {"results": [STREET]}})
    with patches[0], patches[1]:
        plain = await lookup.geoapify_autocomplete(None, "Sample Street", None)
    assert plain[0]["text"] == "Sample Street, Tampa, FL 33602, United States of America"


async def test_resolving_the_picked_street_keeps_the_number_from_the_suggestion_text() -> None:
    # The form hands back the text of the suggestion that was picked; no form change is needed.
    details = {"features": [{"properties": {**STREET, "feature_type": "details"}, "geometry": {"coordinates": [-82.45, 27.95]}}]}
    _client, patches = _provider({lookup.GEOAPIFY_PLACE_DETAILS: details})
    with patches[0], patches[1]:
        provider, parts, _place = await lookup.address_resolve(
            None,
            place_id="geoapify:street-1",
            address="12 Sample Street, Tampa, FL 33602, United States of America",
            session_token=None,
        )

    assert provider == "geoapify"
    assert parts.street == "12 Sample Street"
    assert parts.full == "12 Sample Street, Tampa, FL 33602, United States of America"


async def test_resolving_a_numbered_poi_from_details_uses_the_building_address() -> None:
    details = {"features": [{"properties": {key:value for key,value in NUMBERED_PLACE.items() if key != "result_type"}, "geometry": {"coordinates": [-82.45,27.95]}}]}
    _client, patches = _provider({lookup.GEOAPIFY_PLACE_DETAILS: details})
    with patches[0], patches[1]:
        provider, parts, _place = await lookup.address_resolve(None,place_id="geoapify:coffee-12",address=NUMBERED_PLACE["formatted"],typed="12 Sample Street Suite 200",session_token=None)
    assert provider == "geoapify" and parts.street == "12 Sample Street" and parts.line2 == "Suite 200"
    assert (parts.city,parts.state,parts.zip) == ("Tampa","FL","33602")


async def test_resolving_a_numbered_poi_from_geocoding_uses_the_building_address() -> None:
    _client, patches = _provider({lookup.GEOAPIFY_GEOCODE:{"results":[NUMBERED_PLACE]}})
    with patches[0], patches[1]:
        _provider_name, parts, _place = await lookup.address_resolve(None,place_id=None,address=NUMBERED_PLACE["formatted"],session_token=None)
    assert parts.street == "12 Sample Street" and parts.line2 is None


async def test_what_the_person_typed_wins_over_the_suggestion_text_when_the_form_sends_it() -> None:
    details = {"features": [{"properties": {**STREET, "feature_type": "details"}, "geometry": {"coordinates": [-82.45, 27.95]}}]}
    _client, patches = _provider({lookup.GEOAPIFY_PLACE_DETAILS: details})
    with patches[0], patches[1]:
        _provider_name, parts, _place = await lookup.address_resolve(
            None,
            place_id="geoapify:street-1",
            # An older page shows the bare street in its list; the typed line still carries the number.
            address="Sample Street, Tampa, FL 33602, United States of America",
            session_token=None,
            typed="12 sample st apt 4b",
        )

    assert parts.street == "12 Sample Street"
    assert parts.line2 == "apt 4b"
    assert parts.full == "12 Sample Street apt 4b, Tampa, FL 33602, United States of America"


async def test_an_address_typed_in_full_and_looked_up_as_text_keeps_its_number() -> None:
    _client, patches = _provider({lookup.GEOAPIFY_GEOCODE: {"results": [STREET]}})
    with patches[0], patches[1]:
        _provider_name, parts, _place = await lookup.address_resolve(
            None, place_id=None, address="12 Sample Street, Tampa FL", session_token=None
        )
    assert parts.street == "12 Sample Street"


# ── a client that hands back the suggestion id and nothing else ─────────────


def test_a_typed_line_with_a_number_or_a_unit_rides_in_the_suggestion_id() -> None:
    carried = typed.carry_in_place_id("geoapify:street-1", "  12 Sample   Street, Apt #4B ")
    assert carried.startswith("geoapify:street-1~typed=")
    assert " " not in carried and "#" not in carried and "," not in carried
    assert typed.recall_from_place_id(carried) == ("geoapify:street-1", "12 Sample Street, Apt #4B")
    # A unit alone is worth carrying: the building may be known and the unit not.
    assert typed.recall_from_place_id(typed.carry_in_place_id("place-9", "Sample Street Suite 200"))[1] == "Sample Street Suite 200"


def test_an_id_is_left_alone_when_there_is_nothing_to_carry() -> None:
    assert typed.carry_in_place_id("geoapify:street-1", "Sample Street") == "geoapify:street-1"
    assert typed.carry_in_place_id("geoapify:street-1", "") == "geoapify:street-1"
    assert typed.carry_in_place_id("geoapify:street-1", None) == "geoapify:street-1"
    assert typed.carry_in_place_id("", "12 Sample Street") == ""
    assert typed.carry_in_place_id(None, "12 Sample Street") is None
    # Never carried twice.
    once = typed.carry_in_place_id("geoapify:street-1", "12 Sample Street")
    assert typed.carry_in_place_id(once, "14 Sample Street") == once


def test_an_id_that_carries_nothing_is_read_as_it_is() -> None:
    assert typed.recall_from_place_id("geoapify:street-1") == ("geoapify:street-1", None)
    assert typed.recall_from_place_id("  ") == (None, None)
    assert typed.recall_from_place_id(None) == (None, None)
    assert typed.recall_from_place_id("geoapify:street-1~typed=") == ("geoapify:street-1", None)


def test_a_long_typed_line_is_carried_up_to_a_limit() -> None:
    carried = typed.carry_in_place_id("geoapify:street-1", "12 Sample Street " + "x" * 400)
    own, line = typed.recall_from_place_id(carried)
    assert own == "geoapify:street-1"
    assert line is not None and line.startswith("12 Sample Street") and len(line) <= 160


async def test_a_pick_sent_by_its_id_alone_keeps_the_typed_number_and_unit() -> None:
    # The mobile app's shape: the list is asked for, then the pick is resolved by id with no text.
    details = {"features": [{"properties": {**STREET, "feature_type": "details"}, "geometry": {"coordinates": [-82.45, 27.95]}}]}
    client, patches = _provider({
        lookup.GEOAPIFY_AUTOCOMPLETE: {"results": [STREET, BUILDING]},
        lookup.GEOAPIFY_PLACE_DETAILS: details,
    })
    with patches[0], patches[1]:
        provider, rows = await lookup.address_autocomplete(None, "12 Sample Street Apt 4B", None)
        picked = rows[0]["place_id"]
        _provider_name, parts, _place = await lookup.address_resolve(None, place_id=picked, address=None, session_token=None)

    assert provider == "geoapify"
    assert picked.startswith("geoapify:street-1~typed=")
    assert rows[1]["place_id"].startswith("geoapify:building-12~typed=")
    assert parts.street == "12 Sample Street"
    assert parts.line2 == "Apt 4B"
    assert parts.full == "12 Sample Street Apt 4B, Tampa, FL 33602, United States of America"
    # The provider is asked for its own id, never for ours.
    assert client.asked[1] == (lookup.GEOAPIFY_PLACE_DETAILS, {**client.asked[1][1], "id": "street-1"})
    assert all("typed" not in str(value) for value in client.asked[1][1].values())


async def test_a_suggestion_for_a_line_with_no_number_keeps_the_providers_id() -> None:
    _client, patches = _provider({lookup.GEOAPIFY_AUTOCOMPLETE: {"results": [STREET]}})
    with patches[0], patches[1]:
        _provider_name, rows = await lookup.address_autocomplete(None, "Sample Street", None)
    assert rows[0]["place_id"] == "geoapify:street-1"


async def test_what_the_form_sends_wins_over_what_the_id_carries() -> None:
    details = {"features": [{"properties": {**STREET, "feature_type": "details"}, "geometry": {"coordinates": [-82.45, 27.95]}}]}
    _client, patches = _provider({lookup.GEOAPIFY_PLACE_DETAILS: details})
    with patches[0], patches[1]:
        _provider_name, parts, _place = await lookup.address_resolve(
            None,
            place_id=typed.carry_in_place_id("geoapify:street-1", "12 Sample Street"),
            address=None,
            session_token=None,
            typed="14 Sample Street",
        )
    assert parts.street == "14 Sample Street"


def test_the_resolve_request_carries_what_was_typed() -> None:
    assert AddressResolveRequest(place_id="geoapify:street-1", typed="12 Sample Street").typed == "12 Sample Street"
    assert AddressResolveRequest(place_id="geoapify:street-1").typed is None
    with pytest.raises(ValueError):
        AddressResolveRequest(typed="x" * 241)


def test_the_address_shape_is_unchanged() -> None:
    assert set(AddressParts.model_fields) == {
        "street", "line2", "city", "state", "zip", "country_code", "full", "latitude", "longitude",
    }
