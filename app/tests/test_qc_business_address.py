"""Synthetic QC-only address checks; no customer records or provider delivery."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import fitz
import pytest
from fastapi import HTTPException

from app import config
from app.dealer_os.services import contract_fill
from app.enums import ContractType, Role
from app.qc_address import (
    LEGACY_QC_ADDRESS,
    LEGACY_QC_CITY,
    LEGACY_QC_STREET,
    QC_ADDRESS,
    QC_CITY,
    QC_STREET,
)
from app.routers import application_communications, contracts
from app.schemas.settings import BlueprintBrandingSettings, LetterheadSettings
from app.services import contract_templates as tpl
from app.services import email_marketing, prospect_outreach

RPA = ContractType.REFERRAL_PROTECTION


def test_firm_defaults_and_retired_runtime_overrides(monkeypatch):
    assert QC_ADDRESS == "275 Huyler St, Hackensack, NJ 07606"
    for key in ("PROSPECT_MAILING_ADDRESS", "QC_NOTICE_ADDRESS"):
        monkeypatch.delenv(key, raising=False)
    settings = config.Settings(_env_file=None)
    assert settings.prospect_mailing_address == settings.qc_notice_address == QC_ADDRESS
    monkeypatch.setenv("PROSPECT_MAILING_ADDRESS", LEGACY_QC_ADDRESS)
    monkeypatch.setenv("QC_NOTICE_ADDRESS", "14 53rd Street #408N,  Brooklyn, NY 11232")
    settings = config.Settings(_env_file=None)
    assert settings.prospect_mailing_address == settings.qc_notice_address == QC_ADDRESS
    other = "123 Example Ave, Brooklyn, NY 11232"
    custom = config.Settings(_env_file=None, prospect_mailing_address=other, qc_notice_address=other)
    assert custom.prospect_mailing_address == custom.qc_notice_address == other
    assert config.Settings(_env_file=None, prospect_mailing_address="").prospect_mailing_address == ""


def test_firm_letterhead_defaults_do_not_replace_other_locations():
    prior = LetterheadSettings(office_address_line_1=LEGACY_QC_STREET, office_address_line_2=LEGACY_QC_CITY)
    assert (prior.office_address_line_1, prior.office_address_line_2) == (QC_STREET, QC_CITY)
    assert LetterheadSettings().office_address_line_1 == QC_STREET
    placeholder = LetterheadSettings(
        office_address_line_1="123 Financial Way, Suite 400", office_address_line_2="Garfield, NJ 07026",
    )
    assert (placeholder.office_address_line_1, placeholder.office_address_line_2) == (QC_STREET, QC_CITY)
    custom_city = LetterheadSettings(
        office_address_line_1="123 Example Ave", office_address_line_2="Garfield, NJ 07026",
    )
    assert custom_city.office_address_line_2 == "Garfield, NJ 07026"
    brand = BlueprintBrandingSettings(address_line1=LEGACY_QC_STREET, address_line2=LEGACY_QC_CITY)
    assert (brand.address_line1, brand.address_line2) == (QC_STREET, QC_CITY)
    custom = LetterheadSettings(office_address_line_1="123 Example Ave", office_address_line_2=LEGACY_QC_CITY)
    assert (custom.office_address_line_1, custom.office_address_line_2) == ("123 Example Ave", LEGACY_QC_CITY)


@pytest.mark.asyncio
@pytest.mark.parametrize("locale", ["en", "es"])
async def test_synthetic_email_previews_use_current_footer(monkeypatch, locale):
    settings = config.Settings(_env_file=None, prospect_mailing_address=LEGACY_QC_ADDRESS)
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    monkeypatch.setattr(prospect_outreach, "get_settings", lambda: settings)
    payload = email_marketing.CampaignPreview(
        subject="Example", body_html="<p>Example</p>", filters={"locale": locale}, sample_mode="example",
    )
    preview = await email_marketing.preview_campaign(None, payload)
    assert preview["eligible_count"] == 0 and preview["sample_id"] is None
    footer = prospect_outreach._locked_footer(
        signature=[], attachment_names=[], unsubscribe_url="https://example.invalid/optout",
        test_mode=True, artifact_locale=locale,
    )
    for copy in (preview["body_text"], preview["body_html"], footer):
        assert QC_ADDRESS in copy and LEGACY_QC_STREET not in copy


@pytest.mark.asyncio
async def test_saved_signature_rendered_without_editing_saved_template():
    template = {"text": f"Qualified Commercial\n{LEGACY_QC_STREET}\n{LEGACY_QC_CITY}"}
    row = SimpleNamespace(data={"email_footer": template})
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: row)))
    footer = await application_communications._email_footer(db, SimpleNamespace(name="Fixture", email="test@example.invalid"))
    assert QC_ADDRESS in footer and LEGACY_QC_STREET not in footer
    assert LEGACY_QC_STREET in template["text"]


def test_new_referral_terms_and_historical_signed_defaults_are_distinct():
    current = tpl.render_contract_document(RPA, {})
    prior = tpl.render_contract_document(RPA, {}, document_version="2026-08-05-1")
    assert (current.document_version, prior.document_version) == ("2026-12-25-1", "2026-08-05-1")
    assert current.plain_text.count(QC_STREET) >= 2 and QC_CITY in current.plain_text
    assert LEGACY_QC_STREET not in current.plain_text
    assert prior.plain_text.count(LEGACY_QC_STREET) >= 2 and LEGACY_QC_CITY in prior.plain_text
    assert QC_STREET not in prior.plain_text
    assert tpl.contract_document_hash(prior) != tpl.contract_document_hash(current)
    assert tpl.render_contract_document(RPA, {}) == current


@pytest.mark.asyncio
async def test_authorized_signed_referral_status_replays_prior_defaults(monkeypatch):
    user = SimpleNamespace(referral_partner_company_id=uuid4(), role=Role.SUPER_ADMIN)
    prior = SimpleNamespace(
        field_values={}, signed_at=datetime(2026, 9, 1, tzinfo=UTC), certificate_s3_key=None,
        document_version="2026-08-05-1",
    )
    monkeypatch.setattr(contracts, "_can_sign_platform_access", AsyncMock(return_value=False))
    monkeypatch.setattr(contracts, "approved_firm_owner_application", AsyncMock(return_value=None))
    monkeypatch.setattr(contracts, "signed_company_agreement", AsyncMock(return_value=prior))
    monkeypatch.setattr(tpl, "presign_private_s3_object", lambda *_: None)
    status = await contracts.contract_status(RPA, user, None)
    assert status.document_version == prior.document_version
    assert LEGACY_QC_ADDRESS in status.document.model_dump_json()
    assert LEGACY_QC_ADDRESS in {field.default for field in status.fields}
    assert prior.field_values == {}


@pytest.mark.asyncio
async def test_stale_referral_payload_must_reload_before_signing():
    fields = {"qc_notice_address_line1": LEGACY_QC_STREET}
    with pytest.raises(HTTPException) as render:
        await contracts.contract_render(RPA, contracts.ContractRenderRequest(field_values=fields))
    assert render.value.status_code == 409
    with pytest.raises(HTTPException) as sign:
        await contracts.sign_referral_protection(contracts.ContractSignRequest(
            typed_name="Example", esign_consent=True, signature_data_url="unused", field_values=fields,
        ), None, None)
    assert sign.value.status_code == 409
    assert not tpl.has_retired_referral_address({"referral_partner_notice_address_line1": LEGACY_QC_STREET})


def test_consulting_contract_pdf_fills_company_address_only():
    with fitz.open() as template:
        page = template.new_page()
        for index in range(18):
            page.insert_text((30, 50 + index * 25), "_" * 54)
        source = template.tobytes()
    result = contract_fill.fill_pdf(
        "consulting_agreement", source, {"qc_address": contract_fill.QC_ADDRESS, "client_address": "123 Example Ave"},
    )
    with fitz.open(stream=result.pdf, filetype="pdf") as output:
        rendered = output[0].get_text()
    assert result.placed["qc_address"] == QC_ADDRESS
    assert QC_ADDRESS in rendered and LEGACY_QC_STREET not in rendered
    assert "123 Example Ave" in rendered
