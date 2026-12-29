# Meta account spend

Reporting → Ads shows a separate, account-wide USD total. Opening or reloading it reads only the QC database. The API requires active funding access with the super admin or loan executive role. The panel is independent of product and source filters. It does not contribute to QC attribution, cost per lead, loan conversion rates, fees or returns. Keep prior campaigns separate. Education and follower spend are included in account delivery and excluded from direct loan costs. No split between Facebook and Instagram is assumed.

## Data sources

- **Reported totals** are operator-entered period controls. The account summary, reported daily rollup and campaign sum must be identical. The panel identifies pending ad-row verification and shows no daily series.
- **Verified daily export** requires the two privately reconciled original files and an additional operator step. A matching daily record can replace a reported total only for the identical account, period, total and campaign amount distribution. No ad IDs, ad-set IDs, names from exports or borrower data are retained in the cache.
- **Ads Manager** extends a verified daily export with individually reconciled, closed dates from the signed-in tables. The response includes `ads_manager_from` only for this source. The dates before that boundary come from the original verified CSV. QC shows the complete base plus subsequent dates up to the panel’s 366-day limit. Once the full CSV period no longer fits, the panel displays up to the latest 366 Ads Manager days. The original CSV and all daily observations stay intact. API scheduling and authorization status are independent of operator imports.
- **Meta API** refreshes the latest 90 closed New York dates. An hourly scheduler checks whether yesterday is covered. Each successful daily update replaces only the previous automated snapshot. A failed attempt preserves the prior snapshot and delays retries by four hours. QC displays the most recent period end, preferring the automated source on a tie. A recorded time describes when QC processed the report. Ad delivery cost may differ from settled billing.

## Connect an existing approved reporting identity

Use the backend’s managed settings. Never put account details, real reports or secrets in Git, build logs, a browser bundle, support tickets or a chat. Verify that the credential has only the required reporting scope and has access to the intended USD account in America/New_York. No identity gets access through this code.

- Set `META_ADS_ACCOUNT_ID` to the account digits. The cache enforces the original account. An account change requires a separate review.
- Set `META_ADS_API_VERSION` to the explicit supported Graph version approved for that app, formatted as vNN.0. Use a server-only `META_ADS_ACCESS_TOKEN` with read access for [Meta Ads Insights](https://developers.facebook.com/documentation/ads-commerce/marketing-api/reference/ad-account/insights), typically `ads_read`. Do not grant ads management, publish permissions or event upload access.
- After the existing reporting identity and settings have been reviewed, set `META_ADS_ENABLED=true` and follow the usual managed service restart. The first scheduler check occurs about 45 seconds after startup. The default is disabled. Missing configuration cannot issue a request.
- Review the source, dates, latest attempt and recorded time on the dashboard. Confirm spend, impressions and Clicks (all) against the same closed period in Ads Manager. A mismatched account, currency, clock, incomplete page, duplicated ad date or inconsistent totals prevents replacement. Missing dates remain absent.

The server requests only account metadata, aggregate daily ad, campaign and account metrics and one account period control. All calls use GET on graph.facebook.com. Tokens are sent through the Authorization header. QC never transmits user, loan, revenue or underwriting data.

## Private historical input

Authorized operators run `python -B -m scripts.record_meta_report --reported` or `--verified-csv` with one private JSON object on stdin. The default is a dry run. Add `--apply` only for an approved write. Do not pass amounts or credentials on the command line. Never convert a period total into daily rows.

Common fields are `account_id` as digits in a string, `date_from` and `date_to` as inclusive closed ISO dates, and `native_total_cents` as a nonnegative integer. In reported mode provide `daily_total_cents` and `amounts` with exactly `prior_working_capital`, `education`, `retarget`, `social_growth` in integer cents. In verified mode provide `rows` of verified day, account_id, campaign_id, adset_id, ad_id, spend_cents, clicks_all and impressions. Counts may be null where unavailable. Verify disjoint native controls, true source times and coverage before using verified mode. A repeated identical import is a no-op. The command never modifies existing financial or advertising ledgers.

## Private daily Ads Manager observations

Use only when the Meta API is disabled and the historical verified CSV already exists. Complete the database migration and deploy the compatible dashboard before the first daily write. An authorized operator can run `python -I -B scripts/record_meta_report.py --ads-manager` with one UTF-8 JSON object on standard input. Validation is offline by default. Only the additional `--apply` flag opens a transaction and checks the database history. No values belong in command arguments, logs or public files.

1. Inspect the same advertiser’s unfiltered Ads and Campaigns views for one closed New York day in USD. Exclude draft-only records and total rows. Verify all published rows are visible. Privately deduplicate the exact account, date and ad IDs and verify a stable campaign and ad set for each ad. Exclude any incomplete or ambiguous day. The service receives only aggregates, so it cannot check individual ad identities.
2. Sum visible ad amounts by campaign in exact cents. Compare them with each independently displayed campaign cost, including explicit zero-cost campaigns. A dash remains missing. Where a campaign includes dashes, require its visible amounts to explain its entire displayed cost. Also reconcile the campaigns to the total across ad rows and any separately visible account total. Do not import a metric if it has any missing or contradictory components. Use null rather than zero. Leave Instagram follows and all other result metrics out.
3. Provide exactly these top-level fields in the JSON object.

| Field | Required value |
| --- | --- |
| `account_id` | The original account ID as a positive digit string up to 20 digits |
| `day`, `timezone`, `currency` | `YYYY-MM-DD`, `America/New_York`, `USD` |
| `observed_at_utc` | Actual table observation time in `YYYY-MM-DDTHH:MM:SSZ` after the day ended |
| `account_spend_cents`, `ad_row_count` | Reconciled account cents and distinct published ad count, both integers |
| `campaigns` | Array with one entry for each campaign ID |

Each entry requires `campaign_id` as an exact positive digit string, `spend_cents` from Campaigns, `ad_sum_cents` from Ads, `ad_row_count`, `ad_spend_missing_count`, `clicks_all` and `impressions`. Use nonnegative integers with null permitted only for clicks and impressions. Missing counts suppress the corresponding combined metric. The service rejects extra keys, credentials, labels, URLs and ad-level fields.

The command inserts only the next contiguous day. A repeat with identical controls returns unchanged, even if a later inspection has a new observation time. A conflicting repeat, changed account, gap or active API import blocks the write. Stop and review source evidence on any mismatch. Do not edit historical observations. The panel selects the newest complete period and prefers the API on equal end dates. It never sums overlapping snapshots.

## Rollback

For the Ads Manager fallback, stop its operator job first. If a day has already been imported, revert the backend to the preceding API and CSV reader before reverting the matching dashboard. The preceding reader ignores the additive `meta_ads_manager_days` table. Keep this table intact. Downgrade of its migration is blocked when populated.

For an API-only rollback, disable the API scheduler through its existing managed configuration if needed. Preserve both reporting tables and the verified historical import. No change to loan or source data needs reversal.
