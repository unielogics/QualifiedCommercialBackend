"""Synthetic first-party reconciliation. Never read a real snapshot or an account."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from app.services.acquisition_spend import (
    HEADER,
    Delivery,
    match_snapshot,
    parse_snapshot,
    read_snapshot,
)
from app.services.file_overview import reporting_period
from scripts.check_acquisition_spend import main

DAY = date(2025, 11, 2)  # 25-hour New York reporting day
PERIOD = reporting_period(DAY, DAY)
NEXT = (DAY + timedelta(days=1)).isoformat()
GOOGLE = {
    "as_of_utc": "2025-11-04T06:00:00Z",
    "day": DAY.isoformat(),
    "timezone": "America/New_York",
    "currency": "USD",
    "scope": "ultraflex",
    "destination": "ultraflex_direct",
    "source": "google",
    "medium": "cpc",
    "campaign": "ultraflex_search",
    "content": "core_en",
    "campaign_id": "90071992547409930",
    "adset_id": "",
    "ad_group_id": "200",
    "ad_id": "300001",
    "spend_usd": "15.09",
    "clicks": "12",
    "impressions": "93",
}
META = {
    "source": "facebook",
    "medium": "paid_social",
    "campaign": "ultraflex_retarget",
    "content": "video_a",
    "adset_id": "202",
    "ad_group_id": "",
    "as_of_utc": "2025-11-04T05:00:00Z",
}
GOOGLE_KEY = (
    "google_search",
    "ultraflex_search",
    "core_en",
    "90071992547409930",
    "",
    "200",
    "300001",
)
PARENT = (*GOOGLE_KEY[:3], "", "", "", "")
AMOUNT = Delivery(Decimal("15.09"), 12, 93)
ZERO = {"spend_usd": "0", "clicks": "0", "impressions": "0"}
EMPTY_IDS = dict.fromkeys(HEADER[10:14], "")


def csv_text(*rows):
    data = [",".join(HEADER)]
    for overrides in rows:
        row = GOOGLE | overrides
        data.append(",".join(row[k] for k in HEADER))
    return "\n".join(data) + "\n"


def test_export_precision_channels_and_freshness():
    snap = parse_snapshot(
        csv_text(
            {},
            META,
            META | {"source": "instagram"},
            {
                "campaign": "ultraflex_pmax",
                "content": "asset_en",
                "campaign_id": "900",
                "ad_group_id": "",
                "ad_id": "",
            },
            META
            | {
                "scope": "playbook",
                "destination": "playbook",
                "source": "meta",
                "campaign": "underwriting_secrets",
                "content": "earnings_gap",
                "campaign_id": "901",
                "adset_id": "504",
                "ad_id": "706",
            },
        )
    )
    assert snap.as_of == datetime(2025, 11, 4, 5, tzinfo=UTC)
    assert snap.source_as_of["google_search"] == datetime(2025, 11, 4, 6, tzinfo=UTC)
    assert snap.sources == ("facebook", "google_pmax", "google_search", "instagram", "meta")
    matched = match_snapshot(snap, "ultraflex", PERIOD, [(DAY, GOOGLE_KEY)])
    assert matched[DAY, GOOGLE_KEY] == AMOUNT
    assert (DAY, ("google_pmax", "ultraflex_pmax", "asset_en", "900", "", "", "")) in matched
    assert len(matched) == 4  # retain potential spend-only channels
    assert all(item == AMOUNT for item in matched.values())
    assert not match_snapshot(snap, "ez_term", PERIOD, [])
    assert not match_snapshot(snap, "offer", PERIOD, [])
    book = match_snapshot(snap, "playbook", PERIOD, [])
    assert list(book) == [
        (DAY, ("meta", "underwriting_secrets", "earnings_gap", "901", "504", "", "706"))
    ]


def test_direct_and_offer_roll_up_once_without_publishing_direct_in_offer_view():
    snap = parse_snapshot(
        csv_text(
            EMPTY_IDS,
            EMPTY_IDS | {"destination": "ultraflex_offer", "spend_usd": "11.03"},
        )
    )
    assert match_snapshot(snap, "ultraflex", PERIOD, []) == {
        (DAY, PARENT): Delivery(Decimal("26.12"), 24, 186),
    }
    assert match_snapshot(snap, "offer", PERIOD, []) == {
        (DAY, PARENT): Delivery(Decimal("11.03"), 12, 93),
    }
    only_offer = parse_snapshot(csv_text({"scope": "offer", "destination": "ultraflex_offer"}))
    assert match_snapshot(only_offer, "offer", PERIOD, []) == {(DAY, GOOGLE_KEY): AMOUNT}
    assert match_snapshot(only_offer, "ultraflex", PERIOD, []) == {(DAY, PARENT): Delivery()}


def test_exact_observations_and_missing_ad_metadata():
    other = (*GOOGLE_KEY[:-1], "300002")
    snap = parse_snapshot(csv_text({}, {"ad_id": "300002", "spend_usd": "17.01"}))
    assert match_snapshot(snap, "ultraflex", PERIOD, [(DAY, GOOGLE_KEY)]) == {
        (DAY, GOOGLE_KEY): AMOUNT,
        (DAY, other): Delivery(Decimal("17.01"), 12, 93),
    }
    # A missing ad ID means these two similar groups cannot inherit reliable denominators.
    assert match_snapshot(
        snap,
        "ultraflex",
        PERIOD,
        [
            (DAY, GOOGLE_KEY),
            (DAY, (*other[:-1], "")),
        ],
    ) == {(DAY, PARENT): Delivery(Decimal("32.10"), 24, 186)}
    # A genuinely absent creative or ID cannot be rescaled to fit a larger parent.
    for changed in [(*other[:-1], "999"), (*other[:3], "654", "", "", "")]:
        assert match_snapshot(snap, "ultraflex", PERIOD, [(DAY, changed)]) == {
            (DAY, PARENT): Delivery()
        }
    # An export with no IDs should remain at the creative level.
    coarse = parse_snapshot(csv_text(EMPTY_IDS))
    assert match_snapshot(coarse, "ultraflex", PERIOD, [(DAY, GOOGLE_KEY)]) == {
        (DAY, PARENT): AMOUNT
    }


def test_ambiguous_granularity_does_not_hide_unrelated_ads_or_create_unknown_spend():
    other = (*GOOGLE_KEY[:5], "215", "300002")
    snap = parse_snapshot(csv_text({}, {"ad_group_id": "215", "ad_id": "300002"}))
    mixed = match_snapshot(
        snap,
        "ultraflex",
        PERIOD,
        [
            (DAY, (*GOOGLE_KEY[:6], "")),
            (DAY, other),
            (DAY, ("organic", "", "", "", "", "", "")),
            (DAY, ("unknown", "", "", "", "", "", "")),
        ],
    )
    assert mixed == {(DAY, PARENT): AMOUNT, (DAY, other): AMOUNT}


def test_date_coverage_requires_each_id_every_day_including_explicit_zero():
    two = reporting_period(DAY, DAY + timedelta(days=1))
    assert two.ends_before - two.starts_at == timedelta(hours=49)
    snap = parse_snapshot(csv_text({}, {"day": NEXT} | ZERO))
    assert match_snapshot(snap, "ultraflex", two, []) == {
        (DAY, GOOGLE_KEY): AMOUNT,
        (date.fromisoformat(NEXT), GOOGLE_KEY): Delivery(Decimal(0), 0, 0),
    }
    # A prior export can be valid for one window only. Missing an ad-day hides the creative.
    partial = parse_snapshot(csv_text({}, {"day": NEXT} | ZERO, {"ad_id": "300002"}))
    hidden = match_snapshot(partial, "ultraflex", two, [])
    assert hidden == {(DAY, PARENT): Delivery(), (date.fromisoformat(NEXT), PARENT): Delivery()}
    assert match_snapshot(partial, "ultraflex", PERIOD, [])[DAY, GOOGLE_KEY] == AMOUNT
    assert not match_snapshot(snap, "ultraflex", reporting_period(DAY, DAY, "UTC"), [])
    with pytest.raises(ValueError):
        match_snapshot(snap, "ultraflex", reporting_period(DAY - timedelta(days=366), DAY), [])


def test_only_complete_new_york_dates_can_be_certified():
    # On November 2, 2025 clocks fall back in New York. Midnight the next day is 05:00 UTC.
    for stamp in ("2025-11-02T08:00:00Z", "2025-11-03T00:00:00Z", "2025-11-03T04:59:59Z"):
        with pytest.raises(ValueError):
            parse_snapshot(csv_text({"as_of_utc": stamp}))
    snap = parse_snapshot(csv_text({"as_of_utc": "2025-11-03T05:00:00Z"}))
    assert match_snapshot(snap, "ultraflex", PERIOD, []) == {(DAY, GOOGLE_KEY): AMOUNT}


def test_placement_coverage_requires_matching_precision_even_before_filtering():
    for source, seen in (("meta", "facebook"), ("instagram", "meta")):
        snapshot = parse_snapshot(csv_text({}, META | {"source": source}))
        observed = [(DAY, (seen, "ultraflex_retarget", "video_a", "", "", "", ""))]
        values = match_snapshot(snapshot, "ultraflex", PERIOD, observed)
        assert values.pop((DAY, GOOGLE_KEY)) == AMOUNT
        assert len(values) == 2
        assert all(v == Delivery() for v in values.values())


@pytest.mark.parametrize(
    "overrides",
    [
        {"timezone": "UTC"},
        {"currency": "EUR"},
        {"day": "2025-11-31"},
        {"day": "20251102"},
        {"day": "2025-11-05"},
        {"as_of_utc": "2099-01-01T00:00:00Z"},
        {"as_of_utc": "2025-11-02T03:30:00Z"},
        {"as_of_utc": "2025-11-02T14:00:00+00:00"},
        {"source": "Google"},
        {"source": "bing"},
        {"medium": "paid_social"},
        {"campaign": "other"},
        {"content": "alice@example.invalid"},
        {"content": "https://example.invalid/?gclid=xxx"},
        {"scope": "all"},
        {"scope": "offer"},
        {"destination": "playbook"},
        {"destination": "ultraflex_search"},
        {"scope": "playbook", "destination": "playbook"},
        {"campaign": "ultraflex_pmax", "content": "asset_en"},
        {"campaign_id": ""},
        {"adset_id": "50"},
        {"ad_id": "0"},
        {"ad_id": " 1"},
        {"ad_id": "0009"},
        {"ad_id": "1e9"},
        {"ad_id": "1" * 21},
        {"ad_id": "=1+2"},
        META | {"ad_group_id": "200"},
        {"spend_usd": "NaN"},
        {"spend_usd": "-1.00"},
        {"spend_usd": "0.001"},
        {"spend_usd": ""},
        {"spend_usd": "1e3"},
        {"spend_usd": "1,200"},
        {"clicks": "-3"},
        {"clicks": "3.5"},
        {"impressions": ""},
        {"impressions": "９"},
    ],
)
def test_invalid_later_row_invalidates_whole_file_without_echoing_values(overrides):
    raw = csv_text({}, {"day": NEXT} | overrides)
    with pytest.raises(ValueError, match="^Invalid acquisition snapshot$"):
        parse_snapshot(raw)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ({}, {}),
        ({}, {"destination": "ultraflex_offer"}),
        ({}, {"ad_group_id": "333"}),
        ({}, {"campaign_id": "501", "ad_id": "502"}),
        ({}, {"day": NEXT, "ad_group_id": "", "ad_id": ""}),
        ({}, {"day": NEXT, "as_of_utc": "2025-11-04T07:00:00Z"}),
        ({}, {"day": NEXT, "ad_id": "505", "destination": "ultraflex_offer", "scope": "offer"}),
        (META, META | {"source": "meta"}),
        (META, META | {"content": "image_b"}),
        (META, META | {"content": "image_b", "adset_id": "", "ad_id": ""}),
    ],
)
def test_overlapping_scopes(first, second):
    with pytest.raises(ValueError):
        parse_snapshot(csv_text(first, second))


def test_files_fail_closed_with_redacted_messages(tmp_path, caplog):
    assert read_snapshot("").status == "unconfigured"
    for invalid in (
        "relative.csv",
        "//example.test/file.csv",
        r"\\example.test\file.csv",
        r"\/example.test/file.csv",
        r"\\?\C:\test.csv",
        str(tmp_path),
        str(tmp_path / "never.csv"),
    ):
        assert read_snapshot(invalid).status == "invalid"
    path = tmp_path / "do-not-log.csv"
    raw = csv_text({})
    path.write_text(raw, encoding="utf-8-sig")
    assert read_snapshot(str(path)).status == "ready"
    for value in (
        raw.split("\n")[0],
        raw.replace("clicks,", "contact,"),
        raw.replace("core_en", "alice@example.invalid"),
        raw + "x" * 4_000_000,
    ):
        path.write_text(value, encoding="utf-8")
        rejected = read_snapshot(str(path))
        assert rejected.status == "invalid" and not rejected.rows and not rejected.as_of
        assert not match_snapshot(rejected, "ultraflex", PERIOD, [])
    path.write_bytes(b"\xff\xfe")
    assert read_snapshot(str(path)).status == "invalid"
    assert "alice@" not in caplog.text and "do-not-log" not in caplog.text


def test_dry_run_only_prints_complete_totals_and_source(tmp_path, capsys):
    path = tmp_path / "sample.csv"
    path.write_text(csv_text({}, {"ad_id": "9999"}), encoding="utf-8")
    assert main(["--header"]) == 0
    assert capsys.readouterr().out.strip() == ",".join(HEADER)
    args = [str(path), "--from", DAY.isoformat(), "--through"]
    assert main([*args, DAY.isoformat()]) == 0
    output = capsys.readouterr().out
    assert "google_search,2025-11-04T06:00:00Z,2025-11-02,yes,30.18,24,186" in output
    assert "90071992547409930" not in output
    assert main([*args, NEXT]) == 1
    assert "2025-11-03,no,,," in capsys.readouterr().out
