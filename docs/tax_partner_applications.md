# Authorized partner application drafts

This flow reuses an approved firm's client documents without creating a live
client, application profile, bucket or public room until reviewed submission.
It is a selected drag-and-drop upload flow; it does not connect to tax software
or crawl a firm's computer or cloud drive.

## Authorization before transfer

`POST /partner-workspace/application-drafts` records an intended client and
current externally held authority before returning any cloud upload URL.
`tax-migration-evidence-v1` versions the evidence record, not a legally approved
tax-consent template. The source, obtaining time, explicit expiry or recorded
absence of expiry, purposes, recipients, data categories, jurisdiction and
view/upload/prepare/submit scopes are required. Tax information additionally
requires a specific externally held tax-information use/disclosure reference.
The authenticated preparer's attestation is never represented as a client
signature, secure-room acknowledgement or legal certification.

The intended name, email and mobile are fixed for the draft. A correction to
the authorization subject requires a fresh draft. Firm administrators can
resume their firm's drafts; ordinary members see only their own. Standing,
current consent and exact file ownership are rechecked for uploads, processing
and submission. Revocation or expiry closes those paths.

Commission and reciprocal-referral disclosure are separate optional purposes.
They default false. A valid migration does not wait for commission review and
never establishes commission eligibility. Existing client files can record
recipient-specific evidence through `POST /partner-workspace/client-consents`.
QC staff review that exact immutable version, jurisdiction and purpose through
`POST /partner-workspace/client-consents/{id}/review`. Staff cannot add a purpose
missing from the client evidence. Referrals require the exact named recipient
firm. `consent_eligibility(..., lock=True)` supports atomic downstream checks;
firm eligibility remains a separate requirement. No route pays or sends.

## Upload and preparation

The draft API supports list/read, revision-checked field edits, upload-init,
completion, source preview, abandon-upload, queued prefill/status, source review,
submit and cancel. Retried create/upload/submit requests use stable UUID keys.
Upload-init returns `file_id`, `upload_url`, `required_headers` and
`already_received`. Read returns the upload UUID for reselect-and-retry after a
page reload. Unfinished uploads can be abandoned; received files are explicitly
included or excluded at review instead.

Completion seals browser-uploaded bytes into a never-presigned immutable key
under the exact `partner-staging/{company}/{draft}/sealed/{file_id}/` prefix,
validates the actual file and size, and records SHA-256, storage version and
authenticated uploader. A received upload is distinct from completed analysis.
Limits are 100 MiB per upload, 120 staged files, and ZIP limits of 60 actual
entries, 40 MiB per entry and 80 MiB total expanded bytes. Nested/encrypted,
unsupported and unsafe-path entries are skipped and reported. ZIP children
matching hashes already in the draft are not added again. Children retain the full archive entry
path and parent staging identity. The original ZIP never enters the live client
bucket because it can contain excluded or unsupported entries.

Background extraction supplies source-linked suggestions only. It does not
overwrite typed fields, infer funding intent/requested amount, change client
ownership, apply add-backs or grant QC approvals. Suggestions require explicit
field acceptance. Conflicting identities hold source review. Without recorded
tax permission, opaque PDF/image bytes are not sent to external AI; manual
preparation remains available. A non-tax packet additionally requires explicit
`non_tax_confirmed` review of the exact selected sources before promotion. Detected
tax sources lacking permission cannot be applied or submitted.

The durable worker uses a claim lease, source generation and consent version.
Superseded, revoked or cancelled work cannot publish stale suggestions. API
responses acknowledge receipt/queueing promptly; periodic bounded drains recover
work after process restarts. No listing GET runs AI.

Promoted-source canonical file analysis, cached-summary synthesis and chat also
recheck the exact current processing consent, canonical client identity, sealed
version and hash. Commission-only permission is not processing permission.
Consent revocation/expiry cannot be bypassed by a previously cached AI summary.

## Reviewed submission and retention

Submission validates the full canonical client-application requirements plus
the existing scoped partner creation schema. It repeats duplicate/ownership
controls, verifies sealed source bytes and requires current source review.
Only reviewed individual documents are linked to the newly provisioned client
bucket. The same transaction records the actual preparer, source lineage and
immutable submission receipt. It is partner-prepared, not client-signed. No
invitation, email, SMS, credit pull or bank connection is initiated.

Retries return the original receipt. A changed request with the same key
conflicts. Database failures roll back the application, profile and file links.
Canonical immutable versions and QC review remain separate later steps.

Seven days without preparer activity expires an unsubmitted draft. Bounded
cleanup deletes nonpromoted staged objects and clears extracted/working data;
temporary storage failures remain retryable. Cleanup waits until outstanding
15-minute browser PUT URLs can no longer recreate abandoned keys. Submitted
drafts also release private transport archives/original staging keys after the
inactive period; promoted canonical document bytes are retained.
Cleanup deletes actual exact-key S3 versions, not just delete markers. Failed
seal copies remain discoverable under the persisted upload ID's sealed-attempt
prefix and are retried without deleting retained canonical source keys.

The public under-five-minute statement concerns an initial application with an
approved firm, current authority, required information and documents ready.
Underwriting and background analysis continue separately. Local synthetic API
and browser timing are acceptance evidence, not a guarantee for network speed,
large archives, missing answers or legal/client review time.
