# Financial reporting review

## Which number answers which question?

Both read paths require an active funding operator with the super admin or loan executive role. Responses are private and uncached. Neither path creates or updates a file, payment, funding confirmation, account, ad or lead. No database migration or new service is required.

| Question | Source | Conditions |
| --- | --- | --- |
| How much was actually funded? | Current `ActualFundingConfirmation` per application profile | Positive amount, confirmed by refresh time, effective funding date through the New York business day. Superseded versions excluded. The principal ledger uses QC's USD denomination. |
| What does the pipeline project? | Existing `pipeline_earnings` from active and approved files | Show coverage, unknowns and excluded currencies. Never count projections as a receipt. |
| How much can QC collect? | Current USD `FeeObligation` | Gross less waivers and deferrals. Components and allocations must reconcile. Cancelled and superseded records are excluded from open balances. |
| Which fees have been earned? | Current signed obligation lines, matching agreements and milestones | Success fees require confirmed funding. Consulting requires explicit earning evidence. Withhold an unresolved amount. This operational indicator does not establish accounting recognition or tax treatment. |
| How much is paid and still due? | Available fee transfers net of completed refunds, plus bank-direct and external manual receipts | Deduplicate by obligation before aggregation. Remain within channel allocations. Outstanding equals collectible less net receipts. Lifecycle badges can predate a refund. Partner payouts, loan servicing and lender principal are excluded. |
| When did money post? | Recorded posting dates across all versions, including retired obligations | Use the ACH availability timestamp, direct or manual receipt date, completed refund timestamp and later ACH return date. Convert UTC instants to New York before bucketing. Missing dates or conflicting evidence withhold the calendar series. |
| What came from a paid cohort? | Original QC cohort and current evidence for its confirmed funded files only | Require one assigned profile, complete USD evidence, matching paid spend and publishable groups. This is cumulative and can change as files mature. Do not add it to calendar cash. |

`GET /api/v1/reports/financials` serves the firm totals and 12-month funding and fee cash series. A dash for an empty posting period differs from a measured net of zero. Excluded currencies or unreconciled items are flagged. No obligation means unknown fees. The existing role-scoped loan register and its dates remain separate.

`GET /api/v1/admin/ai-underwriter-leads/acquisition?financials=true` adds spend coverage and the financial series. The existing product, source, date and grain arguments still apply. Without the flag the previous wire format remains compatible. No profile IDs, individual payments, names or application details leave the financial joins. Keep the existing minimum of five and supplementary suppression in place. The revenue tab tracks confirmed funded principal, earned fees, net fees collected and collected fees divided by reviewed positive spend. Missing evidence, mixed paid and nonpaid outcomes, and hidden denominators cannot produce a return. CPC uses publisher clicks. Cost per start, submission and funding use their corresponding first-party denominators. The system has no independent qualification or billable-lead event for a qualified CPL.

UltraFlex counts staged files on their start dates. Offer visits follow landing dates and can include legacy receipts. Those cohorts overlap. Playbook uses signup date. EZ Term uses verified saves and has no verified paid mapping. Always inspect one product at a time. Never allocate a creative subtotal down to an ad. Counts and dollars can change independently when a late confirmation posts.

## First delivery import

Use the [aggregate import contract and CLI](ACQUISITION_SPEND.md) before activating any data. The immediate path is an authorized daily Google Ads and Meta Ads Manager reporting export. The source of this deployment is a privately mounted file. It has no live publisher sync.

1. Select the authorized QC ad account, the finished New York reporting dates and prior comparison period. Confirm USD and the reporting clock. For example, December 1–27 compares to November 4–30. Request daily cost, publisher clicks, impressions and the exact campaign, group and ad identifiers supported by that publisher. Separate Search and Performance Max. Split Facebook and Instagram only with platform evidence.
2. Reconcile the serving destination and approved static tags using QC's campaign map. Retain platform rollups outside the import as controls. Check day, platform and campaign totals against native reports, including campaigns with spend and no starts. A wholly omitted placement with no QC traffic cannot be detected by the reader. Never infer a paid click from a QC tag.
3. Validate with `python -m scripts.check_acquisition_spend /private/reviewed.csv --from 2026-11-04 --through 2026-12-27`. Require complete dates and matching controls before a separately authorized configuration rollout. Use only the approved fields. No click IDs, URLs, account credentials or application information belong in the file.
4. Configure `ACQUISITION_SPEND_CSV` only after release review. Use a private, read-only regular file. Check the export times under Data coverage. Choose Through yesterday or the exact covered dates. Confirm daily amounts in the aggregate trend table. An invalid new file cannot fall back silently to old offer spend. The old offer file, if used alone, has no export time and supplies only its own limited spend coverage.

## Optional automated reporting later

The following are prerequisites for a future reviewed adapter. Granting permissions by itself will not start a sync.

- **Google Ads.** Use a dedicated reporting identity with [read-only customer access](https://support.google.com/google-ads/answer/9978556?hl=en). Verify the effective [Google Ads account role and manager hierarchy](https://developers.google.com/google-ads/api/docs/oauth/access-model). Confirm the Google Cloud project has [production API access](https://developers.google.com/google-ads/api/docs/api-policy/developer-token) to the correct account. The [Google Ads OAuth scope](https://developers.google.com/google-ads/api/rest/auth) is `https://www.googleapis.com/auth/adwords`. The account role limits write access. QC's existing email and calendar authorization does not supply this permission. Use only reporting queries, dates, approved IDs, clicks, impressions and cost in micros. Reconcile currency and cent rounding against native totals before admitting any export.
- **Meta.** Use an authorized reporting identity with access to the correct ad account and an approved app with [Insights read permission](https://developers.facebook.com/docs/marketing-api/insights/) `ads_read`. Verify access to the business asset and the app's required access level. Request daily Insights with campaign, ad set and ad IDs, spend, clicks and impressions, plus publisher platform if supported. Keep pooled and platform-specific reports separate. Do not request campaign management or conversion upload access.
- **Both.** Keep secrets in approved private secret storage. Confirm dates, currency, account scope, completeness, pagination and exact ID strings. Match an independent closed-period export before enabling any job. Keep all QC data inside QC. No marketing tags, external event feeds, personal data, billing changes or new spend are part of this correction.

## Deployment and rollback after approval

Review and release the backend first. Check service health, unauthenticated denials, manager permissions, one organization-level comparison with the authorized ledger and the old acquisition contract. Release the dashboard next. Check both staff routes, desktop and mobile, including no-data and hidden-group states. Activate a reviewed delivery snapshot separately. If delivery fails, restore the previous verified snapshot or clear the new setting. If code rollback is needed, revert the dashboard before the backend. No financial records need reversal.
