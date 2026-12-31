"""Application config — loaded from .env via pydantic-settings."""

from __future__ import annotations

from copy import copy
from datetime import UTC, datetime
from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.qc_address import QC_ADDRESS, is_retired_qc_address


def _preserve_provider_key_blanks(source):
    """Explicit blanks for current provider keys disable legacy credential fallback."""
    unfiltered = copy(source)
    unfiltered.env_ignore_empty = False
    values = unfiltered._load_env_vars()
    for field in (
        "quidity_flex_api_key",
        "middesk_production_key",
        "middesk_verify_api_key",
        "middesk_production_webhook_secret",
    ):
        name = source.env_prefix + field
        if not source.case_sensitive:
            name = name.lower()
        if values.get(name) == "":
            source.env_vars = {**source.env_vars, name: ""}
    return source


class Settings(BaseSettings):
    # env_ignore_empty: skip shell vars set to empty string so .env wins.
    # Without this, an exported but-blank provider key shadows .env.
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_ignore_empty=True)

    @classmethod
    def settings_customise_sources(
        cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings
    ):
        return (
            init_settings,
            _preserve_provider_key_blanks(env_settings),
            _preserve_provider_key_blanks(dotenv_settings),
            file_secret_settings,
        )

    # Database
    database_url: str = Field(default="postgresql+asyncpg://qc:qc@localhost:5432/qc")
    database_url_sync: str = Field(default="postgresql+psycopg://qc:qc@localhost:5432/qc")

    # Manual synthetic-fixture testing only. Never accepts live keys or a custom API host.
    middesk_sandbox_enabled: bool = False
    middesk_sandbox_profile_ids: str = ""
    middesk_sandbox_api_key: SecretStr = SecretStr("")
    middesk_sandbox_webhook_secret: SecretStr = SecretStr("")

    # Production Middesk APIs use this credential. None permits legacy Prefill configuration.
    middesk_production_key: SecretStr | None = None

    # Production Verify requires this master switch plus an explicit profile ID or a file-specific staff grant.
    middesk_verify_enabled: bool = False
    middesk_verify_profile_ids: str = ""
    middesk_verify_api_key: SecretStr | None = None
    middesk_production_webhook_secret: SecretStr = SecretStr("")

    # Public UltraFlex business prefill.
    middesk_prefill_enabled: bool = False
    middesk_prefill_api_key: SecretStr = SecretStr("")
    middesk_prefill_daily_limit: int = Field(default=250, ge=1, le=10_000)

    # Authenticated partner intake uses the same production credential.
    middesk_partner_prefill_enabled: bool = False

    # CORS
    cors_origins: str = (
        "http://localhost:3000,http://localhost:8081,http://localhost:19006,"
        "https://qualifiedcommercial.com,https://www.qualifiedcommercial.com,"
        "https://app.qualifiedcommercial.com,https://agreement.qualifiedcommercial.com,"
        "https://audit.qualifiedcommercial.com,https://rep.qualifiedcommercial.com,"
        "https://capital.qualifiedcommercial.com"
    )
    frontend_app_url: str = "https://app.qualifiedcommercial.com"
    rep_app_url: str = "https://rep.qualifiedcommercial.com"
    audit_app_url: str = "https://audit.qualifiedcommercial.com"
    capital_app_url: str = "https://capital.qualifiedcommercial.com"
    public_api_url: str = "https://api.qualifiedcommercial.com"
    resource_marketing_url: str = "https://qualifiedcommercial.com"
    # Permit the isolated offers relay on the two write-only receipt routes only.
    ultraflex_offer_relay_enabled: bool = False
    # Private, operator-reviewed daily offer-only aggregate CSV. Empty disables costs.
    ultraflex_offer_spend_csv: str = ""
    # Optional reviewed platform aggregates. Empty preserves the offer-only reader.
    acquisition_spend_csv: str = ""
    # Dedicated Google Ads reporting identity. Never use a staff OAuth session.
    google_ads_enabled: bool = False
    google_ads_customer_id: str = ""
    google_ads_search_campaign_id: str = ""
    google_ads_service_account_email: str = ""
    google_ads_service_account_json: SecretStr = SecretStr("")
    # Independent, read-only Meta account reporting. No link to advertising writes.
    meta_ads_enabled: bool = False
    meta_ads_account_id: str = ""
    meta_ads_api_version: str = ""
    meta_ads_access_token: SecretStr = SecretStr("")
    blueprint_mobile_enabled: bool = False
    blueprint_plaid_redirect_uri: str = ""
    blueprint_waf_proxy_secret: SecretStr = SecretStr("")
    blueprint_waf_script_url: str = ""

    # Clerk (auth)
    clerk_secret_key: str = ""
    resource_token_secret: str = ""
    resource_nurture_enabled: bool = False
    email_marketing_enabled: bool = True
    # When true, a Clerk session that still owes its two-step-verification
    # setup is rejected. Ships OFF so every account can enrol without being
    # locked out; flip it in Secrets Manager once `two_factor_enabled` is true
    # for everyone. Reversible in one env var.
    require_mfa: bool = False
    clerk_jwks_url: str = ""
    clerk_issuer: str = ""

    # AWS Bedrock AI
    bedrock_enabled: bool = False
    aws_bearer_token_bedrock: str = ""
    bedrock_region: str = ""
    bedrock_model_heavy: str = "us.anthropic.claude-sonnet-4-6"
    bedrock_model_light: str = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
    # Shadow records legacy/content-first outcome comparisons without another
    # model call. Ingestion stays permissive in both modes; active omits audits.
    evidence_decision_mode: Literal["shadow", "active"] = "shadow"

    # Estimated Bedrock Claude prices per 1M tokens, used for local cost
    # attribution. Alert thresholds live in AppSettings.ai_spend so
    # super-admins can tune them from the dashboard.
    ai_pricing_light_input_per_mtok: float = 0.80
    ai_pricing_light_output_per_mtok: float = 4.00
    ai_pricing_heavy_input_per_mtok: float = 3.00
    ai_pricing_heavy_output_per_mtok: float = 15.00
    # Dealer-prospect outreach uses Nova Micro through the Bedrock Converse
    # API.  Keep its model and published token rates separate from the Claude
    # light/heavy switch so usage attribution remains honest.
    prospect_bedrock_model: str = "amazon.nova-micro-v1:0"
    ai_pricing_nova_micro_input_per_mtok: float = 0.035
    ai_pricing_nova_micro_output_per_mtok: float = 0.14

    # Dealer prospect pipeline rollout. Keep disabled until the shared mailbox,
    # approved collateral, and pilot-agent UI are configured in an environment.
    dealer_prospect_pipeline_enabled: bool = False

    # AWS
    aws_access_key_id: str = ""
    aws_secret_access_key: str = ""
    aws_region: str = "us-east-1"
    s3_bucket: str = "qc-documents-dev"
    buckets_s3_prefix: str = "buckets/prod"
    buckets_kms_key_id: str = ""

    # iSoftpull
    # Two-key auth: public key identifies the account; private key authenticates
    # (carried as bearer / HMAC depending on what iSoftPull's contract turns out
    # to be — verify on first live call). The legacy single `isoftpull_api_key`
    # alias is preserved so existing .env files still load — when only the
    # legacy key is present the client treats it as the private key.
    isoftpull_public_key: str = ""
    isoftpull_private_key: str = ""
    isoftpull_api_key: str = ""  # legacy / fallback for private_key
    isoftpull_api_url: str = "https://app.isoftpull.com/api/v2"
    isoftpull_timeout_seconds: float = 15.0
    isoftpull_max_retries: int = 2
    # Server-side dashboard login — bridge until Full Feed is enabled.
    # When set, the backend logs into iSoftPull as a real user and scrapes
    # the report HTML to extract the parsed FICO from the report viewer.
    isoftpull_login_email: str = ""
    isoftpull_login_password: str = ""
    isoftpull_dashboard_url: str = "https://app.isoftpull.com"

    # Stripe — client payment authorization. Card entry must happen through
    # Stripe-hosted elements/SDKs; the backend only stores reusable tokens and
    # non-sensitive card metadata.
    stripe_secret_key: str = ""
    stripe_publishable_key: str = ""
    stripe_webhook_secret: str = ""
    # ACH money movement ships dark. Historical payment reads remain
    # available when disabled, while obligation creation, authorization,
    # release, retries, and refunds fail closed at the API boundary.
    payments_enabled: bool = False
    payments_ach_legal_approved: bool = False
    payments_counter_signatory_name: str = ""
    payments_counter_signatory_title: str = ""
    payments_counter_signatory_email: str = ""
    # Refunds are a separate outgoing movement. Keep them dark until the
    # production return/refund simulation and reconciliation policy pass.
    payment_refunds_enabled: bool = False
    # Customer access and new reports only. Staff can still resolve outstanding
    # reports and the collection worker must always respect persisted holds.
    loan_portal_enabled: bool = False
    loan_portal_support_email: str = "support@qualifiedcommercial.com"
    loan_portal_support_phone: str = "+18623841951"
    private_funding_payments_enabled: bool = False
    primary_super_admin_email: str = "franco@qualifiedcommercial.com"
    primary_super_admin_emails: str = ""
    working_capital_daily_reminders_enabled: bool = True
    pipeline_client_followup_enabled: bool = True

    # RentCast
    rentcast_api_key: str = ""

    # Address providers. These credentials are deployment-managed and are
    # never accepted from or returned to a frontend. QCDashboard only selects
    # which configured provider is active.
    geoapify_api_key: str = ""
    google_server_api_key: str = ""

    # Provider secrets
    # Super-admin managed provider keys are encrypted before they are stored
    # in Postgres. In production, set provider_secrets_kms_key_id so EC2 IAM
    # can use AWS KMS. Local/dev falls back to Fernet with this key or a
    # deterministic dev key derived from existing app secrets.
    provider_secrets_kms_key_id: str = ""
    provider_secrets_encryption_key: str = ""

    # Quidity credentials are deployment-managed and never sent to a frontend.
    # Sandbox is the default. Sensitive snapshots use the existing private
    # file-key/SSE-KMS storage (s3_bucket + buckets_kms_key_id), never a dev key.
    quidity_flex_api_key: str | None = None
    # Deprecated Flex compatibility only; never a fallback for another product.
    quidity_partner_api_key: str = ""
    quidity_partner_base_url: str = "https://portal.quidity.fund/api/partner/sandbox/v1"
    quidity_public_enabled: bool = False
    ultraflex_staged_enabled: bool = False
    # The secure assistant and supervised queue are independent of carrier activation.
    # Internal funding duty roster. Never activates applicant outreach or enrolls existing files.
    lead_response_enabled: bool = False
    lead_response_push_enabled: bool = False
    lead_response_duty_ids: str = ""
    lead_response_backup_ids: str = ""
    lead_response_push_device_ids: str = ""
    # Independent of assistant drafting, customer channels and native push.
    # Preview authenticates the owner but never queries a lead.
    owner_briefing_mode: Literal["off", "preview", "live"] = "off"
    concierge_enabled: bool = True
    # Offer the separate inbound WhatsApp AI disclosure in a protected application.
    # This does not activate a sender, a model, or a reminder.
    concierge_whatsapp_inbound_consent: bool = False
    # Separate, optional consent to one unattended WhatsApp reminder. Approval
    # of a specific zero-cost template is an independent dispatch switch.
    concierge_whatsapp_reminder_consent: bool = False
    concierge_whatsapp_reminder_approved: bool = False
    # Inbound application support. Independent of SMS, reminders and the owner report.
    concierge_social_enabled: bool = False
    concierge_social_key: SecretStr = SecretStr("")
    concierge_social_messenger: Literal["off", "review", "live"] = "off"
    concierge_social_instagram: Literal["off", "review", "live"] = "off"
    concierge_social_whatsapp: Literal["off", "review"] = "off"
    concierge_social_page_id: str = ""
    concierge_social_instagram_id: str = ""
    concierge_social_meta_app_id: str = ""
    concierge_social_meta_secret: SecretStr = SecretStr("")
    concierge_social_page_token: SecretStr = SecretStr("")
    concierge_social_waba_id: str = ""
    concierge_social_ycloud_secret: SecretStr = SecretStr("")
    # Explicit, time-bounded production attestation for reviewed assets, free
    # service, native operator echoes, human coverage and credit-only inference.
    concierge_social_verified_until: datetime | None = None
    # Require a fresh, channel-specific provider clearance in addition to
    # installation-wide checks. A previous app grant cannot clear a restriction.
    concierge_social_messenger_checked_at: datetime | None = None
    concierge_social_instagram_checked_at: datetime | None = None
    concierge_social_messenger_cleared_until: datetime | None = None
    concierge_social_instagram_cleared_until: datetime | None = None
    # Exact reviewed app, Page, native account and permitted audience.
    # Empty or malformed grants disable pairing and automated responses.
    concierge_social_messenger_scope: SecretStr = SecretStr("")
    concierge_social_instagram_scope: SecretStr = SecretStr("")
    concierge_social_claude: bool = False
    concierge_social_apply: bool = False
    # Only signed, fresh, person-initiated Messenger and Instagram turns.
    # This does not change the hours of staff, reminders or any other channel.
    concierge_social_inbound_after_hours: bool = False
    # Compose public DM replies from approved topic codes. Never fall back to
    # fixed copy when the model or the credit grant is unavailable.
    concierge_social_dialogue: bool = False
    # Only eligible, user-initiated social turns. No subscription to follows.
    concierge_social_discovery: bool = False
    concierge_automation: bool = False
    concierge_sms_1951_approved: bool = False
    concierge_android_ingress_approved: bool = False
    concierge_reminders_approved: bool = False
    concierge_bedrock: bool = False
    # Direct Claude is for private operator drafts only. No provider fallback.
    concierge_claude_enabled: bool = False
    concierge_claude_api_key: SecretStr = SecretStr("")
    # Opt-in EC2 workload identity. Mutually exclusive with the direct API key.
    concierge_claude_wif_enabled: bool = False
    concierge_claude_wif_federation_rule_id: str = ""
    concierge_claude_wif_organization_id: str = ""
    concierge_claude_wif_service_account_id: str = ""
    concierge_claude_wif_workspace_id: str = ""
    concierge_claude_start_at: datetime | None = None
    concierge_claude_expires_at: datetime | None = None
    concierge_claude_opening_cents: int = Field(default=10000, ge=0, le=10000)
    # Manual, grant-specific billing verification. The operator must first
    # verify that the provider blocks any charge beyond the Max allowance.
    concierge_claude_max_only_until: datetime | None = None
    concierge_claude_max_organization_id: str = ""
    ultraflex_decision_sla_enabled: bool = False
    ultraflex_soft_pull_confirmed: bool = False

    # FRED (Federal Reserve Economic Data) — daily index pull
    # Get a key at https://fred.stlouisfed.org/docs/api/api_key.html
    fred_api_key: str = ""
    fred_api_url: str = "https://api.stlouisfed.org/fred"

    # Gmail
    # Service-account path: when set, the Gmail client uses domain-wide
    # delegation rather than the (deferred) end-user OAuth flow. The SA must
    # have Gmail scopes authorized in Workspace admin and `gmail_delegated_user`
    # must be a real mailbox in the same workspace.
    gmail_service_account_path: str = ""
    gmail_delegated_user: str = ""
    # End-user Google OAuth (per-user Gmail/Calendar/Drive connect). The same
    # Web-application client is used for all three services; scopes are requested
    # incrementally per feature. Redirect URI must be registered in the GCP
    # console and point at GET /api/v1/google/oauth/callback.
    gmail_oauth_client_id: str = ""
    gmail_oauth_client_secret: str = ""
    google_oauth_redirect_uri: str = (
        ""  # e.g. https://api.qualifiedcommercial.com/api/v1/google/oauth/callback
    )
    # Gmail Pub/Sub push — real-time inbound. When `gmail_pubsub_topic`
    # is set (projects/<proj>/topics/<topic>) the app registers a
    # users.watch() on the delegated mailbox's INBOX; Gmail then pushes
    # to that topic, the Pub/Sub subscription POSTs /webhooks/gmail, and
    # we run an immediate inbound poll. `gmail_push_token` is the shared
    # secret carried in the webhook URL (?token=) — pushes that don't
    # match are rejected. Empty topic => push disabled, the 60s poller
    # still runs as the fallback.
    gmail_pubsub_topic: str = ""
    gmail_push_token: str = ""
    use_fake_inbox: bool = True
    # Phase 4 — per-message Workspace-mailbox inbox sync (the isolated inbox).
    # Ships dormant: even with Gmail DWD configured, the inbox sync only runs when
    # this is explicitly enabled, so the code can deploy before the feature is live.
    user_inbox_sync_enabled: bool = False

    # Firebase Cloud Messaging — path to the Firebase Admin SDK
    # service-account JSON. Used by app/services/push.py to send
    # FCM HTTPv1 messages to the ANDROID app (qcmobile). When empty,
    # push.py logs a debug note and no-ops — useful for local dev
    # where you don't want to wire FCM yet.
    firebase_credentials_path: str = ""

    # Apple Push Notification service (APNs) — token-based (.p8) auth
    # for the iOS app (qcmobile-ios). push.py sends iOS device tokens
    # directly to APNs, parallel to the Android FCM path; routing is
    # by the device row's `platform` ("ios" → APNs, else → FCM).
    # When apns_key_path is empty the iOS branch no-ops silently,
    # exactly like the FCM gate above.
    #   apns_key_path    AuthKey_XXXX.p8 from the Apple Developer
    #                    portal (Keys → APNs). Gitignored.
    #   apns_key_id      the 10-char Key ID for that key
    #   apns_team_id     Apple Developer Team ID
    #   apns_bundle_id   app bundle id == APNs topic
    #   apns_use_sandbox True for dev-client builds, False for
    #                    TestFlight / App Store (production APNs).
    #                    Wrong environment = silent non-delivery.
    apns_key_path: str = ""
    apns_key_id: str = ""
    apns_team_id: str = ""
    apns_bundle_id: str = "com.qualifiedcommercial.mobile"
    apns_use_sandbox: bool = True

    # AWS SES — used for AI re-engagement email (auto-send, nurture-grade
    # deliverability), distinct from the Gmail transport used for
    # operational lender mail. Auth is the EC2 instance role (no keys);
    # the role needs ses:SendEmail. When ses_from_address is empty the
    # SES path no-ops silently — the re-engagement engine still runs,
    # the email rung just logs "dormant".
    # Transactional SMS. The selected provider is explicit and there is no
    # automatic fallback: a failed Twilio send must not unexpectedly leave by
    # AWS (or vice versa). Keep both providers configured so switching is one
    # environment change plus a service restart.
    sms_provider: str = "aws"  # aws | twilio
    sms_origination_number: str = ""
    sms_production: bool = False
    sms_webhook_token: str = ""
    twilio_account_sid: str = ""
    twilio_api_key_sid: str = ""
    twilio_api_key_secret: str = ""
    twilio_auth_token: str = ""
    twilio_messaging_service_sid: str = ""
    twilio_from_number: str = ""
    twilio_validate_signatures: bool = True

    # QCRelay — the SMS + WhatsApp relay on this box (/home/ubuntu/QCRelay).
    # Tailnet-only; it holds no consent state and decides nothing about who may
    # be contacted. Prefer a MagicDNS name over a raw 100.x address. When set,
    # SMS_PROVIDER may also be "android": the message leaves a physical
    # handset's SIM over Tailscale. That path is deliberately NOT gated on
    # sms_production — that flag means "AWS granted production access" and is
    # forced false on every service start by the A2P pause drop-in, which would
    # strand the tablet for an unrelated reason.
    relay_sms_url: str = ""
    relay_auth_token: str = ""

    # AI re-engagement auto-send, per channel. OFF by default and meant to stay
    # that way until someone deliberately turns it on: this is the one path that
    # texts a borrower with no human in the loop, so shipping it enabled would
    # start messaging people the moment it deployed. With it off, the engine
    # still runs and still records the composed draft for review.
    reengagement_autosend_sms: bool = False

    ses_region: str = "us-east-1"
    ses_from_address: str = ""
    ses_configuration_set: str = ""
    # Exact SNS topic allowed to drive SES delivery state and suppression.
    # Empty is intentionally fail-closed at the public webhook.
    ses_feedback_topic_arn: str = ""

    # Dealer Prospect Outreach. SES sends from the established transactional
    # identity, while replies route through a per-draft plus alias at Support
    # so they can be correlated to the correct prospect. The alternate contact
    # is displayed in the locked footer but is not added as a second Reply-To.
    prospect_from_email: str = "no-reply@qualifiedcommercial.com"
    prospect_from_name: str = "Qualified Commercial Dealer Desk"
    prospect_reply_to_email: str = "support@qualifiedcommercial.com"
    prospect_alternate_contact_email: str = "franco@qualifiedcommercial.com"
    prospect_mailing_address: str = QC_ADDRESS
    qc_notice_address: str = QC_ADDRESS
    prospect_email_review_seconds: int = 60
    # SES v1 raw messages have a 10 MB wire limit; MIME/base64 overhead makes
    # seven million attachment bytes a conservative all-or-none ceiling.
    prospect_email_max_attachment_bytes: int = 7_000_000
    prospect_secure_bundle_days: int = 7
    # Collateral uploads fail closed unless a ClamAV daemon completes an
    # INSTREAM scan. The daemon should be reachable only from the API runtime.
    prospect_collateral_clamd_host: str = ""
    prospect_collateral_clamd_port: int = 3310
    prospect_collateral_clamd_timeout_seconds: float = 15.0

    app_env: str = "development"
    log_level: str = "INFO"

    @field_validator(
        "concierge_social_messenger_checked_at", "concierge_social_instagram_checked_at"
    )
    @classmethod
    def past_native_check(cls, value: datetime | None) -> datetime | None:
        """Ignore a scheduled date at configuration load so time cannot activate it."""
        if value is None or value.utcoffset() is None or value > datetime.now(UTC):
            return None
        return value

    @field_validator("twilio_validate_signatures", mode="before")
    @classmethod
    def fail_closed_on_invalid_twilio_signature_flag(cls, value: object) -> bool:
        """A malformed secret must never disable verification or stop startup."""
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"1", "true", "yes", "on"}:
                return True
            if normalized in {"0", "false", "no", "off"}:
                return False
        return True

    @field_validator("prospect_mailing_address", "qc_notice_address", mode="after")
    @classmethod
    def migrate_retired_qc_address(cls, value: str) -> str:
        # Keep an old runtime setting from taking precedence over the corrected default.
        return QC_ADDRESS if is_retired_qc_address(value) else value

    @field_validator("prospect_from_email", mode="after")
    @classmethod
    def migrate_legacy_prospect_sender(cls, value: str) -> str:
        """Keep the retired Dealer Desk sender from overriding production."""
        if value.strip().lower() == "dealers@qualifiedcommercial.com":
            return "no-reply@qualifiedcommercial.com"
        return value

    @field_validator("prospect_reply_to_email", mode="after")
    @classmethod
    def migrate_legacy_prospect_reply_mailbox(cls, value: str) -> str:
        """Route legacy Dealer Desk reply configuration through Support."""
        if value.strip().lower() == "dealers@qualifiedcommercial.com":
            return "support@qualifiedcommercial.com"
        return value

    @property
    def cors_origins_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def bedrock_runtime_region(self) -> str:
        return self.bedrock_region or self.aws_region

    @property
    def ai_provider_enabled(self) -> bool:
        return self.bedrock_enabled or bool(self.aws_bearer_token_bedrock)


@lru_cache
def get_settings() -> Settings:
    return Settings()
