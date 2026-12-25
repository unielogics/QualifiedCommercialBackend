"""Versioned blueprint reports, private PDF jobs and restricted accountant delivery."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.blueprint import BlueprintDelivery, BlueprintSnapshot
from app.models.bucket import BucketFile, BucketFileAnalysis, BucketShare, BucketUploadLink
from app.models.public_underwriting_intake import PublicUnderwritingIntake
from app.services import working_capital_alerts
from app.services.blueprint_pdf import DEFAULT_BRANDING, PDF_TEMPLATE_VERSION, render_blueprint_pdf


def fingerprint(value: dict) -> str:
    def stable(item):
        if isinstance(item, dict):
            return {
                key: stable(val)
                for key, val in item.items()
                if key not in {"checked_at", "calculated_at", "generated_at"}
            }
        return [stable(val) for val in item] if isinstance(item, (list, tuple)) else item

    return hashlib.sha256(
        json.dumps(
            stable(value), sort_keys=True, separators=(",", ":"), default=str, allow_nan=False
        ).encode()
    ).hexdigest()


def planning_year(answers: dict) -> int:
    value = answers.get("forecast_year")
    now = datetime.now(UTC).year
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and now - 1 <= value <= now + 3
        else now
    )


def report_copy(answers: dict, current: dict, prospective: dict | None, locale: str, *, evidence: dict | None = None, playbook_only: bool = False) -> dict:
    from app.services.blueprint_accountant import accountant_worksheet
    es = locale == "es"

    def t(en, spanish):
        return spanish if es else en

    def client_view(data):
        if not data:
            return data
        value = {key: val for key, val in data.items() if key != "configuration_issues"}
        value["program_results"] = []
        for source in data.get("program_results", []):
            row = dict(source)
            readiness = dict(row.get("readiness") or {})
            readiness.pop("issues", None)
            row["readiness"] = readiness
            if not es:
                row["screening_reasons"] = [
                    "A published eligibility check still needs confirmed information." if re.search(r"\b[a-z_]+ (?:gte|lte|eq|gt|lt|present)\b", str(reason)) else reason
                    for reason in row.get("screening_reasons", [])]
            if es:
                row["screening_reasons"] = (
                    ["Confirme los datos pendientes con su equipo de financiamiento."]
                    if row.get("screening_reasons")
                    else []
                )
                row["missing_information"] = (
                    ["Se requieren datos adicionales para este programa."]
                    if row.get("missing_information")
                    else []
                )
                row["disclosures"] = [
                    "Escenario condicional sujeto a evidencia y revisión del prestamista."
                ]
            value["program_results"].append(row)
        return value

    current, prospective = client_view(current), client_view(prospective)
    missing = list(current.get("missing_information") or [])
    actions = []
    requirements = [row["input_requirements"] for row in current.get("program_results", []) if row.get("input_requirements")]
    needs_tax = any(row.get("tax_earnings") for row in requirements) if requirements else True
    needs_reported_revenue = any(row.get("reported_revenue") for row in requirements) if requirements else True
    needs_bank = playbook_only or any(row.get("bank_statements") for row in requirements)
    if (needs_tax and answers.get("tax_income") is None) or (needs_reported_revenue and answers.get("annual_revenue") is None):
        actions.append(
            {
                "key": "tax",
                "label": t(
                    "Add your latest business tax return or enter its revenue and income lines.",
                    "Agregue su última declaración comercial o ingrese sus lineas de ingresos y ganancia.",
                ),
            }
        )
    if needs_bank and (not answers.get("bank_months") or any("bank" in item.casefold() or "deposit" in item.casefold() for item in missing)):
        label = (
            t("Connect your business bank in Plaid. Six complete months are preferred; three are needed for analysis.",
              "Conecte la banca de su negocio en Plaid. Se recomiendan seis meses completos; se necesitan tres para el análisis.")
            if answers.get("public_flow_version") == 3 else t(
                "Connect your business bank or upload complete bank statement PDFs. Review the extracted figures with your accountant.",
                "Conecte su cuenta comercial o cargue estados bancarios completos en PDF. Revise las cifras extraídas con su contador.")
        )
        actions.append({"key": "bank", "label": label})
    if answers.get("has_term_loans") is None:
        actions.append(
            {
                "key": "term_loans",
                "label": t(
                    "Confirm whether you currently have term loans.",
                    "Confirme si tiene prestamos a plazo vigentes.",
                ),
            }
        )
    if answers.get("more_than_two_mcas") is None:
        actions.append(
            {
                "key": "mcas",
                "label": t(
                    "Confirm whether you have more than two active MCAs.",
                    "Confirme si tiene más de dos MCA activos.",
                ),
            }
        )
    monthly_debt = answers.get("current_monthly_debt_payments")
    scalar_debt_known = (
        isinstance(monthly_debt, (int, float))
        and not isinstance(monthly_debt, bool)
        and 0 <= monthly_debt < float("inf")
    )
    if (
        answers.get("debts") is None
        and answers.get("no_debt") is not True
        and not scalar_debt_known
        and (not requirements or any(row.get("debt_payments") or row.get("debt_balances") for row in requirements))
    ):
        actions.append(
            {
                "key": "debt",
                "label": t(
                    "Confirm current debt payments, or explicitly confirm there is no debt.",
                    "Confirme los pagos de deuda actuales o que no tiene deudas.",
                ),
            }
        )
    actions.append(
        {
            "key": "accountant",
            "label": t(
                "Review the next-return plan with your accountant." if needs_tax else "Review the selected bank analysis with your accountant or funding team.",
                "Revise el plan de su próxima declaración con su contador." if needs_tax else "Revise el análisis bancario seleccionado con su contador o equipo financiero.",
            ),
        }
    )
    requested = answers.get("requested_amount", answers.get("requested_2027_amount"))
    amounts = [
        scenario["financing_amount"]
        for program in current.get("program_results", [])
        for scenario in program.get("scenarios", [])
        if isinstance(scenario.get("financing_amount"), (int, float))
        and not isinstance(scenario.get("financing_amount"), bool)
    ]
    comparison = {
        "state": "pending",
        "requested_amount": requested,
        "minimum": None,
        "maximum": None,
    }
    summary = t(
        "Your saved figures, conditional program scenarios and next actions are together in this blueprint. Pending items can be completed in your private room.",
        "Sus cifras guardadas, escenarios condicionales y próximos pasos están reunidos aquí. Complete lo pendiente en su sala privada.",
    )
    if (
        amounts
        and isinstance(requested, (int, float))
        and not isinstance(requested, bool)
        and requested > 0
    ):
        lower, upper = min(amounts), max(amounts)
        state = "above" if requested > upper else "below" if requested < lower else "within"
        comparison.update(state=state, minimum=lower, maximum=upper)
        phrase = (
            t("above", "por encima de")
            if state == "above"
            else t("below", "por debajo de")
            if state == "below"
            else t("within", "dentro de")
        )
        summary = (
            f"Your ${requested:,.0f} borrowing goal is {phrase} the conditional modeled capacity range of ${lower:,.0f} - ${upper:,.0f}. Review the supporting financial figures and next actions with your accountant; lender review remains required."
            if not es
            else f"Su objetivo de ${requested:,.0f} está {phrase}l rango condicional estimado de ${lower:,.0f} - ${upper:,.0f}. Revise las cifras financieras y próximos pasos con su contador; se requiere revisión del prestamista."
        )
    status = current.get("status", "needs_information")
    return {
        "version": 2 if playbook_only else 1,
        "status": status,
        "headline": t(
            "Your next funding conversation starts here.",
            "Su próxima conversacion de financiamiento empieza aqui.",
        ),
        "summary": summary,
        "goal_comparison": comparison,
        "facts": answers,
        "current": current,
        "prospective": prospective,
        "program_results": current.get("program_results", []),
        "missing_information": missing,
        "actions": actions,
        "forecast_year": planning_year(answers),
        "borrowing_year": answers.get("borrowing_year") or 2027,
        "accountant_guide": [
            t(
                "Reconcile business revenue with deposits; separate transfers and loan proceeds.",
                "Concilie los ingresos con depósitos; separe transferencias y fondos de prestamos.",
            ),
            t(
                "Document potential lender add-backs, including current-period interest, depreciation and amortization; acceptance varies by program.",
                "Documente posibles ajustes crediticios, incluidos intereses, depreciación y amortización del periodo; la aceptacion varia por programa.",
            ),
            t(
                "Review supportable earnings targets for the next unfiled return. Filed facts remain unchanged and proposed tax treatment requires professional review.",
                "Revise objetivos de ganancias justificables para la próxima declaración. Los datos declarados se conservan y el tratamiento fiscal propuesto requiere revisión profesional.",
            ),
        ] if needs_tax else [
            t("Review the selected bank-statement period, deposit exclusions, withdrawals and balance checks with your accountant or funding team.",
              "Revise el período bancario, las exclusiones de depósitos, retiros y saldos con su contador o equipo financiero."),
            t("Separate business receipts from transfers and borrowed funds. Unselected metrics do not become requirements for this program.",
              "Separe los cobros comerciales de transferencias y fondos prestados. Las métricas no seleccionadas no son requisitos de este programa."),
        ],
        "accountant_worksheet": accountant_worksheet(answers, current, evidence, locale=locale),
        "resources": [
            {
                "label": t("Download the funding blueprint workbook (English PDF)", "Descargue el cuaderno de preparación financiera (PDF en inglés)"),
                "url": "https://qualifiedcommercial.com/resources/funding-blueprint.pdf",
            },
            {
                "label": t(
                    "Download the funding preparation guide (PDF)",
                    "Descargue la guía de preparacion (PDF)",
                ),
                "url": "https://qualifiedcommercial.com/resources/funding-preparation-guide-"
                + ("es" if es else "en")
                + ".pdf",
            },
            {
                "label": t(
                    "IRS business recordkeeping guide", "Guía del IRS sobre registros comerciales"
                ),
                "url": "https://www.irs.gov/businesses/small-businesses-self-employed/recordkeeping",
            },
            {
                "label": t("Tax and funding readiness", "Preparacion fiscal y financiera"),
                "url": "https://qualifiedcommercial.com/"
                + ("es/" if es else "")
                + "tax-and-funding-readiness",
            },
        ],
        "disclosures": [
            t(
                "Modeled capacity uses owner-confirmed assessment inputs and is educational and conditional. Source discrepancies require review; it is not verified underwriting EBITDA, approval, a credit decision or an offer.",
                "La capacidad estimada usa datos confirmados por el titular y es educativa y condicional. Las diferencias con fuentes requieren revisión; no es EBITDA verificado, aprobación, decisión crediticia ni oferta.",
            )
        ],
    }


def prospective_answers(answers: dict) -> dict | None:
    """The UI asks for hypothetical full-year profit, not a historical return edit."""
    if answers.get("planned_tax_income") is None:
        return None
    return {
        **answers,
        "tax_income": answers["planned_tax_income"],
        "tax_year": planning_year(answers),
        "period_months": 12,
        "scenario_basis": "prospective",
        # Each forecast value needs its own explicit support. Current debts and
        # selected bank constraints remain held constant for this illustration.
        "annual_revenue": answers.get("planned_annual_revenue"),
        **{key: answers.get("planned_" + key) for key in ("interest", "depreciation", "amortization")},
    }


async def snapshot_for(db: AsyncSession, intake, profile) -> tuple[BlueprintSnapshot, UUID | None]:
    """Return the immutable report and any new staff receipt to dispatch after commit."""
    from app.services.blueprint_programs import build_blueprint_program_report

    # Serialize all new snapshots for this file, including retries from another tab.
    intake = (
        await db.execute(
            select(PublicUnderwritingIntake)
            .where(PublicUnderwritingIntake.id == intake.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    state = dict(intake.intake_state or {})
    draft = dict(state.get("blueprint") or {})
    answers = dict(draft.get("answers") or {})
    from app.services import blueprint_mobile, blueprint_verification
    from app.services.blueprint_forecast import (
        allowed_tax_what_if,
        forecast_preview,
        post_funding_plan,
        projected_answers,
    )

    evidence = await suggested_evidence(db, intake)
    mobile = blueprint_verification.mobile(intake)
    answers = blueprint_mobile.assessable_answers(intake, answers, evidence)
    progress = blueprint_mobile.evidence_progress(answers, evidence) if mobile else {}
    awaiting_tax = bool(progress.get("tax_upload_required") and progress.get("tax_status") != "ready")
    current = await build_blueprint_program_report(db, answers, playbook_only=True)
    prospective = None
    forecast = forecast_preview(answers, evidence) if mobile else None
    planned = projected_answers(answers, forecast) if forecast else prospective_answers(answers)
    if planned is not None:
        prospective = await build_blueprint_program_report(db, planned, playbook_only=True)
        prospective = {**prospective, "conditional": True, "requires_accountant_review": True}
    report = report_copy(answers, current, prospective, intake.preferred_language, evidence=evidence, playbook_only=True)
    if mobile:
        report.update(version=3, mobile=True, evidence_progress=progress, upload_pending=awaiting_tax)
        # The portal reads the draft through its dedicated review endpoint, never from a downloadable report.
        report["forecast"] = forecast if forecast and forecast["confirmed"] else {
            "year": forecast["year"], "filed_year": forecast["filed_year"], "baseline": forecast["baseline"],
            "missing": forecast["missing"], "period": forecast["period"], "confirmed": False,
        }
        report["cpa_what_if"] = allowed_tax_what_if(answers, forecast)
        report["post_funding"] = post_funding_plan(answers)
        if not forecast["confirmed"]:
            report["actions"].insert(0, {
                "key": "forecast", "label": "Review the forecast assumptions in your private playbook."
                if intake.preferred_language != "es" else "Revise los supuestos del pronóstico en su plan privado.",
            })
        report["goal_comparison"] = {"requested_amount": answers.get("requested_amount"), "state": "per_program"}
    from pydantic import ValidationError

    from app.models.app_settings import AppSettings
    from app.schemas.settings import BlueprintBrandingSettings

    settings_row = (await db.execute(select(AppSettings.data).limit(1))).scalar_one_or_none()
    raw_brand = settings_row.get("blueprint_branding") if isinstance(settings_row, dict) else None
    raw_brand = raw_brand if isinstance(raw_brand, dict) else {}
    known_brand = {
        key: value
        for key, value in raw_brand.items()
        if key in BlueprintBrandingSettings.model_fields
    }
    try:
        brand = BlueprintBrandingSettings.model_validate(
            {**DEFAULT_BRANDING, **BlueprintBrandingSettings().model_dump(), **known_brand}
        )
    except ValidationError:
        brand = BlueprintBrandingSettings()
    report["branding"] = brand.model_dump(mode="json")
    # New renderer releases create a new immutable PDF even when inputs match.
    report["pdf_template_version"] = PDF_TEMPLATE_VERSION
    # Evidence changes invalidate the snapshot even before the owner accepts suggested values.
    files = (
        await db.execute(
            select(BucketFile.id, BucketFile.content_hash, BucketFile.status).where(
                BucketFile.bucket_id == intake.bucket_id,
                BucketFile.deleted_at.is_(None),
                BucketFile.source_entity_type.is_distinct_from("blueprint"),
            )
        )
    ).all()
    contact = {
        "name": intake.full_name,
        "email": intake.email,
        "business_name": intake.business_name,
    }
    mark = fingerprint(
        {
            "report": report,
            "contact": contact,
            "locale": intake.preferred_language,
            "evidence": sorted((str(f[0]), f[1], f[2]) for f in files),
        }
    )
    row = (
        await db.execute(
            select(BlueprintSnapshot).where(
                BlueprintSnapshot.intake_id == intake.id,
                BlueprintSnapshot.input_fingerprint == mark,
            )
        )
    ).scalar_one_or_none()
    receipt = None
    if row is None:
        row = BlueprintSnapshot(
            intake_id=intake.id,
            profile_id=profile.id,
            input_fingerprint=mark,
            report=report,
            pdf_status="waiting_evidence" if awaiting_tax else "queued",
            contact=contact,
            locale=intake.preferred_language,
        )
        db.add(row)
        await db.flush()
        if (
            not awaiting_tax
            and intake.source_kind == "public_form"
            and intake.referral_source == "capital_blueprint"
            and state.get("experience_mode") == "blueprint"
        ):
            # Under the intake lock, ignore edits and template revisions even
            # for completed playbooks that predate the notification ledger.
            prior = await db.scalar(
                select(BlueprintSnapshot.id).where(
                    BlueprintSnapshot.intake_id == intake.id,
                    BlueprintSnapshot.id != row.id,
                    BlueprintSnapshot.pdf_status != "waiting_evidence",
                ).limit(1)
            )
            if prior is None:
                receipt = await working_capital_alerts.queue_playbook(db, intake.id, completed=True)
    return row, receipt


def snapshot_read(row: BlueprintSnapshot) -> dict:
    # The generated PDF uses the full immutable report. Interactive screens focus on the preparation plan.
    es = row.locale == "es"
    report = {
        key: value for key, value in row.report.items()
        if key not in {"current", "prospective", "program_results", "goal_comparison", "missing_information", "status", "forecast", "cpa_what_if", "post_funding"}
    }
    report["headline"] = "Su plan personalizado está listo" if es else "Your funding playbook"
    report["summary"] = (
        "Revise sus cifras y próximos pasos. Su PDF reúne el plan para conversar con su contador."
        if es else "Review your figures and next steps. Your PDF brings the plan together for your accountant."
    )
    worksheet = report.get("accountant_worksheet")
    if worksheet:
        report["accountant_worksheet"] = {**worksheet, "next_return_targets": []}
        for key in ("pending_program_count", "planning_note"):
            report["accountant_worksheet"].pop(key, None)
    report["program_results"] = []
    return {
        "snapshot_id": str(row.id),
        "report": report,
        "pdf_status": row.pdf_status,
        "pdf_file_id": str(row.pdf_file_id) if row.pdf_file_id else None,
    }


async def scoped_snapshot(db, intake, snapshot_id=None):
    query = select(BlueprintSnapshot).where(BlueprintSnapshot.intake_id == intake.id)
    query = (
        query.where(BlueprintSnapshot.id == snapshot_id)
        if snapshot_id
        else query.order_by(BlueprintSnapshot.created_at.desc()).limit(1)
    )
    row = (await db.execute(query)).scalar_one_or_none()
    if row is None:
        raise HTTPException(404, "Blueprint version not found")
    return row


def cover_url(intake, row):
    if row.pdf_status != "ready" or not row.report.get("mobile"):
        return None
    from app.services.payment_authorization import presign_private_s3_object

    key = f"{get_settings().buckets_s3_prefix}/blueprints/{intake.bucket_id}/{row.id}-cover.png"
    return presign_private_s3_object(key, ttl_seconds=900)


async def pdf_link(db, intake, snapshot_id=None):
    from app.services.payment_authorization import presign_private_s3_object

    row = await scoped_snapshot(db, intake, snapshot_id)
    if row.pdf_status != "ready" or row.pdf_file_id is None:
        return {"status": row.pdf_status, "snapshot_id": str(row.id)}
    file = await db.get(BucketFile, row.pdf_file_id)
    if file is None or file.bucket_id != intake.bucket_id or file.deleted_at:
        raise HTTPException(404, "Blueprint PDF not found")
    url = presign_private_s3_object(
        file.s3_key, download_filename=file.file_name, version_id=file.s3_version_id
    )
    if not url:
        raise HTTPException(503, "Private PDF download is temporarily unavailable")
    return {"url": url, "filename": file.file_name}


def _protect_pin(pin):
    from app.services.provider_secrets import _encrypt_fernet, _encrypt_kms

    return (
        "kms:" + _encrypt_kms(pin)
        if get_settings().provider_secrets_kms_key_id
        else "fernet:" + _encrypt_fernet(pin)
    )


def _read_pin(value):
    from app.services.provider_secrets import _decrypt_fernet, _decrypt_kms

    provider, encrypted = value.split(":", 1)
    return _decrypt_kms(encrypted) if provider == "kms" else _decrypt_fernet(encrypted)


async def create_share(db, intake, snapshot_id, name, email, idempotency_key):
    from app.dealer_os.services.client_room import _generate_passcode, _hash_passcode

    # Protect side effects against duplicate browser requests.
    await db.execute(
        select(PublicUnderwritingIntake.id)
        .where(PublicUnderwritingIntake.id == intake.id)
        .with_for_update()
    )
    existing = (
        await db.execute(
            select(BlueprintDelivery).where(
                BlueprintDelivery.intake_id == intake.id,
                BlueprintDelivery.idempotency_key == str(idempotency_key),
            )
        )
    ).scalar_one_or_none()
    if existing:
        if (
            existing.snapshot_id != snapshot_id
            or existing.recipient_email != email.casefold()
            or existing.recipient_name != name
        ):
            raise HTTPException(409, "This sharing request was already used for different details")
        return existing
    row = await scoped_snapshot(db, intake, snapshot_id)
    if row.pdf_status != "ready":
        raise HTTPException(409, "Your PDF is still being prepared. Try sharing when it is ready.")
    file = await db.get(BucketFile, row.pdf_file_id)
    if file is None or file.bucket_id != intake.bucket_id or file.deleted_at:
        raise HTTPException(404, "Blueprint PDF not found")
    pin = _generate_passcode()
    share = BucketShare(
        bucket_id=intake.bucket_id,
        token=secrets.token_urlsafe(32),
        recipient_name=name,
        recipient_email=email.casefold(),
        passcode_hash=_hash_passcode(pin),
        file_delivery_only=True,
        can_preview=True,
        can_download=True,
        can_upload=False,
        can_add_notes=False,
        can_use_ai_chat=False,
        can_view_ai_summary=False,
        can_view_ai_tasks=False,
        can_propose_tasks=False,
        can_see_internal_notes=False,
        expires_at=datetime.now(UTC) + timedelta(days=14),
    )
    share.files = [file]
    db.add(share)
    await db.flush()
    delivery = BlueprintDelivery(
        intake_id=intake.id,
        snapshot_id=row.id,
        idempotency_key=str(idempotency_key),
        kind="accountant",
        recipient_name=name,
        recipient_email=email.casefold(),
        share_id=share.id,
        encrypted_pin=_protect_pin(pin),
    )
    db.add(delivery)
    await db.flush()
    return delivery


async def suggested_evidence(db, intake, *, answers=None):
    rows = (
        await db.execute(
            select(BucketFile, BucketFileAnalysis)
            .outerjoin(BucketFileAnalysis, BucketFileAnalysis.bucket_file_id == BucketFile.id)
            .where(
                BucketFile.bucket_id == intake.bucket_id,
                BucketFile.deleted_at.is_(None),
                BucketFile.source_entity_type.is_distinct_from("blueprint"),
            )
            .order_by(BucketFile.created_at.desc(), BucketFileAnalysis.analyzed_at.desc())
        )
    ).all()
    from app.services.blueprint_evidence import bank_and_contact_suggestions
    from app.services.blueprint_tax_evidence import tax_suggestions

    state = intake.intake_state or {}
    if answers is None:
        answers = (state.get("blueprint") or {}).get("answers") or {}
    contact = (state.get("blueprint") or {}).get("contact") or state.get("contact") or {}
    from app.services import blueprint_mobile, blueprint_verification

    if blueprint_verification.mobile(intake):
        selected_packet = (state.get("blueprint") or {}).get("selected_return_packet")
        rows = [(file, analysis) for file, analysis in rows
                if file.source_detail != blueprint_mobile.PHOTO_SOURCE
                and (file.source_entity_type != blueprint_mobile.PACKET_TYPE or str(file.id) == selected_packet)]
    tax = tax_suggestions(rows, answers, business_name=getattr(intake, "business_name", None) or contact.get("business_name") or answers.get("business_name"))
    bank = bank_and_contact_suggestions(rows, answers)
    return {
        **tax, **bank,
        "suggested_answers": {**tax["suggested_answers"], **bank["suggested_answers"]},
        "sources": {**tax["sources"], **bank["sources"]},
    }


async def _make_pdf(db, row):
    from app.services.payment_authorization import put_private_s3_object

    intake = await db.get(PublicUnderwritingIntake, row.intake_id)
    content = render_blueprint_pdf(
        {**row.report, "reference": str(row.id)[:8]}, row.contact, row.locale, row.created_at
    )
    key = f"{get_settings().buckets_s3_prefix}/blueprints/{intake.bucket_id}/{row.id}.pdf"
    stored = put_private_s3_object(
        key=key, body=content, content_type="application/pdf", prevent_overwrite=True
    )
    if stored.get("created") is False:
        # Immutable-object replay can follow a crash after S3 accepted the first PDF.
        # Hash and size must describe those stored bytes, including the original PDF ID.
        from app.services.payment_authorization import _private_s3_client

        params = {"Bucket": get_settings().s3_bucket, "Key": key}
        if stored.get("version_id"):
            params["VersionId"] = stored["version_id"]
        content = _private_s3_client().get_object(**params)["Body"].read()
    file = (
        await db.execute(
            select(BucketFile).where(
                BucketFile.source_entity_type == "blueprint", BucketFile.source_entity_id == row.id
            )
        )
    ).scalar_one_or_none()
    if file is None:
        file = BucketFile(
            bucket_id=intake.bucket_id,
            file_name=f"Qualified-Commercial-Blueprint-{row.created_at:%Y-%m-%d}-{str(row.id)[:8]}.pdf",
            s3_key=key,
            s3_version_id=stored.get("version_id"),
            content_type="application/pdf",
            size_bytes=len(content),
            status="uploaded",
            uploaded_by_name="Qualified Commercial",
            source_kind="system_generated",
            source_detail="Personalized funding blueprint",
            source_entity_type="blueprint",
            source_entity_id=row.id,
            source_immutable_ref=row.input_fingerprint,
            content_hash=hashlib.sha256(content).hexdigest(),
        )
        db.add(file)
        await db.flush()
    if row.report.get("mobile"):
        import fitz

        with fitz.open(stream=content, filetype="pdf") as document:
            cover = document[0].get_pixmap(matrix=fitz.Matrix(0.55, 0.55), alpha=False).tobytes("png")
        put_private_s3_object(key=key.removesuffix(".pdf") + "-cover.png", body=cover,
                              content_type="image/png", prevent_overwrite=True)
    row.pdf_file_id = file.id
    row.pdf_status, row.error = "ready", None
    from app.services.blueprint_verification import mobile

    if not mobile(intake):
        await queue_owner_delivery(db, intake, row)


async def queue_owner_delivery(db, intake, row):
    from app.services.blueprint_verification import confirmed, mobile

    if mobile(intake) and (not confirmed(intake, "sms") or not confirmed(intake, "email")):
        return
    idempotency_key = f"owner:{row.id}" if mobile(intake) else "owner:ready"
    consent = (intake.intake_state or {}).get("legal_acceptance") or {}
    if consent.get("blueprint_delivery_requested") is False:
        return
    existing = (
        await db.execute(
            select(BlueprintDelivery.id).where(
                BlueprintDelivery.intake_id == intake.id,
                BlueprintDelivery.idempotency_key == idempotency_key,
            )
        )
    ).scalar_one_or_none()
    if existing is None:
        db.add(
            BlueprintDelivery(
                intake_id=intake.id,
                snapshot_id=row.id,
                idempotency_key=idempotency_key,
                kind="owner",
                recipient_name=intake.full_name,
                recipient_email=intake.email,
            )
        )


async def _deliver(db, delivery):
    from app.models.message_send import MessageSend
    from app.services.messaging import outbox

    snapshot = await db.get(BlueprintSnapshot, delivery.snapshot_id)
    intake = await db.get(PublicUnderwritingIntake, delivery.intake_id)
    from app.services.blueprint_verification import confirmed, mobile

    if mobile(intake) and (not confirmed(intake, "sms") or
                           delivery.kind == "owner" and
                           (not confirmed(intake, "email") or delivery.recipient_email != intake.email)):
        delivery.status, delivery.error = "cancelled", "Destination verification changed"
        return
    link = await db.get(BucketUploadLink, intake.bucket_upload_link_id)
    base = get_settings().frontend_app_url.rstrip("/")
    es = snapshot.locale == "es"
    if delivery.kind == "accountant":
        share = await db.get(BucketShare, delivery.share_id)
        if (
            share is None
            or share.status != "active"
            or (share.expires_at and share.expires_at <= datetime.now(UTC))
        ):
            delivery.status, delivery.error = "cancelled", "Share unavailable"
            return
        pin = _read_pin(delivery.encrypted_pin)
        url = f"{base}/buckets/share/{share.token}"
        body = (
            (
                f"Hola {delivery.recipient_name},\n{intake.full_name} le compartio su plan personalizado de Qualified Commercial.\n"
                if es
                else f"Hello {delivery.recipient_name},\n{intake.full_name} shared their personalized Qualified Commercial blueprint with you.\n"
            )
            + f"\n{url}\nPIN: {pin}\n\n"
            + (
                "Acceso de lectura y descarga a este PDF solamente. El enlace vence en 14 dias."
                if es
                else "View/download access to this PDF only. This link expires in 14 days."
            )
        )
        secrets_to_mask = (pin, share.token)
    else:
        if not link or link.status != "active":
            delivery.status, delivery.error = "cancelled", "Room unavailable"
            return
        url = f"{base}/buckets/request/{link.token}?blueprint=1"
        body = (
            (
                f"Hola {delivery.recipient_name},\nSu PDF personalizado esta listo en su sala privada de Qualified Commercial.\n"
                if es
                else f"Hello {delivery.recipient_name},\nYour personalized PDF blueprint is ready in your private Qualified Commercial room.\n"
            )
            + f"\n{url}\n\n"
            + (
                "Use el PIN de seis digitos que eligio. Puede continuar las tareas pendientes cuando este listo."
                if es
                else "Use the six-digit PIN you chose. You can finish any pending tasks whenever you are ready."
            )
        )
        secrets_to_mask = (link.token,)
    draft = outbox.Draft(
        to=delivery.recipient_email,
        subject="Su plan personalizado | Qualified Commercial"
        if es
        else "Your personalized blueprint | Qualified Commercial",
        body_text=body,
        artifact_locale=snapshot.locale,
        secrets=secrets_to_mask,
    )
    subject = outbox.Subject(
        client_id=intake.client_id, intake_id=intake.id, profile_id=snapshot.profile_id
    )
    # Persist the ledger before the transport. Recovered 'sending' attempts become uncertain, never automatic duplicates.
    if delivery.message_send_id is None:
        recorded = await outbox.record(
            db,
            channel="email",
            status="queued",
            draft=draft,
            context="blueprint_delivery",
            template_key="funding_blueprint",
            subject=subject,
        )
        delivery.message_send_id = recorded.id if recorded else None
        await db.commit()
    recorded = (
        await db.get(MessageSend, delivery.message_send_id) if delivery.message_send_id else None
    )
    if recorded is None:
        delivery.status, delivery.error = "failed", "Delivery ledger unavailable"
        return
    outcome = await outbox.deliver_email(
        db,
        draft,
        context="blueprint_delivery",
        template_key="funding_blueprint",
        subject=subject,
        recorded_row=recorded,
        durable_handoff=True,
    )
    delivery.status = (
        "sent"
        if outcome.ok
        else "uncertain"
        if recorded.status in {"sending", "uncertain"}
        else "failed"
    )
    delivery.error = None if outcome.ok else outcome.detail


async def drain_pending(limit=5):
    from app.db import SessionLocal

    now = datetime.now(UTC)
    count = 0
    async with SessionLocal() as db:
        # PDF work is content-addressed and safe to retry after a lost worker.
        stale = (
            (
                await db.execute(
                    select(BlueprintSnapshot).where(
                        BlueprintSnapshot.pdf_status == "running",
                        BlueprintSnapshot.claimed_at < now - timedelta(minutes=10),
                    )
                )
            )
            .scalars()
            .all()
        )
        for row in stale:
            row.pdf_status = "queued"
        rows = (
            (
                await db.execute(
                    select(BlueprintSnapshot)
                    .where(
                        BlueprintSnapshot.pdf_status.in_(["queued", "failed"]),
                        BlueprintSnapshot.attempts < 4,
                        BlueprintSnapshot.next_attempt_at <= now,
                    )
                    .order_by(BlueprintSnapshot.created_at)
                    .limit(limit)
                    .with_for_update(skip_locked=True)
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            row.pdf_status, row.claimed_at, row.attempts = "running", now, row.attempts + 1
        await db.commit()
        for row in rows:
            row_id = row.id
            try:
                await _make_pdf(db, row)
                await db.commit()
                count += 1
            except Exception:
                await db.rollback()
                row = await db.get(BlueprintSnapshot, row_id)
                row.pdf_status, row.error = "failed", "PDF generation is temporarily unavailable"
                row.next_attempt_at = now + timedelta(minutes=2**row.attempts)
                await db.commit()
        stale_deliveries = (
            (
                await db.execute(
                    select(BlueprintDelivery)
                    .where(
                        BlueprintDelivery.status == "sending",
                        BlueprintDelivery.claimed_at < now - timedelta(minutes=10),
                    )
                    .with_for_update(skip_locked=True)
                )
            )
            .scalars()
            .all()
        )
        from app.models.message_send import MessageSend

        for delivery in stale_deliveries:
            ledger = (
                await db.get(MessageSend, delivery.message_send_id)
                if delivery.message_send_id
                else None
            )
            if ledger is None or ledger.status == "queued":
                delivery.status = "queued"
            elif ledger.status in {"sent", "delivered"}:
                delivery.status = "sent"
            else:
                delivery.status = "uncertain"
                delivery.error = (
                    "Provider handoff requires an audited retry; automatic resend suppressed"
                )
        await db.commit()
        deliveries = (
            (
                await db.execute(
                    select(BlueprintDelivery)
                    .where(BlueprintDelivery.status == "queued")
                    .order_by(BlueprintDelivery.created_at)
                    .limit(limit)
                    .with_for_update(skip_locked=True)
                )
            )
            .scalars()
            .all()
        )
        for item in deliveries:
            item.status, item.claimed_at = "sending", now
        await db.commit()
        for item in deliveries:
            delivery_id = item.id
            try:
                await _deliver(db, item)
                await db.commit()
            except Exception:
                await db.rollback()
                item = await db.get(BlueprintDelivery, delivery_id)
                item.status, item.error = "uncertain", "Delivery requires an audited retry"
                await db.commit()
    return {"pdfs_completed": count}
