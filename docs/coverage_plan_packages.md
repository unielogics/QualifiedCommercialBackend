# Coverage Plan client packages

Coverage Plan packages are dated client illustrations of a saved financial plan. They explain payment relief, debt payoffs, the proposed financing and changes in earnings and coverage. They do not approve financing or modify the loan, accepted terms, closing record or operating plan.

## Document identity and versions

Each generated version retains its own client-safe financial snapshot, source digest, saved-plan timestamp, PDF bytes and PDF hash. Version numbers belong to one application profile. Generating a newer version never rewrites a previous PDF. Previews, downloads and client shares select a specific version.

Generation requires the source digest and saved-plan timestamp shown by the package workspace. A changed plan or changed financial sources require a refresh and a new generation request. A retry key prevents duplicate versions when a request is retried. Local unsaved edits must be saved explicitly before generating; viewing an existing saved version remains possible.

The bucket copy is a generated output, with `package_readiness:coverage_plan:` provenance. It is excluded from financial source discovery and evidence ingestion, so generating a report cannot cause it to become evidence for its own figures.

## Financial interpretation

- Monthly payment relief compares the regular-payment equivalents before and after the saved plan. The payment bridge identifies retired payments, remaining obligations, new financing and other saved adjustments. Unknown amounts remain unavailable; zero is a valid value.
- A monthly equivalent is not a promise about every payment date. Interest-only phases, repayment phases, payment cadence, additional principal and residual principal at maturity must be considered with the loan terms.
- Annualized payment relief is a run-rate illustration, not cumulative or first-year savings. Existing obligations can mature and loan payments can change during that year.
- DSCR can use a different denominator from regular cash payments because its coverage window includes principal and maturity stress. Regular-payment relief must never be labelled as an equivalent improvement in stress coverage.
- Historical source EBITDA, tax-derived earnings estimates, bank proxies, and illustrative plan earnings remain separately labelled. Refinancing, debt proceeds and debt payoffs do not increase EBITDA by themselves.
- With negative or zero earnings, compare the coverage shortfall and payment relief. A more negative signed DSCR can result from lower payments and does not by itself mean the plan worsened cash flow.
- Incomplete debt schedules, missing earnings, stale source selection, unresolved associations and currency differences must not become zero values or unqualified positive claims. Debt balances and payoff amounts have distinct meanings and dates.

The PDF includes Qualified Commercial branding on every page and identifies its version, generation date, source basis and material limitations. Private staff notes, actor identities, review explanations and unrelated bucket evidence are excluded from the client snapshot.

## Live debt-table comparison

The compact Coverage Plan card and expanded plan use the same live footer. It shows selected monthly payments and stated balances, retained obligations, the regular replacement payment and principal, and the total before and after the plan. All listed obligations count toward actual monthly responsibility, including obligations excluded from the DSCR denominator. Underwriting calculations remain separately labelled.

The saved-plan column applies the last saved selections and loan to the current debt inputs; it is not an immutable historical document. Historical PDF versions remain unchanged. Unapplied calculated principal cannot be presented as the last saved loan, and a provisional service figure cannot establish a complete obligation universe. Selected known figures stay available while current loan pricing is pending; dependent after-plan totals and changes are withheld.

Changing a payoff selection releases the automatically copied retained-payment assumption only while it still exactly matches its recorded source. Recorded terms, deliberate staff assumptions and earnings overrides remain intact. Discarding changes restores the saved plan. A zero loan amount or dangling terms reference does not establish replacement financing.

## Access and delivery

Package routes are scoped to the exact application profile and available only to authorized staff. An identifier from another file cannot authorize reading or sharing its package. Existing saved versions remain fixed when current evidence changes; the interface identifies when they no longer match current inputs.

Client sharing creates a passcode-protected bucket share containing only the selected package PDF. Its `file_delivery_only` flag keeps the delivery separate from a normal bucket collaboration share: shared-channel notes, annotations, AI summaries, AI tasks, uploads, storage metadata and unrelated bucket details are excluded. Generic share edits cannot broaden its selected document or collaboration permissions. The operator reviews the recipient and expiry before creating the link. Creating a link does not send an email or SMS. Existing bucket share administration remains the place to revoke or manage the delivery.

## Operational scope

The operator API uses `/application-profiles/{profile_id}/coverage-plan/packages` under the normal `/api/v1` prefix:

| Method and suffix | Purpose |
| --- | --- |
| `GET /` | List saved versions and current generation preconditions |
| `POST /` | Generate and file an immutable PDF version |
| `GET /{package_id}` | Read the selected saved financial snapshot |
| `GET /{package_id}/pdf?download=true` | Read the exact retained PDF bytes |
| `POST /{package_id}/share` | Create an expiring, passcode-protected selected-file share |

Generation sends `expected_source_digest`, `expected_saved_plan_updated_at` and a UUID `idempotency_key`. A share sends `recipient_name`, optional `recipient_email`, `can_download` and `ttl_days` (1-30, default 7). The server fixes the share's file selection and other permissions; the caller cannot turn it into a general bucket share.

Migration `0307_coverage_plan_packages` follows `0306_funding_opportunities`. This feature needs that schema migration and the matching backend and dashboard release. A local implementation is not a production deployment. Use the repository release workflow to publish and verify both applications after validation.

## Validation

The package suites exercise immutable versions, exact PDF integrity, source changes during rendering and storage, idempotent retries, persistence failures, application-profile ACLs, bucket/file moves, deletions, source ingestion exclusion and document-only sharing. PDF fixtures include accepted partial-period P&L annualization, negative earnings, incomplete balances, mixed currencies, repayment phases, scheduled balloons and long obligation tables. Representative client reports are rendered and visually inspected page by page.

The real-ORM local suite uses SQLite. PostgreSQL upgrade SQL and the migration chain are verified offline; real two-session PostgreSQL lock contention is not exercised locally. Generation takes the profile lock before allocating a version and checks unique constraints on `(profile_id, version)` and `(profile_id, idempotency_key)`.
