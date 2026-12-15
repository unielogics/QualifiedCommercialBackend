# Production Middesk report sync

Middesk sends a notification when a business or order changes. The API validates the signature and schedules a read of an existing, eligible Verify record. The worker retrieves the current report data from Middesk. An old delivery cannot apply stale findings from its payload. Pending orders also have a scheduled read path if a notification is missed. PDF download remains on demand.

## Release and setup

1. In the **production** Middesk account, open **Settings → Webhooks** or [list webhooks](https://docs.middesk.com/api-reference/webhooks/list-webhooks) with `GET https://api.middesk.com/v1/webhooks`. Check every page for the exact destination below. Record its ID, enabled events and disabled state. Resolve duplicate destinations before proceeding. Leave sandbox and unrelated integrations alone.
2. Apply Alembic migration `0337_middesk_verify_sync` after `0336_middesk_verify_access` before starting the new backend. The migration schedules outstanding orders with existing business IDs for retrieval, including add-ons on completed Verify reports. Keep the new tables and columns if reverting the application so pending work and replay protection survive.
3. Use a dedicated random signing secret (at least 32 random bytes recommended). For an existing registration, use its matching managed secret or coordinate rotation on both sides. Inject it into the API as `MIDDESK_PRODUCTION_WEBHOOK_SECRET`. Keep it separate from the sandbox secret and API keys. Never paste it into logs, source code or tickets.
4. Deploy the API and its scheduler, then the dashboard. Confirm `APP_ENV=production`, `MIDDESK_VERIFY_ENABLED=true` and the configured production Verify credential. The default credential is `MIDDESK_PRODUCTION_KEY`. An explicit `MIDDESK_VERIFY_API_KEY` overrides it, including an empty value that disables access.
5. In **Settings → Webhooks**, edit the matched endpoint or add one if absent. The API equivalents are [update](https://docs.middesk.com/api-reference/webhooks/update-webhook) with `PUT /v1/webhooks/{id}` and [create](https://docs.middesk.com/api-reference/webhooks/create-webhook) with `POST /v1/webhooks`. If a request times out, list registrations again before retrying.

| Setting | Value |
| --- | --- |
| Endpoint URL | `https://api.qualifiedcommercial.com/api/v1/webhooks/middesk/production` |
| Secret | Same signing secret as the API |
| Enabled events | `business.created`, `business.updated`, `order.created`, `order.updated` |
| Optional business payload filter | `include="identifiers"` where supported. Keep `data.object.id` for business events and `data.object.business_id` for order events. |

See Middesk’s [webhook guide](https://docs.middesk.com/build/webhooks) and [signature instructions](https://docs.middesk.com/build/secure-webhooks). Preserve the raw request bytes and the single `X-Middesk-Signature-256` header at the reverse proxy.

## Verify without placing an order

- Run `python -m pytest -q app/tests/test_middesk_verify_webhook.py app/tests/test_middesk_verify_sync.py app/tests/test_middesk_verify_sync_migration.py app/tests/test_middesk_verify_alerts.py` locally. These tests cover signatures, the database queue, existing-order reads, retry recovery and in-app alerts using fictional data.
- An unsigned empty POST to the configured endpoint should return 403. A 503 indicates unavailable configuration or service. A 413 indicates a payload over 2,000,000 bytes at the handler or a smaller proxy limit.
- Check a naturally occurring signed delivery for an already pending, authorized business. HTTP 200 confirms acknowledgement. Duplicate, unlinked and ineligible notifications also receive 200. Confirm the matching run's `last_synced_at` advances and compare the dashboard with the existing Middesk order. Pending means the provider has not returned final results. Check `next_sync_at` and `sync_failures` for retries. A scheduled read alone cannot prove webhook delivery.
- Verify outbound activity for the sync consists only of reads. Do not start Verify, order an additional search or submit a new business to test the connection.
