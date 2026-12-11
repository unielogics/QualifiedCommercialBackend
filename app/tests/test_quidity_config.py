"""Credential-name compatibility and fail-closed precedence; synthetic sources only."""

import os
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.config import Settings
from app.services import quidity_client as client


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    # Do not load developer credentials or the repository's local .env.
    monkeypatch.setattr(os, "environ", {})


def configured(monkeypatch, **values):
    settings = Settings(_env_file=None, **values)
    monkeypatch.setattr(client, "get_settings", lambda: settings)
    return settings, client.configuration()


def test_no_keys_is_disabled(monkeypatch):
    settings, (_base, key, environment) = configured(monkeypatch)
    assert settings.quidity_flex_api_key is None and key == ""
    assert environment == "sandbox" and not client.configured()


@pytest.mark.parametrize("source", ["constructor", "environment", "dotenv"])
async def test_legacy_only_still_configures_existing_sandbox(monkeypatch, tmp_path, source):
    values = {}
    if source == "constructor":
        values["quidity_partner_api_key"] = "qd_test_synthetic_legacy"
    elif source == "environment":
        monkeypatch.setenv("QUIDITY_PARTNER_API_KEY", "qd_test_synthetic_legacy")
    else:
        path = tmp_path / "synthetic.env"
        path.write_text("QUIDITY_PARTNER_API_KEY=qd_test_synthetic_legacy\n")
        values["_env_file"] = path
    settings = Settings(**{"_env_file": None, **values})
    monkeypatch.setattr(client, "get_settings", lambda: settings)
    assert settings.quidity_flex_api_key is None
    assert client.configuration() == (client.SANDBOX_URL, "qd_test_synthetic_legacy", "sandbox")
    assert client.configured()


@pytest.mark.parametrize("value", ["qd_test_synthetic_flex", ""])
@pytest.mark.parametrize("source", ["constructor", "environment", "dotenv"])
def test_canonical_value_or_blank_wins_over_legacy_from_any_source(
    monkeypatch, tmp_path, value, source
):
    monkeypatch.setenv("QUIDITY_PARTNER_API_KEY", "qd_live_synthetic_wrong_environment")
    values = {"_env_file": None, "quidity_partner_api_key": "qd_test_synthetic_legacy_init"}
    if source == "constructor":
        values["quidity_flex_api_key"] = value
    elif source == "environment":
        monkeypatch.setenv("QUIDITY_FLEX_API_KEY", value)
    else:
        path = tmp_path / "synthetic.env"
        path.write_text(f"QUIDITY_FLEX_API_KEY={value}\n")
        values["_env_file"] = path
    settings = Settings(**values)
    monkeypatch.setattr(client, "get_settings", lambda: settings)
    assert settings.quidity_flex_api_key == value
    assert client.configuration()[1] == value
    assert client.configured() is bool(value)


@pytest.mark.parametrize("value", ["", "qd_test_synthetic_init"])
def test_constructor_canonical_preserves_source_priority(monkeypatch, value):
    monkeypatch.setenv("QUIDITY_FLEX_API_KEY", "qd_test_synthetic_environment")
    _settings, (_base, key, _env) = configured(
        monkeypatch, quidity_flex_api_key=value, quidity_partner_api_key="qd_test_synthetic_legacy"
    )
    assert key == value


@pytest.mark.parametrize(
    "name", ["QUIDITY_FLEX_API_KEY", "quidity_flex_api_key", "Quidity_Flex_Api_Key"]
)
def test_case_insensitive_environment_and_explicit_blank(monkeypatch, name):
    monkeypatch.setenv(name, "")
    monkeypatch.setenv("QUIDITY_PARTNER_API_KEY", "qd_test_synthetic_legacy")
    _settings, (_base, key, _env) = configured(monkeypatch)
    assert key == "" and not client.configured()


def test_environment_blank_blocks_dotenv_canonical_and_legacy(monkeypatch, tmp_path):
    path = tmp_path / "synthetic.env"
    path.write_text(
        "QUIDITY_FLEX_API_KEY=qd_test_synthetic_file\nQUIDITY_PARTNER_API_KEY=qd_test_synthetic_legacy\n"
    )
    monkeypatch.setenv("QUIDITY_FLEX_API_KEY", "")
    settings = Settings(_env_file=path)
    monkeypatch.setattr(client, "get_settings", lambda: settings)
    assert client.configuration()[1] == "" and not client.configured()


def test_last_dotenv_file_explicit_blank_wins(monkeypatch, tmp_path):
    first, last = tmp_path / "first.env", tmp_path / "last.env"
    first.write_text("QUIDITY_FLEX_API_KEY=qd_test_synthetic_file\n")
    last.write_text("QUIDITY_FLEX_API_KEY=\nQUIDITY_PARTNER_API_KEY=qd_test_synthetic_legacy\n")
    settings = Settings(_env_file=(first, last))
    monkeypatch.setattr(client, "get_settings", lambda: settings)
    assert client.configuration()[1] == "" and not client.configured()


def test_flex_exception_does_not_change_other_providers_empty_behavior(monkeypatch, tmp_path):
    path = tmp_path / "synthetic.env"
    path.write_text(
        "ISOFTPULL_PRIVATE_KEY=synthetic_unrelated_file\nQUIDITY_PARTNER_API_KEY=qd_test_synthetic_legacy\n"
    )
    monkeypatch.setenv("ISOFTPULL_PRIVATE_KEY", "")
    monkeypatch.setenv("QUIDITY_FLEX_API_KEY", "")
    settings = Settings(_env_file=path)
    assert settings.isoftpull_private_key == "synthetic_unrelated_file"
    assert settings.quidity_flex_api_key == ""


def test_source_prefix_option_is_preserved(monkeypatch):
    monkeypatch.setenv("QC_QUIDITY_FLEX_API_KEY", "")
    monkeypatch.setenv("QC_QUIDITY_PARTNER_API_KEY", "qd_test_synthetic_legacy")
    settings = Settings(_env_file=None, _env_prefix="QC_")
    monkeypatch.setattr(client, "get_settings", lambda: settings)
    assert client.configuration()[1] == "" and not client.configured()


@pytest.mark.parametrize(
    "key", ["qd_live_synthetic_other_environment", "synthetic_wrong_product_key", " "]
)
async def test_invalid_canonical_never_uses_valid_legacy_or_sends_http(monkeypatch, key):
    settings = Settings(
        _env_file=None,
        quidity_flex_api_key=key,
        quidity_partner_api_key="qd_test_synthetic_legacy",
    )
    monkeypatch.setattr(client, "get_settings", lambda: settings)
    transport = AsyncMock(side_effect=AssertionError("No HTTP for invalid canonical configuration"))
    monkeypatch.setattr(client, "_request", transport)
    assert not client.configured()
    with pytest.raises(ValueError):
        client.configuration()
    with pytest.raises(client.QuidityError) as error:
        await client.create_application({}, str(uuid4()), "sandbox")
    assert error.value.code == "not_configured"
    assert error.value.observation["http_status"] is None
    transport.assert_not_awaited()
