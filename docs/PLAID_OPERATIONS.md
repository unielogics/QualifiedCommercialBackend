# Plaid operations

Plaid Assets and Statements have separate evidence paths. Transfers require
separate approval, credentials, client authorization and payment controls.

## Evidence configuration

Use `DEALER_OS_PLAID_ENV=production` and `DEALER_OS_PLAID_PRODUCTS=assets,statements`
to make both products available to funding files. The mobile Playbook starts
with Assets for its forecast. Request PDFs in the funding file when needed.
Keep the production credentials and `PROVIDER_SECRETS_ENCRYPTION_KEY` in
Secrets Manager `qcbackend/prod`.

Registered OAuth returns:

- Team: `https://audit.qualifiedcommercial.com/plaid/oauth`
- Client room: `https://app.qualifiedcommercial.com/plaid/oauth`
- Webhook: `https://api.qualifiedcommercial.com/api/v1/webhooks/plaid`

Combined mode requests Statements at supported institutions. A connection
with existing Assets authorization can keep refreshing Assets while the owner
authorizes Statements through Link update mode. After import, download the bank's
original PDF in the funding file's evidence workspace. Plaid Statements charges
depend on the requested date range when an Item is created or refreshed.

## Audit activity schedules

In Audit, open a business, then Documents and the connected bank. A Super
Admin can save a frequency for each connection. Accounts returned together
by one Plaid Item share that schedule. The default is monthly. Faster choices
are daily, every three or five days, weekly and every two weeks. The client
must opt in to the additional monitoring disclosure in Documents first.
The client's existing PDF permissions remain independent. Saving a frequency
does not resume a paused connection. Check for available accounts, a request
to select an eligible bank account, or a missing grant if a check is blocked.

The scheduler scans due Audit connections every 15 minutes. Each paid Assets
request can include up to 210 days of activity. Review Plaid pricing before
selecting short intervals. A successful check can return fewer months, or
require account selection. Confirm saved evidence and the next check separately.
Bank-issued statement PDFs refresh about every 30 days at supporting banks.
The next request includes any days since the previous successful extraction
within the two-year lookback. An Asset Report PDF is a separate Plaid summary.
In the readiness report, an unknown bank PDF environment means the old archive
lacks a connection reference. It cannot establish production PDF retrieval.

## Report and connection lifecycle

Alembic `0238_plaid_lifecycle_safety` queues existing ingested reports for cleanup.
New ingestion queues cleanup in the same transaction that saves the PDF reference
and normalized evidence. Every five minutes the cleanup job confirms the archived
PDF can be read before calling `/asset_report/remove`. The ingested status and
evidence date are preserved. PDF endpoints serve the retained archive, so
remote deletion does not break downloads or trigger another billed report.

Manual report removal and permission revocation invalidate the local report and
remove the remote report. Temporary failures retain the encrypted report token
and retry automatically. `provider_removed_at` is set only after confirmation;
`provider_removal_error` exposes a blocked cleanup without storing raw responses.
Late webhooks cannot resurrect removed reports or revoked connections.

Local underwriting evidence remains subject to the funding file retention policy.
Revoking a bank does not delete retained signed agreements or underwriting records.
Remote report deletion and local evidence retention are separate operations.

Removed evidence Items whose provider call fails retain their encrypted token
only for cleanup. No refresh may use a removed or revoked Item. Abandoned payment
exchanges expire after 24 hours; expired/replaced payment Items are removed even
while new payment dispatch is disabled. Failed removal preserves the token for
retry. Environment-unknown legacy payment sources require reconnection.

## Transfer activation

Verify the specific use case with Plaid. Approval for earned consulting or
success fees does not establish approval for loan repayments. Review the
one-time form and the entire fixed installment schedule separately. Confirm
the authorization class matches business accounts on both sides (CCD).
Obtain a review of any changes to the proof and schedule before activation.

Complete Plaid's Transfer application and production implementation tasks, confirm
the approved use case, funding account, ledger/reserve requirements and limits,
and obtain legal approval of the existing ACH authorization workflow. Product
activation may require a Plaid contract; an engineering release is not approval.

Configure the explicit `PAYMENTS_PLAID_CLIENT_ID`, `PAYMENTS_PLAID_SECRET`,
`PAYMENTS_PLAID_ENV=production`, webhook and OAuth return. These credentials may
belong to the same approved Plaid app, but are explicit: evidence credentials
never silently grant payment authority. `PAYMENTS_PLAID_RULESET_KEY` optionally
selects an approved custom Signal ruleset; otherwise Plaid's default applies.

Run Sandbox tests for approved/declined/incomplete-risk authorizations, timeout
recovery, user repair, signed webhook rejection, event replay, returns and refunds.
Verify signed proof and debit notices. Then conduct the approved controlled live
test and reconcile its provider events, bank statement and ledger. Keep
`PAYMENTS_ENABLED`, `PAYMENTS_ACH_LEGAL_APPROVED`, `PAYMENT_REFUNDS_ENABLED` and
`PRIVATE_FUNDING_PAYMENTS_ENABLED` false until their respective signoffs pass.

Only an approved authorization with a null rationale code is eligible for automatic
submission. Any incomplete-risk approval stops for review; a retry cannot bypass
the durable authorization policy. Existing provider transfers are still reconciled
even when new payment dispatch is off. Staff with file access can pause or cancel
an existing fixed schedule while creation is disabled. These controls stop
unclaimed local intents and leave payments already submitted to Plaid for
reconciliation.

New business CCD signatures require Plaid-verified checking or savings type and a
masked account number. The signed terms and protected certificate retain those
details together with the authorization version and amount or fixed schedule.
Permission revocation stops unclaimed intents and terminates mandates while
retaining their proof for the required period.

## Release and monitoring

Run `python -m scripts.check_plaid_readiness` in the production container. It
returns configuration checks, Link-token probe results and aggregate lifecycle
counts; it never prints credentials, access tokens, Link tokens or customer IDs.
It creates no Items, reports, authorizations or transfers.

Run the full backend suite with UTF-8 enabled on Windows:
`python -X utf8 -m pytest -q`. Apply the Alembic migration before starting the new
backend. Push a tested backend commit to `origin/main` to use the existing deploy
workflow, then verify `/ready`, the readiness report, cleanup outcomes and archive
downloads. Watch `plaid_cleanup` logs and queued cleanup errors. A successful Link
token probe confirms credential/product/redirect acceptance; a real bank login
and money movement still require the controlled user validation above.

Primary references:

- https://plaid.com/docs/api/products/assets/
- https://plaid.com/docs/statements/
- https://plaid.com/docs/api/products/transfer/initiating-transfers/
- https://plaid.com/docs/transfer/application/
- https://plaid.com/docs/transfer/signal-rules/
