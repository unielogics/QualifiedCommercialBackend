# Two-year UltraFlex offer reporting

The public pages are `/ultraflex/offer` and `/es/ultraflex/offer`. Their application links open a separate document. Both pages and the secure application must stay free of advertising tags. This report makes no advertising-platform requests. Existing file-created reports retain their original dates and shapes.

## Public receipt

Send one JSON POST to `/api/v1/public/ultraflex/offer-visits` from an approved QC origin with no credentials, query, authorization or referrer. The response is 204 with no cookies. The example is synthetic.

```json
{
  "visit_id": "264ddf30-2a61-49cc-8634-d9b954e7f468",
  "locale": "en",
  "campaign_attribution": {
    "utm_source": "facebook",
    "utm_medium": "paid_social",
    "utm_campaign": "ultraflex_retarget",
    "utm_content": "video_a"
  }
}
```

Valid locale values are `en` and `es`. A visit can use an empty campaign object or one complete tuple.

| Source | Medium | Campaign | Creative |
| --- | --- | --- | --- |
| facebook, instagram or meta | paid_social | ultraflex_retarget | video_a or image_b |
| google | cpc | ultraflex_pmax | asset_en |

Use the platform supplied by an approved label. Keep unspecified Meta placements under `meta`. Never infer the platform from a referrer, ad name or click ID. Creative names are independent of page language. Untagged arrivals remain unattributed. These counts reflect reported tags and browser sessions. They cannot prove ad delivery, unique people, ad clicks or identity.

Generate a random UUIDv4 for each offer visit. Reuse it across retries, refreshes and language switches within the fixed 30-minute handoff. Keep it out of URLs. The browser should continue even if recording fails. The API derives a namespaced internal reference and inserts a single internal-only record into the existing activity log using a primary-key conflict guard. It stores only the server timestamp, internal activity metadata, locale and approved labels. No client, loan, user, IP, contact details, ad identifiers or finance fields are attached. Per-process abuse checks use transient rate keys for one minute. The receipt is subject to QC's activity-log retention and access controls. Include that retention in deployment review.

Only on first creation, pass the same approved labels and `offer_visit_id` inside the existing `campaign_attribution` object on a staged start or eligible legacy review. For a direct arrival, that object contains just `offer_visit_id`. Never pass it on a PATCH, resume or downstream provider call. The original file retains only validated reporting metadata, including the internal receipt reference. Facebook and Instagram map to `meta` for the existing reports and keep the explicit placement for this separate report. A bad or absent receipt leaves valid approved campaign labels intact. The application proceeds independently. Existing session recovery and legacy idempotency keep the first attribution. There is no migration.

## Apply Now clicks

On an explicit Apply now or Solicitar ahora link activation on either offer, send a credentialless, no-referrer JSON POST to `/api/v1/public/ultraflex/offer-apply-clicks`. Use the same random visit nonce as the public receipt. Send exactly this one field.

```json
{"visit_id": "264ddf30-2a61-49cc-8634-d9b954e7f468"}
```

Both receipts have a 1 KB limit and the same origin, rate and privacy checks. A valid click returns 204 regardless of whether its visit has arrived. Keep the nonce out of URLs and advertising tools. Never send contact, financial, file, campaign or locale fields with a click. Navigate immediately even if recording fails.

The click record uses a distinct deterministic primary key derived from the internal visit reference. Its first server timestamp is immutable and it has no payload. A click can arrive before its visit. It contributes only after a valid matching landing receipt exists, from five minutes before the landing receipt up to, but excluding, 30 minutes after it. A click alone never creates a visit, draft or file. Older visits have no inferred click history.

## Staff report

`GET /api/v1/admin/ai-underwriter-leads/ultraflex-offer?date_from=2026-12-01&date_to=2026-12-05&timezone=America/New_York` is available to super admins and loan executives. The date range is inclusive in the selected IANA timezone. Later milestones remain with the original landing day. A visit and file link requires the same internal reference and exact source, campaign and creative. The first file timestamp must be less than 30 minutes after receipt. A five-minute grace permits the public visit POST to finish just after a fast start. This is a fixed initial window. A later resume never moves the file.

| Field | Counting rule |
| --- | --- |
| landing_visits | One per received visit key. Standalone visits can exist without a file. |
| apply_clicks | One per landing visit with a qualifying click, on the original visit day and cohort. Repeated clicks, both button locations, language switches within a visit, retries and multiple files cannot multiply it. This metric never supplies the CPL denominator. |
| application_starts | One per linked original file. A staged start requires a real draft and file. A legacy review first proves a start on receipt. A button click never creates a start. |
| application_submissions | One per linked file with the server submission marker or a completed legacy review receipt. |
| funding_confirmations | One per linked file with a current, positive, unsuperseded actual funding confirmation on its own profile. Approvals alone never count. |
| cost_per_lead_usd | Exact matched spend divided by application starts, rounded half up to cents. |
| cost_per_submission_usd, cost_per_funded_usd | Same spend divided by the corresponding separately verified count. |

A visit can precede several distinct files. Retries of a single file cannot increase its counts. Unlinked starts remain in the existing file-created reporting. Do not sum counts or spend across those views. The existing Meta report pools creatives by file-created date and lacks an offer/placement breakdown. Its spend cannot be copied into this view automatically.

## Spend input

`ULTRAFLEX_OFFER_SPEND_CSV` is optional. Leave it empty until a reviewed snapshot exists. Supply the absolute path of a private, backend-readable local CSV, outside the site and repository. Replace the snapshot atomically. [The example](ultraflex-offer-spend.example.csv) contains invented figures and must never be used for real reporting.

Use the account's verified currency, timezone, destination, effective dates and source-specific creative mapping. Combine daily totals across all eligible ads for a given tuple and **only** the two UltraFlex offer pages. Do not include direct-intake, Playbook, lead form or other campaign spend. A creative with several destinations, mixed placements or a mid-day change requires a verified breakdown. Omit the corresponding day if allocation cannot be established. Never estimate placement costs from visit shares. The importer cannot independently verify an operator's source allocation.

Use exactly one UTF-8 header and one row per day per tuple. Include confirmed zero-spend dates explicitly. Use USD amounts, no thousands separators, up to two decimal places, and the literal destination `ultraflex_offer`. The maximum file size is 2 MB. Duplicate dates for a tuple, overlapping pooled and platform-specific costs for one creative/day, invalid columns, unrecognized labels, currency changes and conflicting timezone assignments invalidate the snapshot. Missing dates or conflicting placement precision between spend and visits withhold costs for affected cohorts. A timezone mismatch also withholds costs. Missing spend and zero-denominator ratios are null. An explicit zero spend remains zero. Complete spend-only rows have zero visits and null ratios.

## Verification and rollback

Use the synthetic SQLite suite in `app/tests/test_ultraflex_offer.py` before a release. The sample values test rounding and separation only. Verify permissions, CORS and local-only transport in an isolated environment before using any production route. Live provider traffic, approved ad spend, tag installation and campaign destination changes are outside this feature. To stop cost calculations clear the CSV setting. To roll back, remove public receipt calls before removing the reporting router. Existing application data, original tags, and ledger rows require no destructive rollback.
