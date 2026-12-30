"""FastAPI app entrypoint."""

from __future__ import annotations

import logging

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.capital_partners import router_admin as capital_admin_router
from app.capital_partners import router_loans as capital_loans_router
from app.capital_partners import router_member as capital_member_router
from app.capital_partners import router_public as capital_public_router
from app.config import get_settings
from app.db import SessionLocal, transient_conflict_code
from app.dealer_os import crm_router as dealer_os_crm_router
from app.dealer_os import field_desk_router
from app.dealer_os import prospect_outreach_router as dealer_os_prospect_outreach_router
from app.dealer_os import prospect_router as dealer_os_prospect_router
from app.dealer_os import router as dealer_os_router
from app.private_api_cache import PrivateApiCacheMiddleware
from app.request_context import RequestContextMiddleware
from app.routers import (
    admin as admin_router,
)
from app.routers import (
    agent_tasks,
    agents,
    agreements,
    ai,
    ai_agents,
    ai_feedback,
    ai_preview,
    ai_tasks,
    ai_voice,
    analysis,
    application_banking,
    application_collection,
    application_communications,
    application_offer_deliveries,
    application_profiles,
    application_terms,
    arf,
    auth,
    billing,
    blueprint_reports,
    brokers,
    buckets,
    business_capital,
    calendar,
    capital_readiness,
    capital_readiness_policies,
    chatgpt_product_feed,
    client_access,
    clients,
    closing_costs,
    communications,
    communications_audit,
    concierge,
    concierge_reports,
    concierge_social,
    connection_activity,
    contracts,
    coverage_closing,
    coverage_plan_packages,
    credit,
    credit_links,
    deal_chat,
    deal_secretary,
    dealer_ai_intake,
    deals,
    debt_balance_edit,
    debt_payoff_edit,
    devices,
    document_associations,
    documents,
    email_drafts,
    file_requests,
    file_team,
    financial_metrics,
    financial_workspace,
    financial_workspace_debts,
    financing_plan,
    fix_flip,
    foreclosure_rescue,
    fred,
    funding_opportunities,
    funding_programs,
    inbox,
    inline_images,
    intake,
    legal,
    lender_packages,
    lenders,
    lending_admin,
    loan_collection,
    loan_economics,
    loan_participants,
    loan_portal,
    loan_servicing_payments,
    loan_summary,
    loan_workspace,
    loans,
    mail_assets,
    mca_leads,
    me,
    merchant_applications,
    merchant_offers,
    messages,
    meta,
    middesk_sandbox,
    middesk_verify,
    middesk_verify_webhook,
    notifications,
    operating_plan,
    operator_files,
    owner_statements,
    partner_client_authority,
    partner_file_comments,
    partner_workspace,
    payments,
    pipeline_follow_up,
    prequal,
    production_packages,
    public_blueprints,
    public_business_intake,
    public_links,
    public_payments,
    public_resources,
    quidity_reviews,
    quidity_submissions,
    rates,
    real_estate_evidence,
    regional_managers,
    reports,
    resource_nurture_routes,
    search,
    servicing_communications,
    servicing_portfolio,
    small_business_loans,
    submission_batches,
    tax_partner_applications,
    tax_partner_network,
    ultraflex_offer,
    users,
    worksheets,
)
from app.routers import client_forms as client_forms_router
from app.routers import email_marketing as email_marketing_router
from app.routers import form_kinds as form_kinds_router
from app.routers import (
    google as google_router,
)
from app.routers import marketing_consent as marketing_consent_router
from app.routers import marketing_permission_requests as marketing_permission_router
from app.routers import (
    pipeline as pipeline_router,
)
from app.routers import (
    public as public_router,
)
from app.routers import secure_ssns as secure_ssns_router
from app.routers import (
    settings as settings_router,
)
from app.routers import (
    sms as sms_router,
)
from app.routers import (
    webhooks as webhooks_router,
)
from app.server_errors import server_error_response
from app.services.blueprint_capabilities import guard as blueprint_capability_guard
from app.services.marketing_permission_logs import protect_permission_logs

settings = get_settings()
logging.basicConfig(level=settings.log_level)
protect_permission_logs()
log = logging.getLogger("qc")

app = FastAPI(
    title="Qualified Commercial API",
    version="0.1.0",
    docs_url=None if settings.app_env.lower() == "production" else "/docs",
    redoc_url=None if settings.app_env.lower() == "production" else "/redoc",
    openapi_url=None if settings.app_env.lower() == "production" else "/openapi.json",
    description=(
        "Center of Truth backend for the AI-driven brokerage underwriting platform. "
        "See docs/ARCHITECTURE.md for locked-in constraints."
    ),
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # Let browser fetch() read the download filename the server sets (dealer-named
    # package.zip / intelligence.pdf); without this the header is hidden cross-origin.
    # Retry-After rides along so a browser client can pace its own retry.
    expose_headers=["Content-Disposition", "Retry-After", "Server-Timing"],
)


@app.exception_handler(DBAPIError)
async def database_conflict_handler(request: Request, exc: DBAPIError) -> JSONResponse:
    """A deadlock or serialization failure the route could not retry away is
    a busy database, not a broken one: say so with 503 and Retry-After. Every
    other database error keeps the default path (logged traceback, 500)."""

    code = transient_conflict_code(exc)
    if code is None:
        raise exc
    log.warning(
        "%s %s: transaction aborted (SQLSTATE %s) after retries; answering 503",
        request.method, request.url.path, code,
    )
    return JSONResponse(
        status_code=503,
        content={"detail": "The database was busy with a concurrent change. Please retry."},
        headers={"Retry-After": "1"},
    )

# Added last, so it is the outermost layer and every request carries an id
# before anything else runs. Until now there was no middleware here but CORS,
# and so no way to say which action produced which message.
app.add_middleware(RequestContextMiddleware)
# Authenticated API reads are mutable application state. This is especially
# important for message timelines: a successful poll must reach Postgres rather
# than receive a cached snapshot until the page is refreshed.
app.add_middleware(PrivateApiCacheMiddleware)
app.add_exception_handler(Exception, server_error_response)


@app.on_event("startup")
async def startup() -> None:
    from app.services.arf_channel import ensure_catalog

    async with SessionLocal() as catalog_db:
        await ensure_catalog(catalog_db)
        await catalog_db.commit()

    if not settings.clerk_secret_key:
        log.warning(
            "CLERK_SECRET_KEY is unset — running in DEV auth mode (every request "
            "treated as a seeded super_admin). Set CLERK_SECRET_KEY before prod."
        )
    if not settings.ai_provider_enabled:
        log.warning(
            "Bedrock AI is disabled — set BEDROCK_ENABLED=true for IAM auth "
            "or AWS_BEARER_TOKEN_BEDROCK for bearer-token auth."
        )

    # Start the in-process APScheduler. See app/services/scheduler.py
    # for the SINGLE-INSTANCE assumption — must move to AWS EventBridge
    # before scaling out to multiple backend instances.
    from app.services.scheduler import start_scheduler

    start_scheduler()
    from app.services.concierge import claude_worker

    claude_worker.start()
    from app.services.communication_events import broker as communication_event_broker

    await communication_event_broker.start()
    # A plain asyncio task, deliberately not an APScheduler job: APScheduler is
    # the reason this process runs `--workers 1`, and presence housekeeping —
    # which sweeps a dictionary that is worker-local by nature — must not be
    # added to that pile. It drops anyone whose worksheet stream went half-open
    # (a closed laptop lid holds the socket for minutes) and announces them out.
    from app.services.worksheet_presence import sweeper as worksheet_presence_sweeper

    await worksheet_presence_sweeper.start()


@app.on_event("shutdown")
async def shutdown() -> None:
    from app.services.concierge import claude_worker

    await claude_worker.stop()
    from app.services.worksheet_presence import sweeper as worksheet_presence_sweeper

    await worksheet_presence_sweeper.stop()
    from app.services.communication_events import broker as communication_event_broker

    await communication_event_broker.stop()
    from app.services.scheduler import shutdown_scheduler

    shutdown_scheduler()


@app.get("/", tags=["health"])
async def root() -> dict[str, str]:
    return {"status": "ok", "service": "qcbackend", "env": settings.app_env}


@app.get("/health", tags=["health"])
async def health() -> dict[str, str]:
    """Liveness: process is up. Does not touch dependencies."""
    return {"status": "ok", "service": "qcbackend", "env": settings.app_env}


@app.get("/ready", tags=["health"])
async def ready() -> dict[str, str]:
    """Readiness: process is up and can reach Postgres."""
    async with SessionLocal() as db:
        await db.execute(text("SELECT 1"))
    return {"status": "ready", "service": "qcbackend", "database": "ok"}


# MCP protected-resource discovery is rooted at /.well-known, independent of
# session-authenticated dashboard endpoints and the in-process concierge tools.
app.include_router(concierge_reports.router)
app.include_router(concierge_social.router)

# Mount all routers under /api/v1
api_prefix = "/api/v1"
for r in [
    dealer_os_router.router,
    dealer_os_crm_router.router,
    field_desk_router.router,
    dealer_os_prospect_router.router,
    dealer_os_prospect_outreach_router.router,
    capital_public_router.router,
    capital_member_router.router,
    capital_admin_router.router,
    capital_loans_router.router,
    capital_loans_router.admin_router,
    meta.router,
    funding_programs.public_router,
    business_capital.public_router,
    merchant_applications.router,
    mca_leads.router,
    public_resources.router,
    mail_assets.router,
    ultraflex_offer.router,
    concierge.router,
    public_blueprints.router,
    blueprint_reports.router,
    public_blueprints.staff_router,
    public_business_intake.router,
    resource_nurture_routes.router,
    arf.admin_router,
    arf.profile_router,
    application_collection.router,
    submission_batches.router,
    submission_batches.public_router,
    auth.router,
    client_access.router,
    connection_activity.router,
    admin_router.router,
    funding_programs.admin_router,
    chatgpt_product_feed.router,
    servicing_portfolio.router,
    loan_servicing_payments.router,
    loan_portal.router,
    loan_collection.router,
    loan_economics.router,
    servicing_communications.router,
    loans.router,
    loan_participants.router,
    loan_summary.router,
    loan_workspace.router,
    loan_workspace.public_router,  # /public/hud/{token} — no auth
    clients.router,
    communications.router,
    communications_audit.router,
    deals.router,
    deal_chat.router,
    agent_tasks.router,
    brokers.router,
    contracts.router,
    agreements.router,
    buckets.router,
    dealer_ai_intake.router,
    dealer_ai_intake.funding_router,
    dealer_ai_intake.client_router,
    dealer_ai_intake.admin_router,
    dealer_ai_intake.broker_router,
    dealer_ai_intake.mca_router,
    documents.router,
    messages.router,
    notifications.router,
    funding_opportunities.router,
    operator_files.router,
    pipeline_follow_up.router,
    public_links.router,
    public_payments.router,
    payments.router,
    ai_tasks.router,
    ai.router,
    ai_agents.router,
    ai_voice.router,
    ai_feedback.router,
    ai_preview.router,
    analysis.router,
    file_team.router,  # before application_profiles: /find and /team/candidates are not profile ids
    # Literal /application-profiles/client routes must precede the operator's
    # /application-profiles/{profile_id} offer routes.
    application_offer_deliveries.client_router,
    application_offer_deliveries.router,
    coverage_closing.router,
    application_communications.router,
    application_terms.router,
    capital_readiness.router,
    capital_readiness_policies.router,
    coverage_plan_packages.router,
    debt_balance_edit.router,
    debt_payoff_edit.router,
    application_profiles.router,
    quidity_submissions.router,
    application_banking.router,
    financial_workspace.router,
    owner_statements.router,
    financial_metrics.router,
    operating_plan.router,
    document_associations.router,
    financial_workspace_debts.router,
    financing_plan.router,
    real_estate_evidence.router,
    file_requests.router,
    merchant_offers.router,
    quidity_reviews.public,
    quidity_reviews.admin,
    small_business_loans.router,
    small_business_loans.admin,
    production_packages.link_router,  # before the package router: /link/{token} is not a package id
    production_packages.router,
    production_packages.public_router,
    analysis.property_router,
    analysis.public_address_router,
    calendar.router,
    billing.router,
    credit.router,
    credit_links.router,
    form_kinds_router.router,
    client_forms_router.router,
    secure_ssns_router.router,
    email_marketing_router.admin,
    email_marketing_router.public,
    marketing_permission_router.admin,
    marketing_permission_router.public,
    marketing_consent_router.router,
    intake.router,
    rates.router,
    regional_managers.router,
    fred.router,
    google_router.router,
    reports.router,
    search.router,
    settings_router.router,
    users.router,
    email_drafts.router,
    inbox.router,
    inline_images.router,
    legal.router,
    lender_packages.router,
    lenders.router,
    closing_costs.router,
    lending_admin.router,
    prequal.router,
    devices.router,
    me.router,
    agents.router,
    deal_secretary.router,
    fix_flip.router,
    foreclosure_rescue.public_router,
    foreclosure_rescue.operator_router,
    foreclosure_rescue.partner_router,
    foreclosure_rescue.professional_public_router,
    foreclosure_rescue.professional_operator_router,
    partner_client_authority.router,
    partner_file_comments.router,
    partner_workspace.router,
    tax_partner_applications.router,
    tax_partner_network.router,
    tax_partner_network.public_router,
    pipeline_router.router,
    public_router.router,
    sms_router.router,
    worksheets.router,  # /public/worksheets/{token} — no auth on any route
    worksheets.staff_router,  # the desk's live worksheet stream and cursor
    webhooks_router.router,
    middesk_sandbox.router,
    middesk_sandbox.webhook_router,
    middesk_verify.router,
    middesk_verify_webhook.router,
]:
    app.include_router(r, prefix=api_prefix, dependencies=[Depends(blueprint_capability_guard)])
