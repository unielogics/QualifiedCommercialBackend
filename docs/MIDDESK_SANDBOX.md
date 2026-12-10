# Manual Middesk sandbox test

Open a synthetic file in the QC dashboard and select **Underwriting → Extended Research**. Select a sandbox scenario and choose whether to include the EIN check. Open **Review search** to confirm or change the legal business name, physical business address, and EIN for the selected check. Middesk requires the business name and address for standard verification. QC requires an EIN value when the EIN check is selected. **Confirm and run** submits one sandbox verification package. Opening, editing, or canceling the review leaves the existing report intact. Refresh status retrieves the existing report.

The integration uses Middesk's sandbox base URL and test credentials. The server accepts only approved synthetic names, complete addresses, and EINs from the review. Edits apply to that search. QC files act as the place to display the results. Sandbox results are informational and do not change file status, terms, loan outcomes, or existing program criteria.

## Monthly sandbox monitoring

After a result finishes, open its monthly monitoring controls in **Underwriting → Extended Research**. Enable monitoring for the selected report to schedule a check each calendar month on the enrollment day and time in UTC. Short months use their final day. Use **Check now** to compare the existing Middesk business immediately, or pause the schedule from the same controls. The dashboard keeps the latest research run, last monitoring check, next scheduled check, and prior changes visible. The linked loan in **Loans → Servicing** uses the same application profile and displays the same schedule and history.

Each check retrieves the existing sandbox business and records differences against its prior snapshot. Monthly checks can surface updates already recorded by Middesk. A fresh external registry search requires a new Verify order or provider Monitoring. See [Middesk's business timeline documentation](https://docs.middesk.com/monitor-activity/timeline).

To exercise change detection with approved synthetic data, select **Monitoring Registration.Updated** as the business name in Review search. Middesk simulates a registration update after roughly a minute. Establish a monitoring baseline before the simulated update, then run another check to verify the change appears. See [Middesk's sandbox monitoring scenarios](https://docs.middesk.com/environments).

## Key entry

Use the test key from **Middesk → Settings → Developer → Credentials**, with the `mk_test` prefix. Run this from the isolated backend checkout using its Python environment:

```powershell
python -m scripts.middesk_sandbox_webhook configure
```

The hidden prompt writes `MIDDESK_SANDBOX_API_KEY` to the checkout's ignored `.env`, creates a distinct `MIDDESK_SANDBOX_WEBHOOK_SECRET`, and scopes the feature to the local seed file. The command only creates a new `.env`. When one exists, add the settings from `.env.example` and use the profile UUID `f8af5ea0-ecaa-5f3b-b706-5a0425c828d4` for the local seed. Keep credentials in the backend environment.

## Production-hosted sandbox pilot

The hosted pilot uses the same fixed Middesk sandbox host and synthetic input options. QC's production backend ships with sandbox research disabled and the file allowlist empty. Set these four keys in the existing server-side `qcbackend/prod` secret when the designated synthetic QC file and test key are available:

| Key | Value |
| --- | --- |
| `MIDDESK_SANDBOX_PROFILE_IDS` | Application profile UUID of the designated fictional QC file. Use the profile UUID rather than the intake ID in the file URL. |
| `MIDDESK_SANDBOX_API_KEY` | Middesk `mk_test_…` key. |
| `MIDDESK_SANDBOX_WEBHOOK_SECRET` | A newly generated random secret of at least 32 characters, shared only with the Middesk sandbox webhook. |
| `MIDDESK_SANDBOX_ENABLED` | `true` for the pilot. |

Restart the QC backend through the normal [deployment procedure](DEPLOY.md) to load the secret. Then run the registration command from a trusted backend environment holding the same sandbox settings. It probes the public route before registering it in Middesk sandbox.

```text
python -m scripts.middesk_sandbox_webhook register https://api.qualifiedcommercial.com/api/v1/webhooks/middesk/sandbox
```

Check the new run on the designated file and confirm that a signed Middesk receipt was processed for its business. Compare with a different file to verify that Underwriting explains the pilot file restriction and offers no order action. The pilot uses the four settings above so production Middesk credentials and production orders are outside its scope.

## Isolated QC runtime

Start the sandbox database if one has not been initialized. The local test database uses a dedicated name and loopback port.

```powershell
docker run -d --name qc-middesk-sandbox-db -p 127.0.0.1:55484:5432 -e POSTGRES_USER=qc -e POSTGRES_PASSWORD=qc -e POSTGRES_DB=qc_middesk_sandbox pgvector/pgvector:pg16
python -m alembic upgrade head
python -m scripts.middesk_sandbox_webhook seed
```

In the sandbox backend terminal, point CORS at the local dashboard. Run the application on loopback so the existing QC development login is available only to the local workstation. Running without lifespan hooks keeps unrelated scheduled work out of the test.

```powershell
$env:CORS_ORIGINS='http://127.0.0.1:3184'
python -m uvicorn app.main:app --host 127.0.0.1 --port 8184 --lifespan off
```

In a separate backend terminal, start the sandbox event worker. It processes the Middesk inbox and runs due sandbox monitoring checks without starting QC's other scheduled work.

```powershell
python -m scripts.middesk_sandbox_webhook worker
```

In the sandbox dashboard checkout:

```powershell
$env:NEXT_PUBLIC_QC_VISUAL_QA='1'
$env:NEXT_PUBLIC_QC_VISUAL_QA_USER='middesk-operator@example.test'
$env:NEXT_PUBLIC_API_URL='http://127.0.0.1:8184'
pnpm exec next dev --hostname 127.0.0.1 --port 3184
```

The seeder prints the link to the fictional underwriting file. The development login and dashboard environment are for the isolated localhost test.

## Register the sandbox webhook

In one terminal, run the small loopback proxy. It exposes just the exact Middesk POST path and forwards the signed bytes to the QC backend. The local dashboard, database, and staff API routes stay on loopback.

```powershell
python -m scripts.middesk_sandbox_webhook serve
```

In another terminal, start the HTTPS tunnel to **port 8766**, with local request inspection off. Use a tunnel account configured for metadata-only traffic inspection. Disable the tunnel after the test window.

```powershell
ngrok http http://127.0.0.1:8766 --inspect=false
```

Register the exact public URL returned by the tunnel. The command verifies unsigned rejection and a signed probe before contacting the Middesk sandbox Webhooks API. It checks for an existing endpoint and subscribes to `business.created`, `business.updated`, `order.updated`, and `tin.retried`. Keep the tunnel and both local services running through the test.

```powershell
python -m scripts.middesk_sandbox_webhook register 'https://YOUR-SANDBOX-HOST/api/v1/webhooks/middesk/sandbox'
```

If registering manually, use the sandbox environment in Middesk. Set the corresponding signing secret via the Webhooks API. Middesk's [webhook setup](https://docs.middesk.com/build/webhooks) and [signature verification](https://docs.middesk.com/build/secure-webhooks) describe the vendor configuration.

For the first test, run a business verification on the seeded file and watch for a status update without using **Refresh status**. That distinction verifies webhook delivery. Use the EIN mismatch fixture on a second run to exercise the review result. Record the sandbox business ID, run ID, and webhook delivery status to make the test traceable. Keep the production credentials and production webhook configuration separate.
