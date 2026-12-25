# Pipeline lead alerts

Working Capital website submissions now use the existing client, bucket and application profile plus one ordinary intake. A staff-opened review never sends a website receipt. Funding Playbook signups and their first report that no longer needs evidence share the same intake. Staff can acknowledge a Playbook from Pipeline without converting it to an application. A new completion requires fresh acknowledgement.

Personal new-lead subscriptions automatically defer to the dedicated Pipeline bell and email for the primary administrator when the intake has a Pipeline receipt. Other subscribers, general file notifications and personal daily activity reports stay independent.

The alert is recorded with the intake transaction. The production scheduler retries pending sends every minute. The only destination is the configured active primary Super Admin. Suppression applies. Delivery events update the ledger and Pipeline status. Investigate uncertain handoffs against SES before considering another send. Never blindly replay them.

At 9 a.m. America/New_York the worker checks for prior-day outstanding reviews and sends one summary linking to `/pipeline?attention=pending`. Saving a disposition or acknowledging the latest Playbook stage stops its reminders. Archived, closed and converted Playbooks are excluded. Set `WORKING_CAPITAL_DAILY_REMINDERS_ENABLED=false` to stop daily reminders.

## Existing files

Deploy migration `0342_pipeline_alerts` and confirm the dashboard serves the new review links. Check the primary Super Admin, SES configuration and dashboard origin. Run the following once in the deployed application with approval to send existing alerts. Use a rollback for a dry run. Check any conflict for an existing intake on the bucket or a change to the client email. The reconciliation uses explicit IDs and never merges by email.

```python
import asyncio
from app.db import SessionLocal
from app.services.pipeline_intake import reconcile_pipeline_leads

async def run():
    async with SessionLocal.begin() as db:
        counts = await reconcile_pipeline_leads(db)
        if counts["conflicts"]:
            raise RuntimeError("Check existing bucket links before proceeding")
        print(counts)

asyncio.run(run())
```

Verify the pending rows in Pipeline, the staff notifications, and the message ledger. Rerunning reconciliation on unchanged data should return zero new rows. No application is submitted to a lender and no applicant is contacted by reconciliation. The public website may start supplying the optional form path after the API is live. Inferred pages only identify a likely source. They cannot establish the historical landing page.
