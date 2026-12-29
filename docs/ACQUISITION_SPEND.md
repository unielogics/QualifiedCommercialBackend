# Reporting → Ads · Private daily delivery import

QC can reconcile reviewed Google Ads and Meta Ads Manager exports with its own file cohorts. The reader is disabled by default. It never contacts an ad platform, requests a credential, uploads customer data, writes a database row or changes an ad.

## What the operator must establish

- Obtain aggregate reporting access from the existing advertiser account owner. The existing [Google account connection](../app/services/google/google_oauth_client.py) has no Ads scope. The separate Meta account totals do not establish ad destination, publisher placement or campaign language.
- Use each authorized advertiser's native reporting export. Record account, export time, filters, delivery controls and reviewer privately outside QC. Verify account currency USD and reporting time zone `America/New_York`. Do not relabel dates, convert currency, combine account clocks or estimate from a budget.
- Export each finished local day in both the requested and comparison periods, broken down only to the finest level that can be matched. For Google request date, campaign ID, Search ad group and ad IDs if available, cost, clicks and impressions. For Meta request day, publisher platform when supported, campaign, ad set and ad IDs, amount spent, clicks (all) and impressions. Click definitions differ between platforms. Neither measure represents unique visitors or verified applications.
- Map the confirmed serving destination and campaign labels using an independently reviewed deployment record. If a single ad spans ambiguous destinations or creatives, withhold it and its affected totals. Never apportion cost by landing visits or application counts. The application cannot verify account ownership, completeness of omitted campaigns, delivery or destination from tags alone.
- Strip account and campaign names, URLs, click IDs, device identifiers, lead data and free text. Use only the fields below. Retain the native private controls separately. Never send the QC file or outcome data back to a platform.

## File contract

Use UTF-8 CSV with exactly one header in this order and up to 20,000 daily rows or 4,000,000 bytes.

```csv
as_of_utc,day,timezone,currency,scope,destination,source,medium,campaign,content,campaign_id,adset_id,ad_group_id,ad_id,spend_usd,clicks,impressions
```

| Scope | Allowed destination | Operator attestation |
| --- | --- | --- |
| `ultraflex` | `ultraflex_direct`, `ultraflex_offer` | All spend for this source and creative is covered, including any offer spend as separate rows. Combine confirmed guide and direct landing traffic under `ultraflex_direct`. |
| `offer` | `ultraflex_offer` | Evidence covers only the offer landing, insufficient for overall UltraFlex costs. |
| `playbook` | `playbook` | Dedicated Playbook campaign delivery only. |

Use one scope for a source and creative throughout. Offer rows in a complete UltraFlex export also support the offer view. Those visits and files can overlap. Never add the two report totals. No placement is mapped to EZ Term.

| Source | Medium | Campaign | Content |
| --- | --- | --- | --- |
| `google` | `cpc` | `ultraflex_search` | `core_en` |
| `google` | `cpc` | `ultraflex_search` | `core_es` |
| `facebook` or `instagram` | `paid_social` | `ultraflex_es` | `image_a` |
| `google` | `cpc` | `ultraflex_pmax` | `asset_en` |
| `facebook`, `instagram` or `meta` | `paid_social` | `ultraflex_retarget` | `video_a` or `image_b` |
| `facebook`, `instagram` or `meta` | `paid_social` | `underwriting_secrets` | `earnings_gap` or `tax_filing` |

- Both Spanish labels require `ultraflex` and `ultraflex_direct`. Google Search includes the approved guides. Spanish Meta is direct only and requires the served publisher. An applicant switching language does not change an ad's language. Keep unidentified or mixed-language spend separate and withhold affected costs. A partial or pooled export cannot substantiate an individual placement. A budget is never spend.
- `as_of_utc` uses `YYYY-MM-DDTHH:MM:SSZ`. Use the actual export time, one per publisher family, no future dates. Each `day` uses `YYYY-MM-DD` strictly before that timestamp's New York calendar date. Set `timezone` to `America/New_York` and `currency` to `USD`. An interval including today cannot yet have complete delivery.
- Preserve IDs as text with 1–20 ASCII digits and no leading zero. Include `campaign_id` whenever any ID is supplied. Google Search can have `ad_group_id` and `ad_id`. Meta can have `adset_id` and `ad_id`. Performance Max accepts campaign ID only. Blank ID cells mean less detail. Never use spreadsheet-rounded IDs.
- Keep one breakdown level per source and creative throughout the snapshot, including its destinations. Never mix a campaign total with group or ad rows in that campaign. Never assign the same ad to two groups, destinations or creatives. Separate Facebook and Instagram placement rows can share the same ad ID. Use pooled `meta` only for a confirmed combined export. Do not mix combined and split placements for a creative.
- Supply nonnegative USD cost with at most nine whole digits and two decimal places. Use exact platform-reconciled cent totals. Withhold amounts that require uncertain rounding, allocations or currency conversion. Supply nonnegative integer clicks and impressions up to ten digits each. No blank measures, subtotal rows, thousands separators or formulas.
- Supply every placement for every covered date. Use explicit zeroes only where the platform confirms zero activity. Withhold incomplete totals. A missing row or an unverified placement cannot be filled by another campaign.

## Offline validation and release

Run from the backend root in its installed Python environment. The following example checks a historical interval. Select the approved current and comparison range for a real review.

```sh
python -m scripts.check_acquisition_spend --header
python -m scripts.check_acquisition_spend /private/reviewed.csv --from 2025-11-01 --through 2025-11-30
```

1. The checker opens an absolute local regular `.csv` path only. It accepts an inclusive 1–732 day interval. Exit code 0 means all declared placements cover that interval. Code 1 indicates an invalid file or missing coverage. Code 2 indicates invalid arguments.
2. Compare each printed source, destination and day to the publisher's exact control totals before release. A row marked `no` leaves all measures blank. Confirm every intended campaign and placement is represented, including spend with no starts. Have a second operator review destination mapping and sign off privately. A successful shape check alone cannot do this.
3. After separate operational approval, mount only the reviewed file outside Git, public content and logs. Use a private directory, no symlinks and a service account with read-only access. Set `ACQUISITION_SPEND_CSV` to its absolute path in the service environment. Use the ordinary guarded configuration rollout. Retain the previous verified revision for rollback. Refresh by atomically replacing the entire file after each review.
4. In Reporting → Ads, compare each finished date window by source and product. The oldest export time is the conservative overall freshness. Per-source timestamps are available from the snapshot. They describe reviewed exports, independent of when QC rendered the report. Newer local activity can outpace a stale export.

A malformed file fails closed. A gap for one placement, incompatible pooled/split Meta data or an observed ID absent at the imported level withholds that creative's totals throughout the affected window. Exact placements survive on days without starts. Ambiguous matches stay at the creative level once. Organic, unknown and untagged traffic have no assigned platform cost. Valid tags are attribution hints only.

For rollback, restore the last verified file or clear `ACQUISITION_SPEND_CSV` and reload configuration. When unset, the prior [offer-only spend reader](ULTRAFLEX_OFFER.md) can still provide its own limited coverage if configured. Do not stack both inputs or silently substitute old spend when a configured import fails.
