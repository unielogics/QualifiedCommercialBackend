# Quidity two-year term-loan integration

The public form is the primary application flow; the underwriting action reuses the current application and its matching uploaded evidence. Runtime configuration controls the target environment and coordinated public rollout.

## Contract and scope

The documented API accepts `two_year_term_loan`, $5,001–$250,000, annual revenue $10,000–$50,000,000, and 1–3 adult owners whose combined ownership is 50–100%. Its full application requires business legal name/EIN/entity/address/contact, a named applicant, revenue/purpose and each owner's SSN, date of birth, home address, ownership, email and phone.

The public scope is `/small-business-loans/fast-working-capital-loan` (including Spanish and comparisons selecting it), using its existing internal-file creation. Jumbo, EZ, secured refinancing and the separate `/programs/quidity-working-capital` request are not automatic Quidity entry points. The guarded underwriting action can explicitly submit another eligible existing internal file to the same vendor product.

Schema: `app/schemas/quidity_submission.py`. `QuidityCapture` stores the internal application: business, contact, loan, up to 25 named owners, and the explicit `sole_twenty_percent_owner` answer. All positive ownership shares must total exactly 100%; the primary owner has no minimum share. The primary SSN/DOB are required, while secondary SSNs/DOBs may be collected separately. No owner is omitted or assigned a fabricated remainder. The public form sends distinct `quidity_consent: true`; the backend owns product, external reference and idempotency keys.

`QuidityApplication` remains the separate vendor contract: 1–3 owners, with SSN/DOB required for every included owner. Captures that the vendor cannot yet receive are saved encrypted as `pending_completion`, with explicit missing-field reasons and zero external attempts. They can be reopened and completed. Internal capture is never described as successful vendor submission. Internal ownership answers and credit estimates are excluded from the outbound vendor body.

## Configuration

Set deployment secrets, never frontend variables or checked-in files:

- `QUIDITY_FLEX_API_KEY`: this two-year Flex product's sandbox `qd_test_…` or production `qd_live_…` credential. `QUIDITY_PARTNER_API_KEY` remains a legacy fallback only when the Flex setting is absent. An explicitly blank or mismatched Flex key takes precedence and fails closed; it never falls back to a different key. Remove the Flex setting entirely to use the legacy fallback.
- `QUIDITY_PARTNER_BASE_URL`: defaults to `https://portal.quidity.fund/api/partner/sandbox/v1`; production is `https://portal.quidity.fund/api/partner/v1`.
- `QUIDITY_PUBLIC_ENABLED`: defaults to `false` to preserve the legacy short public form during rollout. While false, legacy requests create an internal review only and new nested Quidity requests receive an explicit 503 unavailable response. When true, requests selecting Fast Working Capital must include the full nested application and separate authorization.
- Existing `S3_BUCKET`, `BUCKETS_KMS_KEY_ID` and AWS access to the private file-key objects must be configured. There is no weak development encryption fallback for application snapshots.

Only the documented HTTPS host/path combinations are accepted; key prefix must match environment. Rotating credentials within one environment preserves delivery idempotency. Changing environments never redirects an existing saved request; restore its environment to retry. A file with a sandbox submission is deliberately not silently recreated in production.

The legacy key name is deprecated compatibility for this Flex integration only; future products must use their own credentials and must not fall back to it. Canonical Flex configuration wins over a legacy value from any settings source. Normal constructor/environment/dotenv priority is retained within each field. Other providers still ignore empty environment values under the existing settings behavior. This name change does not alter the vendor product `two_year_term_loan`, base URL or public flag, and performs no AWS-secret migration or live activation.

Public Flex submissions can include `quidity_environment: "sandbox" | "live"`, taken from the same compiled mode as the form's submission notice. A live server requires the explicit live marker; a missing or sandbox marker returns a no-store HTTP409 with `detail.code="quidity_environment_mismatch"` before any intake lookup/write or provider queue. Sandbox accepts legacy missing/null markers and sandbox markers, but rejects live markers. Applicants must reload and review the current notice; clients must not repair the marker or replay the request automatically. Other programs are unaffected. This transport precondition is excluded from ordinary application facts and request fingerprints, preserving legacy sandbox receipt compatibility; it never changes the saved provider environment.

Run `alembic upgrade head` to add `0316_quidity_submissions` after `0315_middesk_sandbox` before enabling the integration. The table retains encrypted snapshots and file-linked delivery metadata. Full owners' identifiers must not be copied into intake JSON, Activity payloads or request logs. The safe route class removes rejected input from 422 responses.

Coordinated release order: deploy migration/backend with the public flag false; configure sandbox credentials and file encryption; deploy the updated public form and enable the public flag together; verify the dual receipt in sandbox; switch to production only with production credentials and an explicitly chosen production rollout. Deploying the old short form against a true flag will reject it because the required owner/application data are absent. The guarded manual action is independent of the public rollout flag and checks provider/encryption configuration.

## Use of funds

The public UltraFlex Term Loan form sends the applicant's selections as the optional top-level `use_of_funds` array. It uses Quidity's existing purpose values. The applicant's primary selection must be in the array and is the single `quidity_application.loan.purpose` sent to Quidity. The full array and primary selection are retained in the internal loan application facts. Older requests can still send the single purpose without the array.

## Business details from EIN

The UltraFlex Term Loan form can use [Middesk Smart Populate](https://docs.middesk.com/accelerate-onboarding/smart-populate) for an applicant-initiated lookup. The applicant confirms or edits the business details before application submission. The server sends the EIN alone and returns only supported business fields. A formation date is informational and the applicant supplies their actual business start date. Manual entry is available if the lookup is unavailable or returns no match.

Confirm Smart Populate access, pricing and expected request volume with Middesk before activating. Add `MIDDESK_PREFILL_API_KEY` to the backend's `qcbackend/prod` secret using the production key with Smart Populate access. Set `MIDDESK_PREFILL_ENABLED=true` in the same secret and deploy or restart the backend through the normal release process. The public form checks backend availability before showing the lookup. It uses the existing public Quidity form flag and requires no new frontend environment variable.

The public lookup has per-client and shared rate limits. Set `MIDDESK_PREFILL_DAILY_LIMIT` to match the approved lookup volume. It defaults to 250 attempts in a rolling day per backend process and resets on restart.

The lookup sends no contact or owner details, records no application, and places no Verify order. The existing consent and Quidity submission flow applies only when the applicant submits the reviewed form.

## Underwriting action

`GET /api/v1/application-profiles/{profile_id}/quidity` requires a super admin or underwriter plus the existing file-access guard. It returns configuration, delivery summary, current draft, capture/vendor missing-field paths, per-field provenance and conflicts. Current canonical amount, owner shares and business edits precede older encrypted captures. It reuses the existing guarded business-EIN read convention, so a trusted EIN is populated rather than requested twice. A conflicting or explicitly cleared current EIN is not replaced by an old snapshot.

New public captures also save the company address and phone in the normal business profile, all named owners and percentages in Step 1, and the declared EIN as a typed `application_form` business-EIN fact. Normal file reads reuse those answers; explicit staff EIN overrides and clears retain precedence. Owners' newly collected SSNs, dates of birth and home addresses remain only in the encrypted capture.

An unattempted manual capture waiting for completion retains its explicit drawer edits and added owners against an encrypted canonical baseline. Later canonical field edits take precedence, and canonical owner membership changes invalidate that captured owner-list override. This working draft never changes the file's requested funding amount or credit-locked canonical owner records; attempted vendor delivery bodies remain immutable.

Owner SSNs are never returned. The view supplies only masked last four digits and short-lived, profile/environment/person/source-bound opaque `ssn_ref` values. Manual submission resolves those references server-side against the current exact source; expired, cross-owner, cross-file or changed-source references are refused. Current completed uploaded analyses must match exact current source bytes/version and permitted file ownership. Contract SSN reuse additionally requires the business/EIN, named owner and an independent matching shareholder last-four source. Conflicting sources are surfaced without selecting a value. Clearly marked synthetic sandbox deliveries and cross-environment snapshots are excluded from genuine application prefill.

`POST` to the same path accepts `{ "application": { "business": {}, "contact": {}, "loan": {}, "owners": [] }, "consent": true }` for a new or explicitly correctable application, or `{}` to retry the saved immutable request. The response has the same shape as GET. Only a definitive vendor validation rejection unlocks correction (`can_correct`); timeout retries preserve the same payload/key (`can_retry`). Backend-generated product/reference fields cannot be supplied by the caller.

## Delivery guarantees and status

`enqueue` is transaction-aware and never commits or calls Quidity. Its caller must create the internal application and delivery row in the same transaction, commit, then invoke `dispatch`; periodic `drain_pending` recovers queued work and expired leases after restarts. Snapshots use AES-GCM with a per-file key held outside PostgreSQL in private SSE-KMS storage. Payloads are decrypted only for authorized file/environment-scoped prefill or delivery. Full SSNs stay server-side; the private view exposes only their masked last four and opaque references. Trusted business EINs are reused through the existing guarded read convention.

For the new public form, SSNs, owner dates of birth and home addresses remain exclusively in that encrypted snapshot. Canonical owner rows receive only names, contact details and ownership percentages; DOB/address are not duplicated into ordinary owner columns. The protected Quidity drawer can display DOB/address after decrypting the snapshot for an authorized underwriter. This change does not alter the platform's existing storage architecture for identifiers previously collected through other workflows.

Each saved request has a stable canonical payload, UUID idempotency key and `QC-<profile UUID>` external reference. Network failures, 429, temporary server errors and `request_in_progress` retry the exact request. Concurrent sends use a database row lease and claim token; lost responses are replayed with the same provider key. Eight automatic attempts lead to `needs_attention` rather than endless retries. Validation rejection can be explicitly corrected with a new key only when no remote reference was accepted; ambiguous timeouts never permit payload changes. Duplicate conflicts require reconciliation rather than creating a new file.

States: `pending_completion`, `queued`, `sending`, `submitted`, `retry_pending`, `needs_attention`. `submitted` means Quidity accepted the application, not that credit was approved or underwriting began. Keep the vendor reference, environment, request ID, provider status and missing/recommended document categories attached to the internal file. Already attempted delivery payloads remain frozen for safe retries; deriving a fresh view never rewrites a saved vendor request.

Business and home address entry can use the existing `/api/v1/public/address/autocomplete` and `/resolve` proxy, or the authenticated property-intelligence address endpoints. No new provider or browser-exposed credential is required.

## Supporting documents and editable statement selection

An accepted application and its document delivery are separate. Supporting documents are uploaded to the existing provider reference; sending documents never creates another application or changes the accepted business, owner, loan or amount snapshot. An internal amount above the provider limit does not prevent sending documents to an already accepted, authorized sandbox application.

The private state includes a `documents` manifest. Each row identifies an owned, current source version, its recognized category, statement month, masked account last four, eligibility/review issues, selected state and any delivery receipt. The internal file/month coverage and the number of documents confirmed by Quidity have separate timestamps and counts. A missing provider snapshot means the received count is unknown, not zero.

Default selection uses the latest three available completed statement months for each recognized bank account, newest first. It does not invent absent months or treat old available months as the latest calendar months: coverage separately reports missing expected months. Exact duplicate bytes are represented once for delivery. Unknown accounts/months, multi-month packets, known partial months and unsupported formats require review rather than guessed metadata. Explicit manual choices, including an empty selection, survive refresh and later uploads.

Only accepted evidence for the exact current source can be exported. Business documents require a business identity match and consistent known EIN; an association accepted for internal financial analysis is not a legal alias or permission to export another business's records. A driver's license requires an actual supported license subtype and a unique current owner match. Generic `identity` classification and a credit-authorization certificate do not establish a driver's license. The server also checks the current business identity against the immutable accepted application before forwarding.

Authenticated staff endpoints under `/api/v1/application-profiles/{profile_id}`:

- `PUT /quidity/documents/selection`: `{ "expected_revision": 1, "items": [{ "item_id": "<opaque manifest item>", "document_type": "bank_statement", "statement_month": "2026-09" }] }`. An empty `items` array is a deliberate empty selection. A changed inventory or selection revision returns 409 rather than silently choosing different documents.
- `POST /quidity/documents/send`: `{ "expected_revision": 2 }`. Commits selected transfers and returns queued state promptly. The durable worker sends them; it does not keep an HTTP request open for an entire batch.
- `POST /quidity/refresh` (also `/quidity/documents/reconcile`): reads the saved provider reference, updates the confirmed status/documents/readiness snapshot and reconciles uncertain receipts. `GET /quidity` reads the local state; it does not contact the provider.

Responses use the existing private application-state shape, including the document manifest. All routes retain file access, staff role and no-store checks. Source previews use the existing authenticated evidence route. Storage keys, full bank account numbers, file bytes and provider credentials are not exposed in the manifest.

Every queued transfer binds the application, current source bytes/version, recognized month/type and an opaque stable upload filename. The worker rechecks eligibility and its lease after reading storage, verifies the exact bytes/hash/format/size, and posts to Quidity's multipart document endpoint. A unique per-application content-hash ledger prevents duplicate sends. Received, queued, sending and uncertain transfers cannot be deselected as though they had been withdrawn from Quidity; receipts remain visible when a source is later replaced or removed.

Quidity documents idempotency for application creation, but not for separate document uploads. Definitive pre-send failures may be retried; a timeout, disconnection, ambiguous server response or expired sending lease becomes `uncertain`. Such a transfer is not automatically posted again. Refresh can confirm it only against an exact matching provider receipt; an absent or incomplete receipt remains unconfirmed. Provider refresh failure preserves the last confirmed snapshot with its timestamp and an error indicator.

The verified sandbox upload response can replace a monthly PDF bank statement's opaque filename with the exact display label `Bank Statement September 2026.pdf` for `statement_month=2026-09`. A direct successful upload accepts the original filename or this exact month-derived label only after validating the document type, actual byte size, saved application identity/environment and any returned statement month. The actual provider receipt filename is retained unchanged. This is not a general filename-normalization rule for other document types or formats.

The provider's GET list can contain identical month labels for different accounts and omit type, byte size and statement month. Those labels, list order, category or total count do not establish individual source receipts. Existing uncertain transfers are not relabeled or resent merely because the list count increased; per-file uncertainty remains visible alongside the confirmed provider document count.

Migration `0320_quidity_send_batches` follows `0319_middesk_sandbox_monitoring` and adds append-only document send authorizations. A nonempty new queue action freezes its selected source IDs, content versions, names, document types, months and masked account tails with the actor, source, selection revision, authorization time and queue time. An explicit staff requeue of a definitively failed transfer may record a new authorization; automatic retries, empty selections and locked-only duplicate actions do not create batches. No update route or historical backfill exists.

The document DTO exposes these batches, all transfer summaries and older ungrouped transfers. `first_queued_at` comes from the existing transfer creation time; `last_queued_at` comes only from recorded batches. Receipt times are distinct from queue/authorization times. A batch item's `receipt_confirmed` is true only when its frozen source still matches the ledger and the current transfer has a validated receipt. Rebinding a definitively failed transfer to another file/version/type/month/account cannot make its earlier batch green. Historical transfers without a batch stay ungrouped, and uncertain receipts stay unconfirmed.

Staff GET state includes `submitted_application` for an accepted reference. It is an allowlisted vendor projection of the encrypted outbound snapshot with the actual `submitted_at` (null for unknown legacy dates), masked EIN/SSNs and owner DOB/home-address inclusion flags. Raw identity, internal baselines and opaque identity references are excluded. `different_fields` compares confirmed submitted values with known current canonical file values; it describes factual differences, not edit history or an update sent to Quidity. Unknown/conflicting comparisons are explicitly unavailable or need review. Staff continue to edit canonical contact, ownership, EIN and funding through the existing guarded editors. Those edits do not mutate or recreate an accepted provider application; no provider update endpoint is documented.

New submissions can bind the files present when authorized, and a pre-saved manual/empty selection takes precedence. Historical accepted applications are not scanned and auto-sent during rollout. The current public working-capital form creates the application from JSON without uploading PDFs; documents added later in the portal become available in the staff picker for explicit selection/send. A completed initial batch is not silently expanded with later uploads.

Quidity's current checklist expects recent business statements, owners' driver's licenses and a voided business check. Its published readiness examples do not establish that three distinct months or all owners' licenses have been validated; month coverage and subtype checks remain explicit locally. Sandbox uploads validate and discard document bytes, retaining metadata without dispatching to underwriting. Sandbox UI must not promise that a human underwriting team received the PDFs.

## Header status and safe delivery observations

Migration `0321_quidity_delivery_events` adds append-only attempt observations. Started events commit before create/upload requests or an explicit status refresh. Finished events retain the actual observed HTTP status and safe request ID, operation, environment, reference, attempt times, fixed validation reason and allowlisted receipt metadata. A response rejected by receipt validation retains its observed 200/201 without being recorded as a confirmed receipt. Successful upload receipt, provider snapshot and terminal event commit together; failures, retry decisions and uncertainty commit with their diagnostic event. Expired upload leases record an unknown outcome with no invented HTTP status. A late superseded response is diagnostic only and cannot overwrite a newer claim or receipt.

There is no historical HTTP backfill. Older transfer attempts and request IDs do not prove an HTTP code. Existing uncertain transfers remain uncertain; aggregate provider document counts cannot establish which individual account statement was received. Raw provider bodies, error text, credentials, SSNs, bytes, source URLs and arbitrary filenames are excluded from events. Monthly bank-statement display names and opaque QC upload names are allowed; other names are represented only by a fingerprint when supplied by the adapter.

`GET /api/v1/application-profiles/{profile_id}/quidity/status` returns a lightweight `status_summary` without decrypting the application, discovering source files or contacting Quidity. The ordinary full-state response includes the same summary. It separates application acknowledgment/time, the stored provider-listed document count and latest listed receipt time, confirmed historical per-upload receipts, pending/unconfirmed/failed transfer counts, provider refresh times/error, last recorded queue time and last new attempt time. These counts describe delivery history, not current document coverage or credit readiness. For example, six provider-listed documents alongside six uncertain transfers means “6 received · matching pending”; it does not make six individual source receipts confirmed.

`GET /api/v1/application-profiles/{profile_id}/quidity/delivery-log?limit=50&cursor=...` returns safe events and an opaque next cursor (maximum 100 per page). Full state includes the latest 20 events. Both endpoints enforce the existing staff role/file-access checks and `Cache-Control: no-store`. Reading the badge/log creates no attempt event. A deliberate `/quidity/refresh` records `get_application`/`checked` for a validated HTTP200 status read, distinct from create/upload acknowledgment. New upload HTTP200 and HTTP201 responses require `success:true` and the same strict application identity and receipt validation; HTTP status alone never proves delivery.

Deploy the migration before serving the new endpoints or worker hooks. Old files have no invented log history and show unknown dates/codes where no observation was recorded.

## Verification

`app/tests/test_quidity_submissions.py` uses only synthetic fixtures, in-memory test encryption keys, SQLite copies and mocked HTTP. It covers identifier validation/redaction, encrypted snapshots, rollback before dispatch, concurrent leases, stable retries, definitive corrections, expired-worker recovery and provider error classification. No real applicant or credential is written to tests.

`app/tests/test_quidity_documents.py` covers source eligibility, statement month/account recognition, latest-month defaults, editable and empty selections, stale revisions, content deduplication, current-source and lease checks, transfer recovery, and provider receipt reconciliation. `app/tests/test_quidity_client_documents.py` covers the authenticated GET/multipart contract, strict receipt validation, safe metadata, and ambiguous versus safely retryable failures. These tests use synthetic files and mocked storage/provider responses.

`app/tests/test_quidity_delivery.py` covers actual HTTP200/201 observation persistence, rejected receipts, atomic receipt/event writes and rollback, exactly one terminal upload event, stale claims, expired leases, legacy aggregate counts without fabricated history, DB-only badge reads, safe pagination and role/file access.

## Transport and vendor security confirmation

The published API requires HTTPS plus the API-key header or Bearer credential. It does not document separate payload encryption, a payload-key exchange or mutual TLS; request written confirmation if Quidity requires any of these for production. QC's encryption keys remain internal and are never sent to Quidity.

Before production security signoff, request Quidity's confirmation of TLS 1.2 or newer, encryption for stored SSNs/documents and backups, key management and access auditing, retention/deletion rules, and any additional production transport requirements. The sandbox documentation says SSNs/DOB are not retained, uploaded documents are checked/discarded, and sandbox records expire after 30 days. Production storage and backup details are not specified by this API document.

Vendor source: https://portal.quidity.fund/api/partner/docs and https://portal.quidity.fund/api/partner/v1/openapi, reviewed December 10, 2026.
