# Read-only Meta reporting in Files

Super admins and loan executives can read `GET /api/v1/admin/ai-underwriter-leads/campaign-costs?date_from=2026-12-01&date_to=2026-12-03`. Files sends only the inclusive calendar dates. The server uses the ad account's time zone and currency throughout. Search, partner, pipeline stage and pagination cannot narrow the denominator. The request reads the QC cache and QC file cohort only.

## Activation

1. Deploy the additive migration `0341_meta_ads_reporting` and backend first, with `META_ADS_ENABLED=false`. Verify the staff route returns `not_connected`, an anonymous request fails, and the dashboard can show the disconnected state.
2. Have the business owner verify the app, account and [Marketing API reporting access](https://developers.facebook.com/documentation/ads-commerce/marketing-api/get-started/authorization). Use a dedicated system user with performance viewing on just the intended account and `ads_read`. Confirm the app's access tier and any review requirements before enabling production traffic. No ad management or lead retrieval permission is needed.
3. Configure the backend's normal secret store. Use a digits-only `META_ADS_ACCOUNT_ID` without the act_ prefix and a server-only `META_ADS_ACCESS_TOKEN`. Keep the credential out of logs, tickets, Git, chat, client builds and URLs. The default `META_ADS_API_VERSION` is `v27.0`. Review the [Marketing API changelog](https://developers.facebook.com/docs/marketing-api/marketing-api-changelog/) before upgrading.
4. Verify the actual website destinations and effective dates for all eligible ads. Set `META_ADS_MAPPINGS` to a single-line JSON array, including the complete set of ad IDs sharing each creative. Dates are inclusive in the account's time zone. End a mapping when the destination changes. Exclude ambiguous transition days. Never infer a match from a draft, similar ad name or unverified variant. The following example uses fictional IDs.

```json
[{"account_id":"99999","ad_id":"101","date_from":"2026-12-01","source":"meta","medium":"paid_social","campaign":"underwriting_secrets","content":"earnings_gap"}]
```

An optional `date_to` closes a window. The same ad may have multiple non-overlapping windows. The pilot allowlist accepts `underwriting_secrets` with `earnings_gap` or `tax_filing`, and `ultraflex_retarget` with `video_a` or `image_b`. Every tuple requires `meta` and `paid_social`. An empty array supports account totals alone. Newly delivered ads enter account totals automatically. Add a verified mapping for each new ad before relying on its creative costs. Missing mappings on ads sharing a tag can understate the allocated spend.

5. After approval, enable the switch and restart the backend through the normal release process. Verify account currency, time zone, coverage and last sync. Compare a closed day with Ads Manager at the ad level using link clicks and outbound clicks, then compare QC totals for the same creation dates. Check an unmapped ad separately if present. Confirm the next scheduled refresh and repeat the staff-only check. No test applications or ads are needed in production.

## Operation and interpretation

The scheduler starts after 30 seconds and runs hourly. An account-level database claim prevents duplicate starts for 50 minutes, including across restarts. The first pull each account day reconciles the last 90 days. Later pulls replace the most recent eight days. The active account retains up to 366 consecutive days as history accumulates. A currency or time zone change or coverage gap discards incompatible history on the next successful refresh.

The importer requests [daily ad delivery](https://developers.facebook.com/documentation/ads-commerce/marketing-api/reference/ad-account/insights) with fixed-host GET requests only. It never sends file, contact, application, conversion or funding information. The two local tables store aggregate delivery, account metadata and sync status. Pagination is bounded to 100 pages of 250 rows. A rejected page leaves the prior snapshot intact. The report flags expired access, throttling, a failed refresh or a snapshot older than 90 minutes. Out-of-coverage periods have no totals. Rotate an expired or revoked token through the backend secret store, restart and verify the next refresh.

- Account spend and clicks include unmapped delivery. Per-creative costs use the sum of matching ad-day spend before division. Link CPC uses link clicks. Outbound clicks remain a separate metric.
- One website lead means one tagged QC file created in the period through the last pull. Playbook counts a signup. An UltraFlex file counts once, even after submission. The separate stages can overlap. Native Meta instant forms are excluded. Tags cannot establish individual click attribution or unique people.
- Submission and confirmed funding rates use the latest milestones of that original cohort. Approval alone is insufficient. Superseded and nonpositive confirmations do not count.
- Zero denominators display N/A. Missing metrics are unknown. A tagged day without matching delivery suppresses the creative's QC cost ratios. Today's delivery is provisional and provider reporting can lag.

## Rollback and tests

Disable `META_ADS_ENABLED` and restart to stop reads and hide the cached metrics. Revoke the dedicated token in Meta if appropriate. Roll back the dashboard before the backend. Prior code ignores the two new tables. An explicit Alembic downgrade removes the cache and should only run after the reporting code is stopped and any required retention review is complete.

Run `python -m pytest -q app/tests/test_meta_ads_client.py app/tests/test_meta_ads_reporting.py app/tests/test_meta_ads_costs.py` with development dependencies. These tests use synthetic SQLite data and an HTTP mock transport. Live access and production delivery require separate verification.
