# Quidity two-year term-loan integration

Implemented locally after explicit authorization for the public form and underwriting action to collect, encrypt and transmit owners' SSNs, dates of birth and home addresses to Quidity. Nothing in this branch is deployed. Public automation ships disabled until its coordinated release is configured.

## Contract and scope

The documented API accepts `two_year_term_loan`, $5,001–$250,000, annual revenue $10,000–$50,000,000, and 1–3 adult owners whose combined ownership is 50–100%. Its full application requires business legal name/EIN/entity/address/contact, a named applicant, revenue/purpose and each owner's SSN, date of birth, home address, ownership, email and phone.

The public scope is `/small-business-loans/fast-working-capital-loan` (including Spanish and comparisons selecting it), using its existing internal-file creation. Jumbo, EZ, secured refinancing and the separate `/programs/quidity-working-capital` request are not automatic Quidity entry points. The guarded underwriting action can explicitly submit another eligible existing internal file to the same vendor product.

Schema: `app/schemas/quidity_submission.py`. A frontend may provide only `business`, `contact`, `loan`, `owners` in `quidity_application`, plus distinct `quidity_consent: true`. The backend owns `product`, `external_reference_id` and `Idempotency-Key`.

## Configuration

Set deployment secrets, never frontend variables or checked-in files:

- `QUIDITY_PARTNER_API_KEY`: sandbox `qd_test_…` or production `qd_live_…`.
- `QUIDITY_PARTNER_BASE_URL`: defaults to `https://portal.quidity.fund/api/partner/sandbox/v1`; production is `https://portal.quidity.fund/api/partner/v1`.
- `QUIDITY_PUBLIC_ENABLED`: defaults to `false` to preserve the legacy short public form during rollout. While false, legacy requests create an internal review only and new nested Quidity requests receive an explicit 503 unavailable response. When true, requests selecting Fast Working Capital must include the full nested application and separate authorization.
- Existing `S3_BUCKET`, `BUCKETS_KMS_KEY_ID` and AWS access to the private file-key objects must be configured. There is no weak development encryption fallback for application snapshots.

Only the documented HTTPS host/path combinations are accepted; key prefix must match environment. Rotating credentials within one environment preserves delivery idempotency. Changing environments never redirects an existing saved request; restore its environment to retry. A file with a sandbox submission is deliberately not silently recreated in production.

Run `alembic upgrade head` to add `0316_quidity_submissions` after `0315_middesk_sandbox` before enabling the integration. The table retains encrypted snapshots and file-linked delivery metadata. Full owners' identifiers must not be copied into intake JSON, Activity payloads or request logs. The safe route class removes rejected input from 422 responses.

Coordinated release order: deploy migration/backend with the public flag false; configure sandbox credentials and file encryption; deploy the updated public form and enable the public flag together; verify the dual receipt in sandbox; switch to production only with production credentials and an explicitly chosen production rollout. Deploying the old short form against a true flag will reject it because the required owner/application data are absent. The guarded manual action is independent of the public rollout flag and checks provider/encryption configuration.

## Underwriting action

`GET /api/v1/application-profiles/{profile_id}/quidity` requires a super admin or underwriter plus the existing file-access guard. It returns `configured`, `environment`, a safe delivery summary, `draft` and `missing_fields` paths. Initial drafts use the canonical file EIN source, current requested amount, current owners and known dealer business address/contact. Saved snapshots never expose SSNs or their original EIN through this endpoint. Responses use `Cache-Control: no-store`.

`POST` to the same path accepts `{ "application": { "business": {}, "contact": {}, "loan": {}, "owners": [] }, "consent": true }` for a new or explicitly correctable application, or `{}` to retry the saved immutable request. The response has the same shape as GET. Only a definitive vendor validation rejection unlocks correction (`can_correct`); timeout retries preserve the same payload/key (`can_retry`). Backend-generated product/reference fields cannot be supplied by the caller.

## Delivery guarantees and status

`enqueue` is transaction-aware and never commits or calls Quidity. Its caller must create the internal application and delivery row in the same transaction, commit, then invoke `dispatch`; periodic `drain_pending` recovers queued work and expired leases after restarts. Snapshots use AES-GCM with a per-file key held outside PostgreSQL in private SSE-KMS storage. Payloads are decrypted only for authorized private reads (SSN/EIN removed) or delivery.

For the new public form, SSNs, owner dates of birth and home addresses remain exclusively in that encrypted snapshot. Canonical owner rows receive only names, contact details and ownership percentages; DOB/address are not duplicated into ordinary owner columns. The protected Quidity drawer can display DOB/address after decrypting the snapshot for an authorized underwriter. This change does not alter the platform's existing storage architecture for identifiers previously collected through other workflows.

Each saved request has a stable canonical payload, UUID idempotency key and `QC-<profile UUID>` external reference. Network failures, 429, temporary server errors and `request_in_progress` retry the exact request. Concurrent sends use a database row lease and claim token; lost responses are replayed with the same provider key. Eight automatic attempts lead to `needs_attention` rather than endless retries. Validation rejection can be explicitly corrected with a new key only when no remote reference was accepted; ambiguous timeouts never permit payload changes. Duplicate conflicts require reconciliation rather than creating a new file.

States: `queued`, `sending`, `submitted`, `retry_pending`, `needs_attention`. `submitted` means Quidity accepted the application, not that credit was approved or underwriting began. Keep the vendor reference, environment, request ID, provider status and missing/recommended document categories attached to the internal file.

Supporting-document forwarding is not connected. Quidity requires at least one bank statement to begin underwriting and expects three months, owners' driver's licenses and a voided business check. The accepted application may remain `pending_info_docs`. Automatic forwarding requires a separate explicit selection/category/month mapping and file-access checks; ordinary existing internal attachments are not sent indiscriminately.

## Verification

`app/tests/test_quidity_submissions.py` uses only synthetic fixtures, in-memory test encryption keys, SQLite copies and mocked HTTP. It covers identifier validation/redaction, encrypted snapshots, rollback before dispatch, concurrent leases, stable retries, definitive corrections, expired-worker recovery and provider error classification. No real applicant or credential is written to tests.

## Transport and vendor security confirmation

The published API requires HTTPS plus the API-key header or Bearer credential. It does not document separate payload encryption, a payload-key exchange or mutual TLS; request written confirmation if Quidity requires any of these for production. QC's encryption keys remain internal and are never sent to Quidity.

Before production security signoff, request Quidity's confirmation of TLS 1.2 or newer, encryption for stored SSNs/documents and backups, key management and access auditing, retention/deletion rules, and any additional production transport requirements. The sandbox documentation says SSNs/DOB are not retained, uploaded documents are checked/discarded, and sandbox records expire after 30 days. Production storage and backup details are not specified by this API document.

Vendor source: https://portal.quidity.fund/api/partner/docs and https://portal.quidity.fund/api/partner/v1/openapi, reviewed December 9, 2026.
