# Acquisition reporting

Open Reporting → Ads with active funding access as a loan executive or super admin. The read-only staff endpoint is `GET /api/v1/admin/ai-underwriter-leads/acquisition`. Responses are private and marked no-store. They contain aggregate counts and allowlisted campaign information. No third-party calls, record writes or new tracking are involved.

## Reading a chart

- Choose one product per request. `source=all` includes the available sources for that product. Source labels come from the original attribution or recorded provenance. A tag alone cannot verify a paid click. Google Search and Google Performance Max are separate. Facebook and Instagram require placement evidence. Meta can also represent pooled or ambiguous placement. Missing provenance stays unknown.
- `date_from` and `date_to` are inclusive New York dates. A window can span up to 366 days. `compare=true` selects the immediately preceding window of equal length in calendar days. The last interval in each window can be partial. The current day may still be in progress. Later milestones stay with the original cohort and earlier files have had more time to progress.
- A window of 1–31 days uses daily points, 32–120 uses seven-day points and 121–366 uses 28-day points. `grain=week` is available for 7–120 days. Each series starts on its own first day. Weeks and four-week periods are relative to that date.
- Totals, time intervals, source rows, campaigns and ads describe the same cohort from different perspectives. Never sum those tables together. A campaign row is one source, approved campaign and creative. An ad row additionally includes the recorded campaign, ad set or group, and ad identifiers where available. Identifiers are strings. Files without valid identifiers still count in their parent groups.
- A zero is measured. A null is unavailable or protected. Protected fields are listed in `hidden`. QC omits groups with fewer than five records, suppresses small positive counts and protects their complements. It also suppresses additional values to prevent simple subtraction from totals, including dependent cost ratios. `groups_hidden` signals withheld rows. Widening the date range can improve coverage.

## Product boundaries

| Product | Starting population | Later milestones |
| --- | --- | --- |
| `ultraflex` | Each retained staged file on its original creation date | Verified contact channel, active Plaid connection or bank evidence, owner ID uploads, receipt, documented staff review and confirmed funding. See the application funnel for detailed first gaps. |
| `ez_term` | Each verified worksheet on first save | Receipt, staff review and confirmed funding. Unsaved visits are excluded and acquisition remains unknown. |
| `playbook` | Each original Playbook file, including untagged signups | Type change, client application receipt after conversion, confirmed funding. A signup is distinct from a loan start. |
| `offer` | Each recorded UltraFlex offer landing | At most one Apply Now click per visit. A visit can link to several files. Each matched file counts once. A legacy receipt is the earliest provable start. |

Funding requires a current, positive confirmation on the original file's profile. An uploaded ID is evidence of receipt. No independent qualification marker or native paid impression and click feed is available in this contract. Bank prequalification does not establish qualification.

## Costs

Only the offer product uses the existing [reviewed daily spend snapshot](ULTRAFLEX_OFFER.md#spend-input). The operator supplies daily USD amounts for the exact New York dates, destination, platform, campaign and creative. Include explicit zero days. The importer checks coverage before applying a source filter. A missing date, inconsistent placement precision or unknown spend withholds aggregate costs for the affected scope, including the chart's component intervals. A fully covered creative can still show its own spend. Nothing is apportioned to an individual ad ID, a direct application or another product.

Cost per start, submission or funded file divides the matched total by the corresponding recorded count. A zero or protected denominator has no displayed cost. Native CPC and qualified-lead cost are unavailable. Apply Now clicks belong to the QC site.

## Verification

Run `uv run pytest -q app/tests/test_acquisition.py app/tests/test_application_funnel.py app/tests/test_ultraflex_offer.py app/tests/test_google_ultraflex_attribution.py` using synthetic fixtures. The endpoint is additive. Deploy it before the cockpit client. Revert the client first if needed. Existing reports and their response shapes remain available.
