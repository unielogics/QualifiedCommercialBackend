# Canonical closing-fee economics

`ApplicationProfile.deal_budget.rows` is the source for QC closing origination and consulting pricing. Enabled borrower-paid, platform-recipient closing rows support either `fixed` dollars or `percent`; disabled rows, lender fees, reserves and recurring fees are not added to these closing-earnings totals. Itemized fees remain separate rows. No migration is required.

The private `fee_economics` object is additive on staff underwriting, operator rows/results, profile reads, estimated-closing calendar events and `payments.economics`. It contains source (`deal_budget` or `legacy`), budget revision, currency, amount basis, basis amount, pricing loan amount, category totals, total, known subtotal, completeness, safe row summaries and pricing controls. Notes and named recipients are excluded. Profile fee fields and this object are available only to Super Admin/Loan Executive; external cockpit projections also remove the row detail.

`amount_basis` is `accepted_amount`, `proposal_amount` or `unavailable`. Proposal fallback is an explicit per-file illustration. Existing `forecast_earnings`, `forecast_origination_earnings` and the additive `forecast_consulting_earnings` use accepted-amount calculations, without proposal fallback. A fixed fee can be known without a principal amount. Unknown eligible fees make the canonical total null; `known_subtotal` is separate. Zero remains a known value. With no saved budget, legacy forecast behavior remains compatible.

`pricing_loan_amount` is separate from the accepted earnings basis: saved working gross, recorded term amount, a supplied proposal fallback, then accepted amount. Flat-fee cap conversion uses this gross, not an unrelated accepted earnings amount. The server honors only explicitly configured published program caps; it no longer inserts a default 3% MCA ceiling or truncates configured caps at 3%.

## Narrow fee pricing writes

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
