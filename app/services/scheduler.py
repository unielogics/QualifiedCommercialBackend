# ruff: noqa: I001, UP017
"""In-process APScheduler for recurring AI / calendar / digest work.

⚠️ SINGLE-INSTANCE ASSUMPTION ⚠️
This scheduler runs inside every FastAPI worker. As long as we deploy
to one EC2 instance with `systemctl restart qcbackend`, only one job
fires per cron tick. The moment we add a second backend instance (or
scale uvicorn to multiple workers), this becomes a double-fire bug.

When that happens, the migration path is:
  1. Switch to AWS EventBridge → POST /admin/cron/tick?job=...
     (the FRED router already wants this; second consumer ratifies
     the pattern). Add a shared-secret token check.
  2. Either remove `start_scheduler()` from main.py or guard it on a
     "primary instance" env flag.

Until then: simple, local, no external dependencies.

Job catalog (registered in `start_scheduler`):
  summary_dirty_drain  every 5 min  refresh Living Loan File on dirty rows
  doc_reminders        cron 9am UTC reminders + escalations on stale docs
  calendar_lookahead   cron 7am UTC pre-emit reminder Activity rows
  account_summary      cron 3am UTC per-client summarizer
  pipeline_scan        cron 8am UTC stalled-loan / anomaly digest
  form_pdf_refresh     every 30 s   redraw a financial form's PDF once
                                    the typing has stopped (0206)

The drain job is the hot path — it gets touched any time a Loan
flips `summary_dirty=True` (Phase 6). Cron jobs share the same
SessionLocal pattern as the rest of the app and are individually
exception-isolated so one failing job doesn't take down the others.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app import request_context

log = logging.getLogger(__name__)

scheduler = AsyncIOScheduler(timezone="UTC")


async def job_lender_submission_delivery() -> None:
    from app.services.submission_batches import drain_delivery_queue, refresh_pending_previews

    try:
        await refresh_pending_previews()
    finally:
        await drain_delivery_queue()


async def job_credit_link_sweep() -> None:
    """Automatic mode only: attach unowned credit pulls to the owners carrying
    their names and tell the desk what connected (services/credit_links.py)."""
    from app.services.credit_links import run_scheduled_sweep

    await run_scheduled_sweep()


async def job_file_client_sweep() -> None:
    """Every live file has a client: give the ones that lack it theirs
    (services/file_clients.py)."""
    from app.services.file_clients import run_scheduled_sweep

    await run_scheduled_sweep()


async def job_ai_suggestion_closure() -> None:
    """AI suggestions follow their file: close the ones waiting on a file that
    was lost, denied, withdrawn or archived, reopen them if it comes back, and
    expire any left unanswered for 90 days (services/ai_suggestion_closure.py)."""
    from app.services.ai_suggestion_closure import run_scheduled_sweep

    await run_scheduled_sweep()


async def job_auto_review_sweep() -> None:
    """Queue a fresh AI review for each file that changed since its last one
    (services/auto_review.py). Queues only; the review drain runs them."""
    from app.services.auto_review import run_scheduled_sweep

    await run_scheduled_sweep()


async def job_debt_paydown_sweep() -> None:
    """Carry every file's debts forward to today and note which files stand out
    (services/debt_outlook.py). Knocks every night; the work itself is weekly.
    Arithmetic over the debt rows only, no model call."""
    from app.services.debt_outlook import run_scheduled_sweep

    await run_scheduled_sweep()


async def job_debt_paydown_first_reading() -> None:
    """Shortly after start: take a reading if there has never been one, or if the
    readings on file were made under older rules."""
    from app.services.debt_outlook import run_scheduled_sweep

    await run_scheduled_sweep(first_only=True)


async def job_credit_report_imports() -> None:
    from app.services.credit_report_import import run_pending_report_imports

    result = await run_pending_report_imports()
    if result["checked"]:
        log.info("Existing credit report imports: %s", result)


async def job_marketplace_ppm_refresh() -> None:
    """Refresh opted-in PPM drafts after saved source changes; never publish."""
    from app.capital_partners.services.ppm_refresh import drain_pending

    result = await drain_pending(limit=5)
    if result["refreshed"] or result["failed"]:
        log.info("Marketplace PPM refresh: %s", result)


async def job_marketplace_saved_refresh() -> None:
    from app.capital_partners.services.refresh import drain_pending

    result = await drain_pending(limit=3)
    if result["succeeded"] or result["failed"]:
        log.info("Marketplace saved-source refresh: %s", result)


async def job_funding_opportunity_drain() -> None:
    from app.services.funding_opportunities import drain_pending

    result = await drain_pending(limit=10)
    if result["evaluated"] or result["failed"]:
        log.info("Funding opportunity refresh: %s", result)


async def job_funding_opportunity_recovery() -> None:
    from app.services.funding_opportunities import run_recovery

    result = await run_recovery(limit=100)
    if result["queued"]:
        log.info("Funding opportunity recovery: %s", result)


def start_scheduler() -> None:
    """Idempotent — safe to call from FastAPI startup hooks (which fire
    on every uvicorn reload in dev). `replace_existing=True` collapses
    duplicate adds into the same job.

    Each job is a coroutine that opens its own DB session. Jobs are
    individually try/except'd inside the wrapper functions so one
    failure doesn't stop the scheduler — APScheduler logs the
    exception and the next tick runs normally.
    """
    if scheduler.running:
        log.info("scheduler already running; skipping start")
        return

    from app.config import get_settings

    if getattr(get_settings(), "sms_provider", "") == "android":
        from app.services.sms.field_android import check_field_receipts, service_waiting

        scheduler.add_job(
            _wrap(service_waiting), "interval", seconds=10,
            id="field_sms_waiting", replace_existing=True, coalesce=True, max_instances=1,
        )
        scheduler.add_job(
            _wrap(check_field_receipts), "interval", seconds=30,
            id="field_sms_receipts", replace_existing=True, coalesce=True, max_instances=1,
        )

    gmail_push_configured = bool(get_settings().gmail_pubsub_topic)

    if getattr(get_settings(), "google_ads_enabled", False):
        from app.services.google_ads_sync import refresh_google

        # The second tick is recovery only. A current verified day skips all network I/O.
        scheduler.add_job(
            _wrap(refresh_google), "cron", hour="10,16", minute=0, timezone="America/New_York",
            id="google_account_spend", replace_existing=True, coalesce=True, max_instances=1,
            misfire_grace_time=3600,
        )

    if getattr(get_settings(), "meta_ads_enabled", False):
        from app.services.meta_spend import refresh_meta

        scheduler.add_job(
            _wrap(refresh_meta), "interval", hours=1,
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=45),
            id="meta_account_spend", replace_existing=True, coalesce=True, max_instances=1,
        )

    from app.services.lead_alerts import queue_lead_alerts
    from app.services.lead_alert_mail import drain_lead_alert_mail

    for job, callback in (("lead_activity", queue_lead_alerts), ("lead_activity_mail", drain_lead_alert_mail)):
        scheduler.add_job(
            _wrap(callback), "interval", seconds=60 if job == "lead_activity" else 15,
            id=job, replace_existing=True, coalesce=True, max_instances=1,
        )

    from app.services.quidity_submissions import drain_pending as drain_quidity_submissions

    scheduler.add_job(
        _wrap(drain_quidity_submissions), "interval", seconds=30,
        id="quidity_submissions", replace_existing=True, coalesce=True, max_instances=1,
    )
    from app.services.quidity_documents import drain_pending as drain_quidity_documents

    scheduler.add_job(
        _wrap(drain_quidity_documents), "interval", seconds=30,
        id="quidity_documents", replace_existing=True, coalesce=True, max_instances=1,
    )
    from app.services.field_updates import drain as drain_field_updates

    scheduler.add_job(
        _wrap(drain_field_updates), "interval", seconds=60,
        id="field_updates", replace_existing=True, coalesce=True, max_instances=1,
    )
    from app.services.ultraflex_notifications import drain_updates as drain_ultraflex_updates

    scheduler.add_job(
        _wrap(drain_ultraflex_updates), "interval", seconds=30,
        id="ultraflex_updates", replace_existing=True, coalesce=True, max_instances=1,
    )

    from app.services.email_marketing_delivery import drain_pending as drain_email_marketing
    from app.services.marketing_permission_delivery import drain_pending as drain_permission_requests
    from app.services.marketing_permission_tasks import reconcile_tasks as reconcile_permission_tasks
    from app.services.resource_nurture import drain_pending as drain_resource_nurture

    scheduler.add_job(
        _wrap(drain_email_marketing), "interval", seconds=60,
        id="email_marketing", replace_existing=True, coalesce=True, max_instances=1,
    )
    scheduler.add_job(
        _wrap(drain_permission_requests), "interval", seconds=60,
        id="marketing_permission_delivery", replace_existing=True, coalesce=True, max_instances=1,
    )
    scheduler.add_job(
        _wrap(reconcile_permission_tasks), "interval", minutes=15,
        id="marketing_permission_tasks", replace_existing=True, coalesce=True, max_instances=1,
    )

    scheduler.add_job(
        _wrap(drain_resource_nurture), "interval", seconds=60,
        id="resource_nurture", replace_existing=True, coalesce=True, max_instances=1,
    )

    from app.services.blueprint_reports import drain_pending as drain_blueprints
    from app.services.middesk_monitoring import drain_due as check_middesk_sandbox_monitors
    from app.services.middesk_sandbox import drain_pending as drain_middesk_sandbox
    from app.services.middesk_verify_sync import drain_due as sync_middesk_production

    scheduler.add_job(
        _wrap(sync_middesk_production), "interval", seconds=10,
        id="middesk_verify_sync", replace_existing=True, coalesce=True, max_instances=1,
    )

    scheduler.add_job(
        _wrap(drain_middesk_sandbox), "interval", seconds=30,
        id="middesk_sandbox", replace_existing=True, coalesce=True, max_instances=1,
    )
    scheduler.add_job(
        _wrap(check_middesk_sandbox_monitors), "interval", minutes=5,
        id="middesk_sandbox_monitoring", replace_existing=True, coalesce=True, max_instances=1,
    )
    scheduler.add_job(
        _wrap(drain_blueprints), "interval", seconds=30,
        id="blueprint_reports", replace_existing=True, coalesce=True, max_instances=1,
    )

    from app.services.chatgpt_product_feed import drain_pending as drain_chatgpt_feed

    scheduler.add_job(
        _wrap(drain_chatgpt_feed), "interval", seconds=60,
        id="chatgpt_product_feed", replace_existing=True, coalesce=True, max_instances=1,
    )

    scheduler.add_job(
        _wrap(job_marketplace_saved_refresh),
        "interval",
        seconds=30,
        id="marketplace_saved_refresh",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap(job_marketplace_ppm_refresh),
        "interval",
        seconds=60,
        id="marketplace_ppm_refresh",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    scheduler.add_job(
        _wrap(job_lender_submission_delivery),
        "interval",
        seconds=30,
        id="lender_submission_delivery",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    # Credit pulls nobody linked yet: every half hour in automatic mode the
    # sweep attaches them to the owners carrying their names.
    scheduler.add_job(
        _wrap(job_credit_link_sweep),
        "interval",
        minutes=30,
        id="credit_link_sweep",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    # A file opened by a path that made no client record, or before the rule
    # existed, is given its client here. The first run after a deploy is the
    # backfill; after that it finds nothing unless a path forgot.
    scheduler.add_job(
        _wrap(job_file_client_sweep),
        "interval",
        minutes=30,
        # Shortly after start rather than during it: the first run reads
        # every live file once.
        next_run_time=datetime.now(timezone.utc) + timedelta(minutes=2),
        id="file_client_sweep",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    # A file can close by many paths (the desk's status change, the pipeline
    # board, a rescue withdrawn, an import), so the suggestions waiting on it
    # are closed here rather than at each one, along with any left unanswered
    # for 90 days. The first run after a deploy is the backfill; the desk's
    # queue filters closed files out in the meantime.
    scheduler.add_job(
        _wrap(job_ai_suggestion_closure),
        "interval",
        minutes=10,
        next_run_time=datetime.now(timezone.utc) + timedelta(minutes=3),
        id="ai_suggestion_closure",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    # Import already-linked reports regardless of manual/automatic matching mode.
    scheduler.add_job(
        _wrap(job_credit_report_imports),
        "interval",
        minutes=5,
        id="credit_report_imports",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    # Phase 6 — debounced summarizer drain. Every 5 min picks up any
    # Loan with summary_dirty=True and refreshes its Living Loan File.
    scheduler.add_job(
        _wrap(job_summary_dirty_drain),
        "interval",
        minutes=5,
        id="summary_dirty_drain",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    # Phase 5 (deferred) — prequal auto-approval evaluator. Runs every
    # 2 minutes. Picks up pending requests, runs the deterministic
    # gate, and either auto-approves (renders the PDF, flips status)
    # or stamps blockers on admin_notes for operator review.
    # Client/broker activity email digest for super admins — coalesces
    # everything since the last successful send into one email per tick.
    scheduler.add_job(
        _wrap(job_admin_activity_digest),
        "interval",
        minutes=5,
        id="admin_activity_digest",
        replace_existing=True,
    )

    scheduler.add_job(
        _wrap(job_evaluate_pending_prequals),
        "interval",
        minutes=2,
        id="evaluate_pending_prequals",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    # What the AI can fill in on its own: a NAICS suggestion for unclassified
    # files, and the grounded document checks for requirements waiting on
    # them. Bounded per tick; a person's classification or verification wins.
    scheduler.add_job(
        _wrap(job_profile_enrichment),
        "interval",
        minutes=2,
        id="profile_enrichment",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    # Phase 4 — daily doc reminder + escalation pass.
    scheduler.add_job(
        _wrap(job_doc_reminders),
        "cron",
        hour=9,
        minute=0,
        id="doc_reminders",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    # Phase 7 — write `Activity(kind='calendar.reminder')` rows for
    # tomorrow's calendar items. Future notifier will read these.
    scheduler.add_job(
        _wrap(job_calendar_lookahead),
        "cron",
        hour=7,
        minute=0,
        id="calendar_lookahead",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    # Phase 8 — per-client account-wide AI refresh.
    scheduler.add_job(
        _wrap(job_account_summary_refresh),
        "cron",
        hour=3,
        minute=0,
        id="account_summary_refresh",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    # Phase 10 — pipeline digest (stalled deals, anomalies).
    scheduler.add_job(
        _wrap(job_pipeline_scan),
        "cron",
        hour=8,
        minute=0,
        id="pipeline_scan",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    # Daily FRED pull — keeps fred_observations fresh so the app +
    # dashboard "today's rates" and the public marketing program-page
    # 30-day charts read live data. ~06:15 UTC (after US close).
    scheduler.add_job(
        _wrap(job_fred_refresh),
        "cron",
        hour=6,
        minute=15,
        id="fred_refresh",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    # The database holds each bank's deadlines. Frequent inexpensive scans
    # avoid almost a full day's drift after a sync finishes just past a tick.
    scheduler.add_job(
        _wrap(job_dealer_os_plaid_refresh),
        "interval",
        minutes=15,
        id="dealer_os_plaid_refresh",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap(job_file_updates_drain),
        "interval",
        minutes=1,
        id="file_updates_drain",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap(job_booking_reminders),
        "interval",
        minutes=1,
        id="booking_reminders",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    # Durable Dealer Prospect drafts become eligible exactly 60 seconds after
    # creation. A short scan interval keeps that promise close to exact; the
    # dispatcher commits its `sending` claim before SES, so overlap is safe.
    scheduler.add_job(
        _wrap(job_prospect_email_dispatch),
        "interval",
        seconds=5,
        id="prospect_email_dispatch",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    # Payments jobs consume durable database intents. They no-op while the
    # feature flag is dark, and they never hold a database row lock while
    # waiting on Plaid.
    scheduler.add_job(
        _wrap(job_payment_dispatch),
        "interval",
        seconds=10,
        id="payment_dispatch",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap(job_payment_transfer_sync),
        "interval",
        minutes=1,
        id="payment_transfer_sync",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    # Only explicitly enabled per-loan policies are evaluated. New and
    # existing loans have no active reminders or fees after deployment.
    scheduler.add_job(
        _wrap(job_loan_collection),
        "interval",
        minutes=5,
        id="loan_collection",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap(job_pipeline_follow_up), "interval", minutes=1, id="pipeline_follow_up",
        replace_existing=True, coalesce=True, max_instances=1,
    )
    scheduler.add_job(
        _wrap(job_working_capital_alerts),
        "interval",
        minutes=1,
        id="working_capital_alerts",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap(job_connection_alerts),
        "interval",
        minutes=1,
        id="connection_alerts",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap(job_plaid_report_recovery),
        "interval",
        minutes=10,
        id="plaid_report_recovery",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap(job_plaid_cleanup),
        "interval",
        minutes=5,
        id="plaid_cleanup",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    # The financial forms' PDFs, redrawn once the typing stops (0206). Saves
    # queue a deadline 120 seconds out and push it further out on every further
    # edit, so this tick is a no-op for a form somebody is still working in and
    # fires once, on the finished figures, after they stop. Thirty seconds
    # rather than a minute so the wait is close to the 120 the owner asked for
    # rather than up to a minute past it.
    #
    # Same single-instance caveat as every job in this file: a second backend
    # instance would draw the same due row twice. The unique (profile, kind)
    # row makes that a duplicate render rather than a duplicate document — the
    # refresh overwrites one file in place — but it is still the double-fire
    # bug named at the top, and the same EventBridge migration fixes it.
    scheduler.add_job(
        _wrap(job_form_pdf_refresh),
        "interval",
        seconds=30,
        id="form_pdf_refresh",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    # Debt paydowns: once a week, in the small hours (about 3:40 AM Eastern),
    # every file's debts are carried forward from the day each balance was
    # stated, so the desk can find the files worth another look. The job runs
    # nightly and does nothing until a week has passed since the last reading,
    # which is also how a night lost to a restart is made up.
    scheduler.add_job(
        _wrap(job_debt_paydown_sweep),
        "cron",
        hour=8,
        minute=40,
        id="debt_paydown_sweep",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap(job_debt_paydown_first_reading),
        "date",
        run_date=datetime.now(timezone.utc) + timedelta(minutes=4),
        id="debt_paydown_first_reading",
        replace_existing=True,
    )

    # Booking drafts nobody touched (call cancelled or long past, no owners /
    # bank / credit / documents) are tombstoned after 30 days so the portfolio
    # does not fill with empty files. Reversible; nothing is deleted.
    scheduler.add_job(
        _wrap(job_archive_stale_booking_drafts),
        "cron",
        hour=4,
        minute=20,
        id="archive_stale_booking_drafts",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap(job_application_plaid_refresh),
        "cron",
        hour=7,
        minute=15,
        id="application_plaid_refresh",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    # Doc-vision scan drain (alembic 0017). Every 2 min picks up
    # Documents flagged scan_dirty=True (set by upload-complete) and
    # runs them through Claude vision. Hard-capped at 8 docs per
    # tick — bounds peak Anthropic spend during a mass upload.
    scheduler.add_job(
        _wrap(job_document_scan_drain),
        "interval",
        minutes=2,
        id="document_scan_drain",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    scheduler.add_job(
        _wrap(job_financial_debt_batch_imports),
        "interval", seconds=30, id="financial_debt_batch_imports",
        replace_existing=True, coalesce=True, max_instances=1,
    )

    scheduler.add_job(
        _wrap(job_bucket_ai_review_drain),
        "interval",
        minutes=1,
        id="bucket_ai_review_drain",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    # A file's review follows the file: when its documents or answers change,
    # a new review is queued here (after the file has been quiet for a couple
    # of minutes, within per-file and daily limits) and the drain above runs
    # it. The first run waits two minutes so a restart never opens with it.
    scheduler.add_job(
        _wrap(job_auto_review_sweep),
        "interval",
        minutes=1,
        next_run_time=datetime.now(timezone.utc) + timedelta(minutes=2),
        id="auto_review_sweep",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    scheduler.add_job(
        _wrap(job_inline_image_sweep),
        "interval",
        hours=6,
        id="inline_image_sweep",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    scheduler.add_job(
        _wrap(job_bucket_file_analysis_drain),
        "interval",
        minutes=1,
        id="bucket_file_analysis_drain",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    # Cadence engine (Phase 5, alembic 0032). Every 30 min walks
    # ai_cadence_rules + spawns draft messages / tasks / escalations.
    # Draft-first by default — auto-send is opt-in per rule.
    scheduler.add_job(
        _wrap(job_cadence_pass),
        "interval",
        minutes=30,
        id="cadence_pass",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    # Lender thread inbound poller. Every 60 seconds, pulls
    # `is:unread subject:"[QC-"` from the delegated Gmail mailbox and
    # writes Message(from_role=LENDER) rows so the LenderThread UI
    # picks them up. Gated by USE_FAKE_INBOX=false + Gmail config
    # present — otherwise no-ops. See inbound_poller.run_inbound_poll.
    scheduler.add_job(
        _wrap(job_lender_inbound_poll),
        "interval",
        seconds=300 if gmail_push_configured else 60,
        id="lender_inbound_poll",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    # Google Calendar pull — fold each connected user's Google changes back into
    # internal calendar_events every 5 min (incremental sync token; idempotent on
    # google_event_id so a double-fire is harmless). Push (internal→Google) is
    # inline on the calendar write path, not here. No-ops when nobody has a
    # connected calendar. Single-instance assumption (see file header).
    scheduler.add_job(
        _wrap(job_google_calendar_pull),
        "interval",
        minutes=5,
        id="google_calendar_pull",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    # Phase 4 — Workspace-mailbox inbox sync every 2 min. Reads the delegated
    # mailbox into the EmailMessage store (bodies encrypted, matched to loan/client,
    # body-less breadcrumb Activity). No-ops unless user_inbox_sync_enabled AND
    # Gmail DWD is configured — ships dormant. Idempotent (dedup on gmail id).
    scheduler.add_job(
        _wrap(job_user_inbox_sync),
        "interval",
        minutes=5 if gmail_push_configured else 2,
        id="user_inbox_sync",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    # Gmail Pub/Sub watch renewal. A users.watch() registration expires
    # after ~7 days; we re-register every 24h (and once ~10s after
    # startup, so a fresh deploy re-arms push immediately). No-ops when
    # GMAIL_PUBSUB_TOPIC isn't set — the 60s poller above is the
    # fallback. See app/services/email/gmail_push.register_gmail_watch.
    from datetime import timedelta as _timedelta

    scheduler.add_job(
        _wrap(job_gmail_watch_renew),
        "interval",
        hours=24,
        id="gmail_watch_renew",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        next_run_time=datetime.now(timezone.utc) + _timedelta(seconds=10),
    )

    # AI re-engagement escalation. Hourly: walks active loans and, for
    # any borrower who's gone quiet on a time-sensitive file, escalates
    # outreach (email auto-send via SES; SMS/WhatsApp draft-first).
    # Self-no-ops without an Anthropic key; email rung dormant until
    # SES is configured. See app/services/ai/reengagement.
    scheduler.add_job(
        _wrap(job_reengagement_pass),
        "interval",
        hours=1,
        id="reengagement_pass",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    # AI Agents (alembic 0063). Three additive jobs — none touch the
    # existing cadence engine. Synthesis drain (heavy Sonnet playbook /
    # showing-guide generation) every 2 min; targeting re-evaluation
    # hourly; the outreach pass every 30 min. All self-no-op when no
    # AI Agent is active.
    scheduler.add_job(
        _wrap(job_ai_agent_synthesis_drain),
        "interval",
        minutes=2,
        id="ai_agent_synthesis_drain",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap(job_ai_agent_targeting_pass),
        "interval",
        hours=1,
        id="ai_agent_targeting_pass",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        _wrap(job_ai_agent_pass),
        "interval",
        minutes=30,
        id="ai_agent_pass",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    scheduler.add_job(
        _wrap(job_funding_opportunity_drain), "interval", minutes=1,
        id="funding_opportunity_drain", replace_existing=True, coalesce=True, max_instances=1,
    )
    scheduler.add_job(
        _wrap(job_funding_opportunity_recovery), "cron", hour=9, minute=10,
        id="funding_opportunity_recovery", replace_existing=True, coalesce=True, max_instances=1,
    )
    scheduler.add_job(
        _wrap(job_funding_opportunity_recovery), "interval", minutes=5,
        id="funding_opportunity_catchup", replace_existing=True, coalesce=True, max_instances=1,
    )
    scheduler.add_job(
        _wrap(job_funding_opportunity_recovery), "date", run_date=datetime.now(timezone.utc) + timedelta(minutes=2),
        id="funding_opportunity_first_reading", replace_existing=True,
    )
    scheduler.add_job(
        _wrap(job_tax_partner_drafts), "interval", seconds=30,
        id="tax_partner_draft_drain", replace_existing=True, coalesce=True, max_instances=1,
    )
    scheduler.add_job(
        _wrap(job_tax_partner_expiry), "interval", hours=1,
        id="tax_partner_draft_expiry", replace_existing=True, coalesce=True, max_instances=1,
    )
    scheduler.add_job(
        _wrap(job_tax_partner_payout_alerts), "interval", minutes=5,
        id="tax_partner_payout_alerts", replace_existing=True, coalesce=True, max_instances=1,
    )
    from app.services.concierge import alerts as staff_alerts, response as lead_response
    from app.services.concierge.worker import run as concierge_tick
    from app.services.ez_term_drafts import purge_expired
    from app.services.ultraflex_search import purge_search_windows

    scheduler.add_job(
        _wrap(purge_search_windows), "interval", minutes=15,
        next_run_time=datetime.now(timezone.utc) + timedelta(minutes=2),
        id="ultraflex_search_expiry", replace_existing=True, coalesce=True, max_instances=1,
    )

    scheduler.add_job(
        _wrap(purge_expired), "interval", hours=1,
        id="ez_term_draft_expiry", replace_existing=True, coalesce=True, max_instances=1,
    )

    scheduler.add_job(
        _wrap(concierge_tick), "interval", seconds=10, id="concierge_tick",
        replace_existing=True, coalesce=True, max_instances=1,
    )
    response_jobs = [
        (lead_response.tick, "lead_response"),
        (staff_alerts.run, "staff_response_alerts"),
    ]
    if getattr(get_settings(), "concierge_social_enabled", False):
        from app.services.concierge.social_inbound import recover as recover_social

        response_jobs.append((recover_social, "social_reply_recovery"))
    for handler, name in response_jobs:
        scheduler.add_job(
            _wrap(handler), "interval", seconds=3, id=name,
            replace_existing=True, coalesce=True, max_instances=1,
        )
    scheduler.start()
    log.info("scheduler started with %d jobs", len(scheduler.get_jobs()))


def shutdown_scheduler() -> None:
    if scheduler.running:
        scheduler.shutdown(wait=False)
        log.info("scheduler shut down")


async def job_tax_partner_drafts() -> None:
    from app.services.tax_partner_applications import drain_pending

    await drain_pending(limit=3)


async def job_tax_partner_expiry() -> None:
    from app.services.tax_partner_applications import purge_inactive

    await purge_inactive(limit=20)


async def job_tax_partner_payout_alerts() -> None:
    from app.db import SessionLocal
    from app.services.tax_partner_offers import due_alerts

    async with SessionLocal() as db:
        await due_alerts(db)
        await db.commit()


def _wrap(coro_fn):
    """APScheduler wrapper that prefixes log lines with the job id and
    swallows exceptions so a single failure doesn't poison the next
    tick. Returns the wrapped coroutine factory."""

    async def runner():
        name = coro_fn.__name__
        started = datetime.now(timezone.utc)
        # A tick has no request, so it binds its own context naming the job.
        # Without this a message sent by the five-minute digest would be
        # attributable to nobody; with it, the page can say which job sent it.
        with request_context.bind(actor_label="cron", job=name):
            try:
                await coro_fn()
            except Exception:
                log.exception("scheduler job %s failed", name)
            finally:
                elapsed = (datetime.now(timezone.utc) - started).total_seconds()
                log.info("scheduler job %s finished in %.2fs", name, elapsed)

    return runner


# ── Job implementations ────────────────────────────────────────────────
#
# Each job is a thin shell here. Real logic lives in the phase-specific
# service that owns it (loan_intake_automation, summarizer, etc.). This
# file is only the schedule registry.


async def job_summary_dirty_drain() -> None:
    """Phase 6 — refresh Living Loan File on every Loan that's been
    flagged dirty since the last drain. Hard-capped at 20 loans per
    tick to bound Anthropic spend."""
    from app.services.activity_log import drain_summary_dirty  # local import to avoid circular

    await drain_summary_dirty(limit=20)


async def job_admin_activity_digest() -> None:
    """Email super admins a digest of client/broker platform activity."""
    from app.services.admin_activity import run_admin_activity_digest  # local import to avoid circular

    await run_admin_activity_digest()


async def job_profile_enrichment() -> None:
    """Industry suggestions and pending document checks, a few files per tick."""
    from app.db import SessionLocal
    from app.services.profile_enrichment import enrich_profiles

    async with SessionLocal() as db:
        await enrich_profiles(db)


async def job_evaluate_pending_prequals() -> None:
    """Phase 5 (deferred) — auto-approval pass over pending prequals.
    Local import to avoid pulling the prequal router into module
    init."""
    from app.services.prequal_evaluator import evaluate_pending_requests

    await evaluate_pending_requests(limit=20)


async def job_doc_reminders() -> None:
    """Phase 4 — reminders + escalations for outstanding docs."""
    from app.services.loan_intake_automation import evaluate_doc_reminders

    await evaluate_doc_reminders()


async def job_calendar_lookahead() -> None:
    """Phase 7+ — emit `Activity(kind='calendar.reminder')` rows for
    every pending calendar event whose `starts_at` falls in the next
    24h. The future notifier (email/SMS) consumes these activities."""
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.enums import CalendarEventStatus
    from app.models.activity import Activity
    from app.models.event import CalendarEvent
    from datetime import timedelta

    async with SessionLocal() as db:
        now = datetime.now(timezone.utc)
        horizon = now + timedelta(hours=24)
        rows = (
            await db.execute(
                select(CalendarEvent).where(
                    CalendarEvent.status == CalendarEventStatus.PENDING,
                    CalendarEvent.starts_at >= now,
                    CalendarEvent.starts_at <= horizon,
                )
            )
        ).scalars().all()
        emitted = 0
        for ev in rows:
            db.add(
                Activity(
                    loan_id=ev.loan_id,
                    actor_id=None,
                    actor_label="ai",
                    kind="calendar.reminder",
                    summary=f"Calendar reminder: {ev.title}",
                    payload={
                        "event_id": str(ev.id),
                        "starts_at": ev.starts_at.isoformat(),
                        "owner_user_id": str(ev.owner_user_id) if ev.owner_user_id else None,
                        "kind": ev.kind,
                        "priority": ev.priority,
                    },
                )
            )
            emitted += 1
        await db.commit()
        log.info("calendar_lookahead emitted=%d horizon=24h", emitted)


async def job_file_updates_drain() -> None:
    """Batch a file's pending timeline events into one email per person."""
    from app.db import SessionLocal
    from app.services.file_events import drain_notices

    async with SessionLocal() as db:
        sent = await drain_notices(db)
        if sent:
            log.info("file_updates_drain emails=%d", sent)


async def job_form_pdf_refresh() -> None:
    """Redraw a financial form's PDF once nobody has typed into it for 120s."""
    from app.db import SessionLocal
    from app.services.drafted_forms import drain_form_refresh_queue

    async with SessionLocal() as db:
        drawn = await drain_form_refresh_queue(db)
        if drawn:
            log.info("form_pdf_refresh forms=%d", drawn)


async def job_booking_reminders() -> None:
    """Deliver persisted booking operations and reminders exactly once."""
    from app.services.booking_operations import dispatch_due_operations
    from app.services.booking_reminders import (
        dispatch_due_reminders,
        dispatch_pending_confirmations,
    )

    operated = await dispatch_due_operations()
    confirmed = await dispatch_pending_confirmations()
    sent = await dispatch_due_reminders()
    if operated:
        log.info("booking_operations completed=%d", operated)
    if confirmed:
        log.info("booking_confirmations completed=%d", confirmed)
    if sent:
        log.info("booking_reminders sent=%d", sent)


async def job_prospect_email_dispatch() -> None:
    """Claim and send Dealer Prospect drafts whose review window elapsed."""
    from app.services.prospect_outreach import dispatch_due_drafts

    sent = await dispatch_due_drafts()
    if sent:
        log.info("prospect_email_dispatch sent=%d", sent)


async def job_payment_dispatch() -> None:
    from app.services.payment_processing import run_payment_jobs

    result = await run_payment_jobs()
    if any(result.values()):
        log.info("payment_dispatch: %s", result)


async def job_payment_transfer_sync() -> None:
    from app.services.payment_processing import sync_payment_transfer_events

    applied = await sync_payment_transfer_events()
    if applied:
        log.info("payment_transfer_sync: applied %s event(s)", applied)


async def job_loan_collection() -> None:
    from app.services.loan_collection import run_collection_jobs

    result = await run_collection_jobs()
    if result["notifications_claimed"]:
        log.info("loan_collection: %s", result)


async def job_archive_stale_booking_drafts() -> None:
    from app.db import SessionLocal
    from app.dealer_os.services import precall

    async with SessionLocal() as db:
        archived = await precall.archive_stale_drafts(db)
        await db.commit()
    if archived:
        log.info("archive_stale_booking_drafts: archived %s draft(s)", archived)


async def job_account_summary_refresh() -> None:
    """Phase 8 — refresh per-client living profile across all active
    clients. Hard-capped at 50 clients per tick."""
    from app.services.ai.client_summarizer import refresh_all_active_clients

    await refresh_all_active_clients(limit=50)


async def job_pipeline_scan() -> None:
    """Phase 10 — pipeline digest. Stalled deals, expiring credit
    pulls, rate-pressure clusters, prequal closing windows."""
    from app.services.ai.pipeline_digest import scan_pipeline

    await scan_pipeline()


async def job_fred_refresh() -> None:
    """Daily pull of every tracked FRED series → upsert into
    fred_observations. Powers the in-app 'today's rates' widgets and
    the public program-page 30-day charts. No-ops (logs) if
    FRED_API_KEY is unset."""
    from app.db import SessionLocal
    from app.services import fred as fred_service

    async with SessionLocal() as db:
        try:
            summary = await fred_service.refresh_all(db)
            await db.commit()
            log.info("fred_refresh: %s", summary)
        except Exception:
            await db.rollback()
            log.exception("fred_refresh: failed; rolled back")


async def job_cadence_pass() -> None:
    """Phase 5 — walk ai_cadence_rules every 30 min and fire
    eligible actions. Draft-first: borrower-facing messages always
    queue as Elara Inbox drafts, not direct sends, unless the rule
    explicitly opts into auto-send."""
    from app.db import SessionLocal
    from app.services.ai.cadence_engine import run_cadence_pass
    from app.services.missing_item_automation import run_missing_item_email_pass

    async with SessionLocal() as db:
        try:
            stats = await run_cadence_pass(db)
            missing_item_stats = await run_missing_item_email_pass(db)
            await db.commit()
            log.info("cadence_pass: %s; missing_item_email: %s", stats, missing_item_stats)
        except Exception:
            await db.rollback()
            log.exception("cadence_pass: failed; rolled back")


async def job_document_scan_drain() -> None:
    """Vision-scan freshly-uploaded Documents flagged
    `scan_dirty=True`. Hard-cap 8 per tick — bounds Anthropic spend
    during a mass upload. Per-doc failure is isolated; one bad
    file doesn't poison the rest of the batch.

    Cost discipline: empty ticks cost nothing (no docs flagged →
    no Anthropic calls). Realistic steady state at borrower-side
    volume is single-digit scans per day.
    """
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models.document import Document
    from app.services.document_scanner import scan_document

    async with SessionLocal() as db:
        rows = (
            await db.execute(
                select(Document.id)
                .where(Document.scan_dirty.is_(True))
                .order_by(Document.created_at.asc())
                .limit(8)
            )
        ).scalars().all()
        if not rows:
            return
        log.info("document_scan_drain: scanning %d docs", len(rows))
        for doc_id in rows:
            try:
                await scan_document(db, doc_id)
                await db.commit()
            except Exception:  # noqa: BLE001
                log.exception("document_scan_drain: scan failed for %s", doc_id)
                await db.rollback()
            await asyncio.sleep(0)


async def job_bucket_ai_review_drain() -> None:
    """Run manually queued bucket AI reviews outside the request path."""
    from app.db import SessionLocal
    from app.services.bucket_ai import drain_bucket_ai_reviews

    async with SessionLocal() as db:
        try:
            count = await drain_bucket_ai_reviews(db, limit=3)
            if count:
                log.info("bucket_ai_review_drain: processed=%d", count)
        except Exception:
            await db.rollback()
            log.exception("bucket_ai_review_drain: failed; rolled back")



async def job_inline_image_sweep() -> None:
    """Remove pasted images that never became part of a message or a note.

    Uploads happen on send, so this only ever finds the narrow case where the
    upload landed and the send that followed it failed. Six-hourly because
    nothing here is urgent — the point is that the pile does not grow forever.
    """
    from app.db import SessionLocal
    from app.services.inline_images import sweep_orphans

    async with SessionLocal() as db:
        try:
            removed = await sweep_orphans(db)
            if removed:
                await db.commit()
        except Exception:  # noqa: BLE001
            log.exception("inline_image_sweep failed")
            await db.rollback()

async def job_bucket_file_analysis_drain() -> None:
    """Analyze files queued on upload-complete so reviews compose from a warm
    per-file cache (no per-review attachment limit, minimal review-time tokens)."""
    from app.db import SessionLocal
    from app.services.bucket_ai import drain_file_analyses

    async with SessionLocal() as db:
        try:
            count = await drain_file_analyses(db, limit=5)
            if count:
                log.info("bucket_file_analysis_drain: processed=%d", count)
        except Exception:
            await db.rollback()
            log.exception("bucket_file_analysis_drain: failed; rolled back")


async def job_lender_inbound_poll() -> None:
    """Pull new lender-tagged emails from Gmail every 60s and append
    them to the LenderThread mailbox. Single-instance assumption (one
    container = one poller). Self-no-ops when USE_FAKE_INBOX=true or
    when GMAIL_* env vars aren't set."""
    from app.services.email.inbound_poller import run_inbound_poll

    await run_inbound_poll()


async def job_user_inbox_sync() -> None:
    """Phase 4 — sync the delegated Workspace mailbox into the isolated EmailMessage
    inbox (encrypted bodies, matched to loan/client, body-less breadcrumbs). Self-
    no-ops unless USER_INBOX_SYNC_ENABLED and Gmail DWD is configured; dedups on the
    gmail message id, so a double-fire is harmless."""
    from app.services.email.user_inbox_sync import run_user_inbox_sync

    await run_user_inbox_sync()


async def job_gmail_watch_renew() -> None:
    """Re-register the Gmail Pub/Sub watch (expires ~7 days). Runs
    every 24h + once ~10s after startup. Self-no-ops when
    GMAIL_PUBSUB_TOPIC isn't set or Gmail isn't configured — the 60s
    inbound poller remains the fallback either way."""
    from app.services.email.gmail_push import register_gmail_watch

    register_gmail_watch()


async def job_google_calendar_pull() -> None:
    """Fold each connected user's Google Calendar changes into internal
    calendar_events. Walks users whose calendar is connected and runs an
    incremental (syncToken) pull each. No-ops when nobody's connected.
    Idempotent on google_event_id, so a double-fire is harmless."""
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models.google_account import GoogleAccount
    from app.services.google.calendar_sync import pull_events

    async with SessionLocal() as db:
        user_ids = (
            await db.execute(
                select(GoogleAccount.user_id).where(
                    GoogleAccount.calendar_connected.is_(True),
                    GoogleAccount.status == "active",
                )
            )
        ).scalars().all()
        for uid in user_ids:
            try:
                await pull_events(db, uid)
                await db.commit()
            except Exception:  # noqa: BLE001
                await db.rollback()
                log.exception("google_calendar_pull failed user=%s", uid)


async def job_reengagement_pass() -> None:
    """Hourly AI re-engagement pass — escalates outreach to email /
    SMS / WhatsApp for borrowers who've gone quiet on a time-sensitive
    file. Self-no-ops without an Anthropic key; the email rung is
    dormant until SES is configured. See
    app/services/ai/reengagement.run_reengagement_pass."""
    from app.services.ai.reengagement import run_reengagement_pass

    await run_reengagement_pass()


# ── AI Agents — the broker's configurable AI workers (alembic 0063) ──


async def job_ai_agent_synthesis_drain() -> None:
    """Heavy-AI synthesis drain. Every 2 min, picks AI-Agent playbooks
    + showing guides flagged `generation_status='generating'` and runs
    the Sonnet synthesis. Hard-capped per tick to bound spend. Mirrors
    job_document_scan_drain. Self-no-ops with nothing pending."""
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models.ai_agent import AIAgent, AIAgentPlaybook, AIAgentShowingGuide
    from app.services.ai.ai_agent import generate_playbook, generate_showing_guide

    async with SessionLocal() as db:
        playbooks = (
            await db.execute(
                select(AIAgentPlaybook)
                .where(AIAgentPlaybook.generation_status == "generating")
                .limit(4)
            )
        ).scalars().all()
        guides = (
            await db.execute(
                select(AIAgentShowingGuide)
                .where(AIAgentShowingGuide.generation_status == "generating")
                .limit(4)
            )
        ).scalars().all()
        if not playbooks and not guides:
            return
        log.info(
            "ai_agent_synthesis_drain: %d playbooks, %d guides",
            len(playbooks), len(guides),
        )
        for pb in playbooks:
            try:
                agent = await db.get(AIAgent, pb.ai_agent_id)
                if agent is not None:
                    await generate_playbook(db, agent)
                    await db.commit()
            except Exception:  # noqa: BLE001
                log.exception("ai_agent_synthesis_drain: playbook %s failed", pb.id)
                await db.rollback()
        for g in guides:
            try:
                agent = await db.get(AIAgent, g.ai_agent_id)
                if agent is not None:
                    await generate_showing_guide(db, agent)
                    await db.commit()
            except Exception:  # noqa: BLE001
                log.exception("ai_agent_synthesis_drain: guide %s failed", g.id)
                await db.rollback()


async def job_ai_agent_targeting_pass() -> None:
    """Hourly. Re-evaluates each active AI Agent's targeting rules
    against the broker's current pipeline + clients, enrolling new
    matches into ai_agent_leads and retiring stale ones. Separate from
    the cadence engine — touches only ai_agent_leads."""
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.enums import AIAgentStatus
    from app.models.ai_agent import AIAgent
    from app.services.ai.ai_agent import run_targeting

    async with SessionLocal() as db:
        agents = (
            await db.execute(
                select(AIAgent).where(AIAgent.status == AIAgentStatus.ACTIVE)
            )
        ).scalars().all()
        if not agents:
            return
        for agent in agents:
            try:
                result = await run_targeting(db, agent)
                await db.commit()
                if result.get("enrolled") or result.get("retired"):
                    log.info(
                        "ai_agent_targeting_pass: agent=%s enrolled=%s retired=%s",
                        agent.id, result["enrolled"], result["retired"],
                    )
            except Exception:  # noqa: BLE001
                log.exception("ai_agent_targeting_pass: agent %s failed", agent.id)
                await db.rollback()


async def job_ai_agent_pass() -> None:
    """Every 30 min — the AI Agent outreach engine. For each active AI
    Agent, walks its due `ai_agent_leads`, composes a touchpoint
    message, and either drafts it (draft-first / warm-up) or sends it
    (auto). Honors per-agent cadence + exit rules. Separate job from
    the existing cadence engine — scoped only to ai_agent_leads."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import select

    from app.db import SessionLocal
    from app.enums import AIAgentStatus
    from app.models.ai_agent import (
        AIAgent,
        AIAgentExitRules,
        AIAgentLead,
        AIAgentMessage,
    )
    from app.models.client import Client
    from app.services.ai.ai_agent import compose_message, touchpoint_for_attempt

    now = datetime.now(timezone.utc)
    PER_TICK = 25  # bound Anthropic spend per pass

    async with SessionLocal() as db:
        agents = (
            await db.execute(
                select(AIAgent).where(AIAgent.status == AIAgentStatus.ACTIVE)
            )
        ).scalars().all()
        if not agents:
            return

        processed = 0
        for agent in agents:
            if processed >= PER_TICK:
                break
            exit_rules = (
                await db.execute(
                    select(AIAgentExitRules).where(
                        AIAgentExitRules.ai_agent_id == agent.id
                    )
                )
            ).scalar_one_or_none()
            max_attempts = exit_rules.max_email_attempts if exit_rules else 5
            max_days = exit_rules.max_days_in_sequence if exit_rules else 14
            cadence = agent.cadence or [0]

            leads = (
                await db.execute(
                    select(AIAgentLead)
                    .where(AIAgentLead.ai_agent_id == agent.id)
                    .where(AIAgentLead.status == "active")
                    .where(
                        (AIAgentLead.next_action_at.is_(None))
                        | (AIAgentLead.next_action_at <= now)
                    )
                    .limit(PER_TICK - processed)
                )
            ).scalars().all()

            for lead in leads:
                processed += 1
                try:
                    # Exit-rule checks.
                    enrolled = lead.enrolled_at or lead.created_at or now
                    if (
                        lead.attempts_made >= max_attempts
                        or lead.attempts_made >= len(cadence)
                        or (now - enrolled) > timedelta(days=max_days)
                    ):
                        lead.status = "exited"
                        continue

                    client = await db.get(Client, lead.client_id)
                    if client is None:
                        lead.status = "exited"
                        continue

                    tp = touchpoint_for_attempt(agent, lead.attempts_made)
                    composed = await compose_message(
                        db, agent, client=client, touchpoint_key=tp
                    )
                    # Auto-send only when fully active (not warm-up).
                    auto = agent.send_mode == "auto" and not agent.warmup_mode
                    msg_status = "draft"
                    sent_at = None
                    provider_id = None
                    if auto:
                        sent_ok, provider_id = await _ai_agent_send_email(
                            client.email, composed["subject"], composed["body"]
                        )
                        msg_status = "sent" if sent_ok else "draft"
                        sent_at = now if sent_ok else None

                    db.add(
                        AIAgentMessage(
                            ai_agent_id=agent.id,
                            lead_id=lead.id,
                            client_id=client.id,
                            touchpoint_key=tp,
                            channel="email",
                            subject=composed["subject"][:300],
                            body=composed["body"],
                            status=msg_status,
                            sent_at=sent_at,
                            provider_message_id=provider_id,
                        )
                    )
                    lead.attempts_made += 1
                    lead.last_outbound_at = now
                    # Schedule the next touchpoint, or retire.
                    if lead.attempts_made >= len(cadence):
                        lead.next_action_at = None
                    else:
                        gap = max(
                            1,
                            cadence[lead.attempts_made]
                            - cadence[lead.attempts_made - 1],
                        )
                        lead.next_action_at = now + timedelta(days=gap)
                    await db.commit()
                except Exception:  # noqa: BLE001
                    log.exception("ai_agent_pass: lead %s failed", lead.id)
                    await db.rollback()
                await asyncio.sleep(0)


async def _ai_agent_send_email(
    to_email: str | None, subject: str, body: str
) -> tuple[bool, str | None]:
    """Best-effort SES send for an auto-send AI Agent. Returns
    (sent, provider_message_id). No-ops gracefully when SES isn't
    configured or there's no recipient."""
    if not (to_email or "").strip():
        return False, None
    try:
        from app.services.email.ses_client import send_email

        result = send_email(to_email=to_email, subject=subject, body_text=body)
        return bool(result.ok), result.message_id
    except Exception as exc:  # noqa: BLE001
        log.warning("ai_agent send_email failed: %s", exc)
        return False, None


async def job_dealer_os_plaid_refresh() -> None:
    """Refresh only due Audit activity or statement evidence."""
    from app.dealer_os.services.plaid_sync import refresh_due

    result = await refresh_due()
    if result.get("items"):
        log.info("dealer_os_plaid_refresh: synced %s item(s)", result["items"])


async def job_application_plaid_refresh() -> None:
    from app.services.application_plaid_sync import refresh_due

    result = await refresh_due()
    if result["items"]:
        log.info("application_plaid_refresh: synced %s item(s)", result["items"])


async def job_pipeline_follow_up() -> None:
    from app.services.pipeline_follow_up import drain

    await drain()


async def job_working_capital_alerts() -> None:
    from app.services.working_capital_alerts import drain_working_capital_alerts

    await drain_working_capital_alerts()


async def job_connection_alerts() -> None:
    from app.services.connection_alerts import drain_connection_alerts

    await drain_connection_alerts()


async def job_plaid_report_recovery() -> None:
    """Recover existing requests if the webhook or its background task was lost."""
    from app.services.application_plaid_sync import recover_asset_reports

    recovered = await recover_asset_reports()
    if recovered:
        log.info("plaid_report_recovery: ingested %s report(s)", recovered)


async def job_plaid_cleanup() -> None:
    from app.services import plaid_lifecycle, plaid_payment_lifecycle

    reports = await plaid_lifecycle.cleanup_asset_reports()
    items = await plaid_lifecycle.cleanup_disconnected_items()
    sources = await plaid_payment_lifecycle.cleanup_payment_items()
    if reports or items or sources:
        log.info("plaid_cleanup: reports=%s items=%s payment_sources=%s", reports, items, sources)


async def job_financial_debt_batch_imports() -> None:
    from app.services.financial_debt_batch_imports import drain_pending

    await drain_pending(limit=2)
