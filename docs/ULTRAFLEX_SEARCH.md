# Anonymous UltraFlex Search reporting

This optional first-party counter applies to approved Google Search labels on the direct page and three Academy guides, in English and Spanish. Treat source labels and numeric ad IDs as untrusted context. Count a visit only after explicit opt-in. The browser can stop later collection by clearing its temporary tab state. This does not erase prior counts. Keep this report separate from acknowledged files, verified contacts, bank milestones, actual submissions and confirmed funding. No cross-cohort conversion rate is defined.

## Data lifetime

* The 30 minutes are the browser and server attribution window. Later stages, repeat deliveries, stale orphan markers and replays do not increment totals within the replay protection period. A stage arriving up to 60 seconds ahead of the visit may count once. Use the landing's Eastern date even when a stage crosses midnight.
* Only the new Search window table contains a temporary derived nonce, timing, stage bits and a reference to the aggregate bucket. It expires after one hour from first receipt. The cleanup worker runs two minutes after startup and every 15 minutes thereafter. Physical removal happens on the next successful sweep. A stopped scheduler delays removal. No indefinite deduplication across expired keys or tabs is promised.
* The separate day table holds just counts and allowlisted labels for up to 366 Eastern calendar days including today. The reader refuses expired ranges even if a sweep is late. No join to intake or audit records. The worker removes older days along with expired temporary keys. Backup, browser, network and infrastructure log policies are separate. No change to historical audit retention.
* Access is limited to funding managers. Suppress groups, stage counts, complements and visible stage differences below five. Never export events or session keys. These are per-report safeguards. Overlapping time ranges are not independent populations.

## Operational checks

Verify migration 0357, the API readiness probe, signed-out report denial and the scheduled cleanup job. Check cleanup using synthetic records in isolation. Avoid creating production events during smoke tests. Check the existing role-protected report with no client data. Query-free JSON only, same approved marketing origins, no credentials or referrer. The application logs omit addresses and query strings on this route. Never include URLs, click IDs, form data, or customer fields in payloads. Verify reverse proxy logging separately under infrastructure change control.

Release the additive API first, then staff reporting, then the website. To stop collection revert the website first, then the staff panel. Keep the expiry worker running for any existing counters. Do not remove the new tables or disable expiry as part of a UI rollback. If rollback of the API is essential, pause the public route and separately arrange continued expiry of only these two new tables.
