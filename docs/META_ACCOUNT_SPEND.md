# Meta account spend

Reporting → Ads shows a separate, account-wide USD total. Opening or reloading it reads only the QC database. The API requires active funding access with the super admin or loan executive role. The panel is independent of product and source filters. It does not contribute to QC attribution, cost per lead, loan conversion rates, fees or returns. Keep prior campaigns separate. Education and follower spend are included in account delivery and excluded from direct loan costs. No split between Facebook and Instagram is assumed.

## Data sources

- **Reported totals** are operator-entered period controls. The account summary, reported daily rollup and campaign sum must be identical. The panel identifies pending ad-row verification and shows no daily series.
- **Verified daily export** requires the two privately reconciled original files and an additional operator step. A matching daily record can replace a reported total only for the identical account, period, total and campaign amount distribution. No ad IDs, ad-set IDs, names from exports or borrower data are retained in the cache.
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

## Rollback

Disable the scheduler through its existing managed configuration if needed. Revert the dashboard before reverting the backend. The single new table is isolated. Keep its contents unless separate deletion approval is given. No change to loan or source data needs reversal.
