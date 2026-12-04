# Canonical closing-fee economics

`ApplicationProfile.deal_budget.rows` is the source for QC closing origination and consulting pricing. Enabled borrower-paid, platform-recipient closing rows support either `fixed` dollars or `percent`; disabled rows, lender fees, reserves and recurring fees are not added to these closing-earnings totals. Itemized fees remain separate rows. No migration is required.

The private `fee_economics` object is additive on staff underwriting, operator rows/results, profile reads, estimated-closing calendar events and `payments.economics`. It contains source (`deal_budget` or `legacy`), budget revision, currency, amount basis, basis amount, pricing loan amount, category totals, total, known subtotal, completeness, safe row summaries and pricing controls. Notes and named recipients are excluded. Profile fee fields and this object are available only to Super Admin/Loan Executive; external cockpit projections also remove the row detail.

`amount_basis` is `accepted_amount`, `proposal_amount`, `requested_amount` or `unavailable`. A saved proposal takes precedence over the current file request. Proposal/request fallback is an explicit per-file illustration. Existing `forecast_earnings`, `forecast_origination_earnings` and the additive `forecast_consulting_earnings` use accepted-amount calculations, without proposal/request fallback. A fixed fee can be known without a principal amount. Unknown eligible fees make the canonical total null; `known_subtotal` is separate. Zero remains a known value. With no saved budget, legacy forecast behavior remains compatible.

`pricing_loan_amount` is separate from the accepted earnings basis: saved working gross, recorded term amount, a supplied proposal fallback, then accepted amount. Flat-fee cap conversion uses this gross, not an unrelated accepted earnings amount. The server honors only explicitly configured published program caps; it no longer inserts a default 3% MCA ceiling or truncates configured caps at 3%.

## Narrow fee pricing writes

`GET /application-profiles/{id}/fee-pricing` returns `{fee_economics, default_origination_percent, default_program_key, qc_fee_cap_percent}` for authorized Super Admin/Loan Executive staff. `PATCH` at the same path accepts `FeePricingPatch` directly (`expected_budget_revision`, optional `origination`/`consulting`). This route changes working fees only: no accepted amount, funding, closing date, lifecycle, or issued document is written. It remains available after terms are issued/accepted. Pricing controls expose `origin` and `source_ref` for default versus authored choices.

New profiles start with 4% QC origination. The internal `private_funding` program and current client terms explicitly classified `private_fund`, `private_capital`, or `family_office` suggest 6.5%; a real configured product cap still applies. A generic uncapped program's 4% default does not replace a private funding source's 6.5% default. The exact current term program is used when no active program selection exists; explicit selections override that term/category fallback. No duration-wide or generic MCA fee ceiling is inferred. `private_funding` is omitted from both public catalogs and its commercial terms are suppressed by the public schema. Its selection does not establish eligibility or publish criteria.

Automatic working defaults have `origin=program_default` and `source_ref=qc_fee_default:v1:<program-or-general>`. Explicit fee edits and edits to an automatic cost row become manual choices; changing programs refreshes only an untouched automatic default. Existing authored flat/percentage fees, zeroes, disabled rows and explicitly saved empty budgets are preserved. Historical/current-file backfill is a separate reviewed operation; GETs never perform it. Profile-less list rows receive a labelled 4% requested-amount preview without creating a profile. First explicit edit resolves the profile, reads its current revision, then saves pricing.

Program selection supports optional `expected_selection_signature`; readiness returns `selection_signature`. The selected rows and profile are checked under the existing bucket-before-profile lock order. A stale selection returns 409 before a change. Program-driven automatic fee changes are included in the staff audit.

Target-net fee changes requiring a different working principal return 409 with `code=fee_pricing_requires_atomic_principal` and `action=open_deal_budget`. The action opens Closing costs and its existing **Save budget and loan** transaction. A later funder-type edit may suggest a different default; applying that default remains an explicit pricing choice, rather than a hidden repricing of saved terms.

The existing underwriting PATCH and operator-file economics PATCH accept:

```json
{
  "fee_pricing": {
    "expected_budget_revision": 4,
    "origination": {"row_id": "exact-row-uuid", "method": "fixed", "value": 6500},
    "consulting": {"method": "percent", "value": 1}
  }
}
```

`row_id` is optional for a new category. Each category may edit its one enabled eligible row or create a row when none exists. Multiple rows require the full itemized budget editor. Conditional applicability and percentage bases other than loan amount are read-only in this simplified editor. Unrelated and disabled rows remain intact. Existing row IDs are preserved. Null means unconfirmed pricing; it does not mean zero. Fixed fees support cents and rates support four decimal places. New pricing and legacy fee aliases cannot be submitted together.

The profile lock and expected revision protect the whole update. A stale revision or row returns 409. Accepted amount and term amount supplied in the same request are considered for the resulting cap basis. Target-net or financed-cost changes that require a different principal must use the existing atomic budget-and-loan save, rather than silently changing principal here. Saves are audited and invalidate cost confirmation; they do not rewrite issued terms.

Legacy point and fixed-consulting aliases remain compatible projections of their original row methods. Flat origination is never disguised as points, and percentage consulting is never written into a fixed-fee setting.

## Payment authority

Future fee drafts use canonical accepted-basis amounts. Incomplete selected pricing cannot prepare an allocation, obligation or agreement. `payments.economics.source_stamp` binds canonical row values, methods, budget revision and amount basis. New allocation hashes bind this stamp; new fee-agreement and obligation snapshots retain it. Changed pricing makes those records stale and requires explicit replacement. Existing issued snapshots, fee lines, receipts and transfers are never rewritten. Older unbound snapshots retain their existing amount checks, and their exact signed agreement wording is reproduced unchanged.
