"""Synthetic stdin and fake transactions only. Never read process input or contact a service."""

import json
from datetime import UTC, datetime, timedelta
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import db as database
from app.services import meta_spend
from scripts import record_meta_report as recorder

NOW = datetime(2023, 11, 7, 5, tzinfo=UTC)
START, END = "2023-11-05", "2023-11-06"


def _id(i):
    # Larger than an exact JavaScript integer. Always generated as a string.
    return str(2**54 + i)


def _entry():
    return dict(account_id=_id(0), date_from=START, date_to=END, native_total_cents=10)


def _reported():
    return dict(
        _entry(),
        daily_total_cents=10,
        amounts={
            "prior_working_capital": 1,
            "education": 2,
            "retarget": 3,
            "social_growth": 4,
        },
    )


def _row(index, day):
    return dict(
        day=day,
        account_id=_id(0),
        campaign_id=_id(10 + index),
        adset_id=_id(20 + index),
        ad_id=_id(30 + index),
        spend_cents=index,
        impressions=5,
        clicks_all=1,
    )


def _verified():
    return dict(_entry(), rows=[_row(i, START if i < 3 else END) for i in range(1, 5)])


def _raw(data):
    return json.dumps(data).encode()


def _read(data, *, reported=True, now=NOW):
    return recorder._validate(BytesIO(_raw(data)), reported=reported, now=now)


@pytest.fixture(autouse=True)
def fake_session(monkeypatch):
    session = MagicMock()
    session.commit, session.rollback = AsyncMock(), AsyncMock()
    session.__aenter__.return_value = session
    factory = MagicMock(return_value=session)
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(meta_spend, "save_import", save)
    return factory, session, save


def test_reported_has_only_fixed_labels():
    account, report = _read(_reported())
    assert account == _id(0)
    assert report.source == "reported" and report.recorded_at == NOW
    assert report.clicks is report.impressions is None and report.days == []
    assert all(row.campaign_id is None for row in report.campaigns)
    assert [(row.label, row.spend_cents) for row in report.campaigns] == [
        ("Prior 2-Year Working Capital", 1),
        ("Education", 2),
        ("UltraFlex Retarget", 3),
        ("Social Growth", 4),
    ]
    assert report.spend_cents == 10


def test_verified_has_exact_ids_and_no_ad_rows_in_report():
    data = _verified()
    account, report = _read(data, reported=False)
    assert account == _id(0)
    assert report.source == "verified_csv" and report.recorded_at == NOW
    assert report.spend_cents == 10 and report.clicks == 4 and report.impressions == 20
    assert [d.spend_cents for d in report.days] == [3, 7]
    assert {row.campaign_id: row.spend_cents for row in report.campaigns} == {
        _id(i + 10): i for i in range(1, 5)
    }
    assert all(row.label is None for row in report.campaigns)
    assert all(v not in report.model_dump_json() for v in (account, _id(21), _id(31)))
    data["rows"][1].update(clicks_all=None)
    partial = _read(data, reported=False)[1]
    assert partial.clicks is None and partial.impressions == 20
    data["rows"][0].update(impressions=None)
    assert _read(data, reported=False)[1].impressions is None


def test_closed_ny_dates_and_explicit_zero_day():
    with pytest.raises(ValueError):
        _read(_reported(), now=NOW - timedelta(seconds=1))
    assert _read(_reported(), now=NOW)
    data = _verified()
    for row in data["rows"]:
        row["day"] = START
    with pytest.raises(ValueError):
        _read(data, reported=False)
    data["rows"].append(_row(0, END) | {"impressions": 0, "clicks_all": 0})
    assert [d.spend_cents for d in _read(data, reported=False)[1].days] == [10, 0]


@pytest.mark.parametrize(
    "override",
    [
        {"account_id": 9},
        {"account_id": "01"},
        {"account_id": "0"},
        {"account_id": "1" * 21},
        {"account_id": "９"},
        {"account_id": "https://example.invalid"},
        {"daily_total_cents": -1},
        {"native_total_cents": 9},
        {"daily_total_cents": 11},
        {"native_total_cents": "10"},
        {"native_total_cents": 2**53},
        {"date_from": END, "date_to": START},
        {"date_from": "2023-11-31"},
        {"date_from": "20231105"},
        {"date_from": "2021-01-01"},
        {"date_to": "2024-01-01"},
        {"date_from": "2023-W44-7"},
        {"date_to": "2023-11-06T23:59:59"},
        {"amounts": []},
        {"amounts": {}},
        {"label": "custom"},
        {"source": "meta_api"},
        {"rows": []},
        {"url": "https://example.invalid"},
        {"user": "forbidden"},
    ],
)
def test_invalid_reported_fields(override):
    with pytest.raises(ValueError):
        _read(_reported() | override)


@pytest.mark.parametrize(
    "field,value",
    [
        ("prior_working_capital", True),
        ("prior_working_capital", 1.0),
        ("education", "2"),
        ("retarget", -3),
        ("retarget", None),
        ("social_growth", 3),
        ("other", 0),
    ],
)
def test_amounts_are_exact_finite_nonnegative_integers(field, value):
    data = _reported()
    data["amounts"][field] = value
    with pytest.raises(ValueError):
        _read(data)


@pytest.mark.parametrize(
    "change",
    [
        {"account_id": _id(1)},
        {"ad_id": "01"},
        {"ad_id": "0"},
        {"ad_id": "4.0"},
        {"ad_id": "1e2"},
        {"ad_id": False},
        {"ad_id": None},
        {"campaign_id": 20},
        {"adset_id": " "},
        {"campaign_id": "https://example.invalid"},
        {"spend_cents": 3},
        {"spend_cents": None},
        {"spend_cents": True},
        {"impressions": False},
        {"clicks_all": -1},
        {"clicks_all": "1"},
        {"day": "2023-11-07"},
        {"day": "2023-11-04"},
        {"metadata": {}},
        {"url": "https://example.invalid"},
        {"adset_id": _id(22)},
        {"ad_id": _id(32)},
        {"ad_id": _id(33)},
        {"ad_id": _id(32), "campaign_id": _id(12), "adset_id": _id(22)},
    ],
)
def test_rejects_malformed_or_inconsistent_ad_days(change):
    data = _verified()
    data["rows"][0].update(change)
    with pytest.raises(ValueError):
        _read(data, reported=False)


def test_verified_requires_every_key_and_bounded_rows(monkeypatch):
    for field in _verified()["rows"][0]:
        data = _verified()
        del data["rows"][0][field]
        with pytest.raises(ValueError):
            _read(data, reported=False)
    for rows in (None, [], {}, [None], [0]):
        with pytest.raises(ValueError):
            _read(_verified() | {"rows": rows}, reported=False)
    monkeypatch.setattr(recorder, "_MAX_ROWS", 3)
    with pytest.raises(ValueError):
        _read(_verified(), reported=False)


def test_single_strict_object_no_floats_or_duplicates(fake_session, monkeypatch, capsys):
    body = _raw(_reported())
    invalid = [
        b"",
        b"null",
        b"[]",
        b"[[]]",
        b"{}",
        b"\xff",
        b"\xef\xbb\xbf" + body,
        body + body,
        body + b"extra",
        b"extra" + body,
        b"[" * 2000 + b"]" * 2000,
        body.replace(b'"account_id":', b'"account_id": "private", "account_id":'),
        body.replace(b'"education":', b'"education": 2, "education":'),
        body.replace(b'"education":', b'"educati\\u006fn": 2, "education":'),
    ]
    invalid.extend(
        body.replace(b'"education": 2', b'"education": ' + n)
        for n in [b"2.0", b"2e0", b"2E+0", b"Infinity", b"NaN", b"-0", b"2" * 1000]
    )
    for record in invalid:
        assert recorder.main(["--reported", "--apply"], stream=BytesIO(record)) == 2
    monkeypatch.setattr(recorder, "_LIMIT", len(body) - 1)
    assert recorder.main(["--reported", "--apply"], stream=BytesIO(body)) == 2
    assert recorder.main(["--reported"], stream=BytesIO(_raw(_verified()))) == 2
    fake_session[0].assert_not_called()
    out, err = capsys.readouterr()
    assert not out and _id(0) not in err and "private" not in err


@pytest.mark.parametrize(
    "opts",
    [
        [],
        ["--app"],
        ["--apply"],
        ["--reported", "--verified-csv"],
        ["--verified-csv", "--apply", "--apply"],
        ["--reported", "--reported"],
        ["--file", "/private/test"],
        ["--reported", "https://example.invalid"],
    ],
)
def test_no_unexpected_or_ambiguous_cli_arguments(opts, capsys, fake_session):
    assert recorder.main(opts, stream=BytesIO(_raw(_reported()))) == 2
    out, err = capsys.readouterr()
    assert not out and "example.invalid" not in err and "/private" not in err
    fake_session[0].assert_not_called()


@pytest.mark.parametrize(
    "flag,make,source",
    [
        ("--reported", _reported, "reported"),
        ("--verified-csv", _verified, "verified_csv"),
    ],
)
def test_dry_run_is_default_and_opens_no_session(flag, make, source, capsys, fake_session):
    assert recorder.main([flag], stream=BytesIO(_raw(make()) + b"\n")) == 0
    out, err = capsys.readouterr()
    assert not err and json.loads(out) == {"source": source, "status": "dry_run"}
    fake_session[0].assert_not_called()


@pytest.mark.parametrize(
    "flag,make,changed",
    [
        ("--reported", _reported, True),
        ("--verified-csv", _verified, True),
        ("--reported", _reported, False),
        ("--verified-csv", _verified, False),
    ],
)
def test_apply_and_duplicate(flag, make, changed, capsys, fake_session):
    factory, db, save = fake_session
    save.return_value = changed
    assert recorder.main(["--apply", flag], stream=BytesIO(_raw(make()))) == 0
    out, err = capsys.readouterr()
    assert not err and json.loads(out)["status"] == ("saved" if changed else "unchanged")
    assert _id(0) not in out and _id(11) not in out
    factory.assert_called_once_with()
    save.assert_awaited_once()
    assert save.await_args.args == (db,) and save.await_args.kwargs["account_id"] == _id(0)
    assert save.await_args.kwargs["report"].source == (
        "reported" if flag == "--reported" else "verified_csv"
    )
    assert db.commit.await_count == int(changed)
    assert db.rollback.await_count == int(not changed)


@pytest.mark.parametrize("failure", ["save", "commit", "invalid_return"])
def test_failed_apply_rolls_back_without_echo(failure, capsys, fake_session):
    _, db, save = fake_session
    if failure == "invalid_return":
        save.return_value = None
    else:
        target = save if failure == "save" else db.commit
        target.side_effect = RuntimeError("private /private/path https://example.invalid")
    assert recorder.main(["--reported", "--apply"], stream=BytesIO(_raw(_reported()))) == 1
    out, err = capsys.readouterr()
    assert not out and "private" not in err and "example.invalid" not in err
    db.rollback.assert_awaited_once()
    assert db.commit.await_count == int(failure == "commit")
