# Loan servicing portal

Customers enter **Loans** from the dashboard or Audit with their existing login. Staff grant the Loans capability and specific closed facilities under **Settings → People & access**. Every portal request checks the active user, the capability, the facility assignment and current ownership. Read access to an application or a shared business folder alone does not grant servicing access.

## Release sequence

1. Apply migrations through `0350_loan_wire_reports` on top of the existing `0347_field_desk_handoffs` schema. Use a test database with the extensions required by the full application for a fresh installation. The three revisions add account and facility grants, payment records and holds, then review evidence and communications. Keep `LOAN_PORTAL_ENABLED=false`.
2. Deploy the backend and update all payment workers before accepting any reports. Check the existing authorization and worker settings. This feature does not activate Plaid or authorize a debit. Existing workers must check active holds at both scheduling and dispatch.
3. Deploy QCDashboard and QC-Audit. Verify the configured `LOAN_PORTAL_SUPPORT_EMAIL` and `LOAN_PORTAL_SUPPORT_PHONE`. Confirm that the upload path accepts multipart bodies with a 10 MiB file plus form overhead. Customer proof is required. The optional staff PDF has the same size limit and stays private.
4. In the staff loan view, open **Wire reports**. Record the signed agreement reference, partial-payment component order, arrears treatment and the principal recalculation method. Saving a new version affects future allocations. Recheck these settings after changing the underlying terms. A policy applies to new manual and ACH receipts on that loan as well as wires.
5. Enable the portal setting for the pilot environment and explicitly grant selected accounts only. Confirm that Loans-only accounts cannot use Funding or Audit and existing combinations retain their navigation. Check access with a real authorized pilot account and a second unassigned facility before expanding access.

## Review a wire

**Pay now** reports an already sent transfer. The portal accepts a PDF, JPEG, PNG or WebP. The original bytes and SHA-256 digest are stored on the private report. The same transaction creates any installment holds. File selection alone never changes the balance.

Use **Loans → Wire reports** to find the oldest unresolved transfers. Open the customer's proof and check the bank record independently. Review the actual date, amount and bank transaction ID before posting. The note is customer-visible. Requesting information keeps the review open. Non-receipt or a duplicate closes only the corresponding report. A debit that has already reached provider submission needs reconciliation.

A confirmed payment receives one cash entry. Staff can add a PDF without posting again. If the signed rule is missing, terms are unclear or funds exceed the eligible obligations, the payment can have an unapplied balance. Keep the affected holds, reconcile the exception, and apply only the remainder. A reversal records a reason and preserves historical evidence. Recheck authorization before collecting any changed amount or date.

Customer receipts, payment history and statement activity come from the servicing ledger. Statement balances carry the current as-of date. Support messages are scoped to the customer and facility. Check the staff inbox for unassigned conversations. Reminder preferences limit existing deliveries to matching account contacts and never supply new SMS consent.

## Monitoring and rollback

Check open reports by age, unresolved holds and unapplied balances during a pilot. These read-only checks avoid exposing uploaded files or message content.

```sql
SELECT status, count(*) AS reports, min(submitted_at) AS oldest
FROM loan_wire_reports
WHERE status IN ('pending', 'needs_info', 'unapplied')
GROUP BY status;

SELECT count(*) AS open_holds, min(created_at) AS oldest
FROM servicing_debit_holds WHERE status = 'active';

SELECT source_kind, count(*) AS payments, sum(unapplied_cents) AS cents
FROM loan_portal_payments
WHERE unapplied_cents > 0 AND reversed_at IS NULL
GROUP BY source_kind;
```

Check reminder delivery failures in the servicing communications view. Investigate rejected duplicate attempts and stale reviews before retrying. If rollout needs to stop, turn off `LOAN_PORTAL_ENABLED` and stop granting access. Keep the migrated schema, hold-aware workers and staff review tools running until every open case is resolved. Do not delete proof, restart missed debits or downgrade to workers that ignore holds.

## Local verification

Run the portal API, authorization and allocation tests with `python -m pytest app/tests/test_loan_portal_api.py app/tests/test_loan_portal_access.py app/tests/test_loan_portal_allocation.py`. The optional `test_loan_portal_postgres.py` uses `LOAN_PORTAL_TEST_PORT` and a disposable localhost PostgreSQL instance with test user `qc_test`. It creates a random schema, constructs the needed predecessor columns and verifies the three real migrations and concurrent posting. It removes only its own schema.

In the dashboard run `pnpm typecheck` and the Playwright suites `loan-portal.spec.ts`, `client-workspaces.spec.ts`, `people-access.spec.ts` and `loan-servicing-cockpit.spec.ts`. In Audit run the workspace tests and TypeScript checks. Browser fixtures use synthetic API responses. They cannot verify provider delivery or a production rollout.
