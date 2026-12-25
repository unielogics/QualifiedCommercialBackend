# Personal lead notifications

An active, signed-in Super Admin can enable new leads, daily reports, or both in Profile → Notifications. GET and PUT /api/v1/notifications/lead-preferences always operate on the authenticated account. The only writable fields are new_leads, daily_report, channel (bell, email, both) and report_hour (18 or 8). Migration 0341 adds two tables and subscribes nobody. No service credentials or new infrastructure are required.

## What is counted

* Each newly saved QC intake counts as one file, including files initiated by staff or partners. Playbook and staged UltraFlex starts are subsets. Contact requests cover recorded resource, MCA, referral, fee review and tax readiness requests for clients without a file at cutoff. A request linked to a file later may be absent from the closing contact total.
* Applications count files with one or more recorded submissions in the window. Funding counts current positive confirmations by confirmation time. Approval alone does not count.
* Uploads count distinct completed client room or intake uploads. Client chat excludes staff, AI, SMS and email. Bookings count intake and public appointments when created, including later cancellations.
* These are activity counts. A person can be associated with several files and a single file can appear in several measures.

## Delivery and operation

The minute scan handles committed records since opt-in, with no historical lead replay. It respects prior dealer and equipment start notices per recipient and channel. Other firm-wide notifications continue independently. A unique user and event key protects against repeated polling. Bell and email carry generic text or totals and authenticated dashboard links. Email is restricted to the current account address.

The evening report covers the previous 6 PM to the current 6 PM in America/New_York, including a quiet day. The start is included and the end is excluded. The window follows the local clock through daylight saving changes. The optional morning report covers the previous calendar day. A delayed scan can catch up the latest closed report due since opt-in.

The production mail worker polls every 15 seconds. It rechecks access, subscription and suppression before handoff. A definitive transient rejection can retry. Uncertain handoffs stay unconfirmed to avoid duplicate mail. Sent indicates mail service acceptance. Delivery feedback can mark a bounce or complaint as failed. Never resend an uncertain handoff without independent verification.

Deploy the API and scheduler first, then the dashboard. Verify the running image, single migration head, unauthenticated denial and authenticated preference readback. To stop personal delivery, disable both switches before rolling back the dashboard and then the backend. Earlier builds can ignore the extra tables. Retain delivery history during rollback.
