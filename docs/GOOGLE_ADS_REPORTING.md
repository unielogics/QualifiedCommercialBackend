# Google Ads server reporting

This job runs entirely on the QC server. It is disabled by default. It never opens a browser, reads a user's Google session, sends QC lead data or modifies advertising. Management reads the existing **Reporting → Ads** endpoint. The endpoint reads cached delivery and computes eligible verified-contact costs within QC.

## Configuration

Use an approved Cloud project with [production access for Google Ads reporting](https://developers.google.com/google-ads/api/docs/api-policy/access-levels). Add one dedicated [service account](https://developers.google.com/google-ads/api/docs/oauth/service-accounts) directly to the intended customer with **Read-only** access. Verify it has no other inherited account privileges. Google's [OAuth scope covers both reads and writes](https://developers.google.com/google-ads/api/docs/oauth/access-model). The effective Ads role matters.

| Protected backend setting | Value |
| --- | --- |
| `GOOGLE_ADS_CUSTOMER_ID` | Exact 10-digit customer number without punctuation |
| `GOOGLE_ADS_SEARCH_CAMPAIGN_ID` | Independently approved English UltraFlex Search campaign, digits only |
| `GOOGLE_ADS_SERVICE_ACCOUNT_EMAIL` | Dedicated reporting service account email |
| `GOOGLE_ADS_SERVICE_ACCOUNT_JSON` | Private service-account JSON supplied via the approved secret store |
| `GOOGLE_ADS_ENABLED` | Enable only after confirming the controls and deployment approval |

Keep secrets out of repositories, command arguments, logs and support messages. The configured identity must match the JSON. There is no configured manager, token URL override or third-party destination. The only external requests are the OAuth exchange and [Google Ads v26 Search](https://developers.google.com/google-ads/api/rest/common/search). Review the [version lifecycle](https://developers.google.com/google-ads/api/docs/sunset-dates) before sunset. No developer token is required for this reporting API.

## Acceptance

1. Verify the account, dates, USD, America/New_York time zone, campaign suffix and serving history independently. Configured English destinations are the direct UltraFlex page and the application checklist. Current API settings cannot establish historical URLs or prove an individual click.
2. Compare the server reader against independent native totals before enabling. Validate a closed-day report, at least one explicit zero and both independent controls. The customer report must reconcile daily and overall. Search ad rows must match each campaign. Performance Max is measured only at campaign level and never contributes to Search CPL. A missing segmented day requires a separate [unsegmented customer report](https://developers.google.com/google-ads/api/docs/reporting/zero-metrics). The worker never substitutes a budget or assumes missing metrics are zero.
3. All checks use integer micros before conversion. QC rounds each channel's daily spend to cents half up. The dashboard sums those cents. An independently rounded period can differ by rounding. No residual cent is allocated to any campaign. The two private source digests represent deterministic API report projections, independent of page order. No raw URLs or ad names enter the cache.
4. The single-worker scheduler runs at 10 a.m. New York time and checks again at 4 p.m. if stale. It requests all closed dates from December 15, 2026 through yesterday and skips a current cache. A startup between ticks waits for the next scheduled check. The stored observation is the UTC start of the pull. Schedule a rollover review before the first 367-day request. The existing singleton refuses older or shrinking reports.
5. Confirm the through-date, closed spend and channel split. A new Search campaign, unexpected tracking template, unrecognized landing, missing proof or conflicting shared import withholds affected CPL. The account view stays separate from Meta and all-network totals. The contact denominator is the existing verified SMS or email milestone for staged UltraFlex files in the same start-date cohort, subject to existing masking.
6. Failed, incomplete or unsupported reports keep the last verified snapshot. Check the reported date and static warning category. Disabling the flag and restarting the service stops the job without deleting prior evidence. Revoke the dedicated account's read-only access separately if retiring the connection.
