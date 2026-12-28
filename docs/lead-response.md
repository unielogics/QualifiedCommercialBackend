# Funding lead response

Review only. Start with both Lead Response switches off. Reuse the existing [application concierge](application-concierge.md). This adds a staff response clock and a restricted assistant workflow. It does not configure an account, phone, messaging provider or new service.

## What changes

| Before | When approved and enabled |
| --- | --- |
| Assisted UltraFlex conversations and a staffed-hours deadline | The same application and conversation with an additional 120-second wall clock, even after hours |
| Individual file activity and the funding inbox | One open task per canonical intake in Messages → Lead Response Center. Source and exact attribution remain on the file |
| Client message outbox and handoff | A separate durable staff alert ledger. Routine eligible replies can run without a claim through an approved channel. Blocked channels remain assisted |
| Application funnel | Separate assistant, receipt, callback, human attempt and conversation results by first-party acquisition source |

## Execution and boundaries

The QC API, its existing scheduler and PostgreSQL are the always-on host. No desktop process, browser session or public MCP listener is required. Verify a healthy scheduler heartbeat and warm capacity on the approved host before relying on alerts. A browser or mobile device is needed to see an alert and a human must place any call.

1. The authenticated source transaction verifies a real linked funding file before recording activity. A visit, unconfirmed OTP, partial prospect, private worksheet, analytics event or advertising tag never starts outreach. A confirmed contact on a real application can start **internal** review. Neither verification nor submission grants messaging consent.
2. The first committed source receipt is keyed by file and a digest of a stable internal event reference. A PostgreSQL transaction lock serializes first insert. Later source events, reloads and repeated provider IDs cannot reset the deadline. A fresh inbound request after resolution or an overdue unowned inquiry can open a new generation. The original file remains a single analytics observation.
3. The existing UltraFlex disclosure and unique verified identity control each channel separately. Callback, staff intervention, sensitive or ambiguous requests bypass automatic replies. A handoff cancels outstanding reservations. Staff claims are conditional on the current version. Only a supervisor or eligible backup after 60 seconds can take an owned task. Release never replays an old message.
4. The existing concierge worker polls every 10 seconds, reserves durable work, rechecks identity, contact permission, opt-outs, consent, exact sender, ownership, current file, channel, coverage and freshness. Unknown acceptance is quarantined. Only confirmed refusal permits bounded retries. A failed receipt restores attention. The first eligible send must start within 120 wall seconds. Measure actual acceptance independently. No automated calls.
5. The private host uses a restricted [MCP lifecycle](https://modelcontextprotocol.io/specification/2025-06-18/basic/lifecycle) and [tools](https://modelcontextprotocol.io/specification/2025-06-18/server/tools) over in-process JSON-RPC. It binds one checked event to one single-use mutation. A send session can read minimal status codes and the clean public resume URL. Incoming sessions can only record the already verified intent, hand off or request a call. No arguments, arbitrary addresses, URLs, free-form text, files, raw conversations or tool discovery outside that session. STOP runs directly in the authenticated suppression path before any model action.
6. MCP alone is a protocol. The default host chooses a deterministic program action and locally renders approved bilingual copy. No autonomous general-purpose model is running. Optional existing model ranking remains disabled and requires separate review. Only allowlisted program codes can be ranked. Do not add raw content, pricing, eligibility, underwriting, signature or consent tools.

The existing same-line SMS adapter remains gated. Android automation, unofficial WhatsApp and direct dial or SMS links that cannot establish the sender stay blocked. A connected private network does not establish SIM identity. Never start an inbox reader, fetch history, import media or forward an unrestricted inbound feed. Future official WhatsApp requires separately reviewed line coexistence, template, opt-in and reply-window enforcement. Use an independently reviewed private gateway package for device testing. Do not distribute relay code with this release.

## Events and extensions

| Source | Evidence and disposition |
| --- | --- |
| UltraFlex | Verified linked contact, optional consent, verified callback, current progress or submission |
| Authenticated funding portal and secure room | Matching customer or validated room PIN, matching bucket and original uploader message. No operator or vendor threads |
| Field Desk | Actual linked conversion or completed training-excluded handoff. Never an address book or unconverted prospect |
| Submitted review | Authoritative funding application, consented partner submission or complete public review receipt |
| Manual | Authorized responder on an eligible existing file, version zero, internal only |
| SMS | Existing authenticated provider ingress, canonical business line, unique verified contact, consent and provider event ID |
| Future official WhatsApp, Instagram, Facebook and TikTok | Disabled. Require a verified account and signed platform event, replay control, exact tenant and identity binding, channel-specific grants and policy review before writing a private inbound receipt. No identity joins on phone or name alone |

## On duty

Configure primary and backup coverage explicitly. Use a verified owner account in the primary roster and a supervisor in the roster for the 90-second wave. Active funding super admins can supervise. Loan executives must be rostered. Respect notification preferences. A restricted bell and scoped realtime invalidation are saved with the event. The dashboard also rechecks every 10 seconds and on reconnect. The scheduler checks escalations and staff push work every three seconds.

| Elapsed | Action if still outstanding |
| --- | --- |
| 0 | Primary staff bell and optional native alert. Add backup if nobody appears online during coverage |
| 60 | Backup team, including takeover eligibility |
| 90 | Configured supervisors or eligible team fallback |
| 120 | Mark missed and route to the authorized team |

After hours, keep internal bell visibility and elapsed wall time. No after-hours provider alerts or assistant sends. After downtime surface the current severity once. No burst of stale waves. Staff can review the secure file, use the re-verification link, take over, record work actually performed and close. A claim or opened link never records contact. A recorded callback proves a staff-reported attempt only. Log a two-way conversation separately.

## Activation and rollback

1. Review the combined migration head and CI, including temporary PostgreSQL migration and competing claims. Release backend first with `LEAD_RESPONSE_ENABLED=false`, `LEAD_RESPONSE_PUSH_ENABLED=false`. Keep all existing phone, automation, reminder and ranking approvals off. Release the compatible dashboard and mobile tap handlers separately. No historical enrollment.
2. With separate approval, configure `LEAD_RESPONSE_DUTY_IDS` and `LEAD_RESPONSE_BACKUP_IDS` as internal user UUID lists on a synthetic staging roster. Confirm active roles, notification preferences and coverage. Enable only the internal center with the existing concierge enabled. Validate event → bell → claim → callback → separate connection through Messages. Exercise stale claims, revoked access, missed deadlines and recovery.
3. Push stays off until a dedicated, consented staff endpoint, current native token, login and logout revocation, signing configuration and locked-screen behavior are verified. Only explicit `LEAD_RESPONSE_PUSH_DEVICE_IDS` user-UUID:device-UUID pairs are eligible. Expo and untyped APNs credentials are excluded. A shared, changed or unknown registration fails closed. No file identifiers, links or financial content on the lock screen. A provider acknowledgement does not prove display. On provider uncertainty check the durable bell and backup route. Never blindly replay a lease.
4. Watch the oldest open task, unclaimed and overdue counts, unavailable or uncertain alerts, pending age, stale sending leases and scheduler freshness. Check empty rosters, holds, preferences and expired device bindings before adjusting coverage. Report first-file p50/p90 and percentage within 120 seconds separately for human attempt and two-way conversation. Assistant acceptance uses first assistant eligibility. Callback completion uses explicit request time. Cumulative missed files use first acceptance, recorded callback or conversation. The open overdue count is current. Submission after contact requires a prior confirmed conversation.
5. Disable push and outbound automation first on all workers. Disable the center to stop enrollment, jobs and access. Keep suppression active. Preserve the event and consent ledgers, reconcile uncertain work, then roll application code back. The additive schema can remain. Only use a downgrade on disposable data or after an approved retention and backup review. File deletion cascades to response rows. Keep the established restricted retention and erasure process for staff notifications. Never export raw operational tables or device identifiers to advertising or model services.

## Local proof

Run `pytest -q app/tests/test_lead_response.py app/tests/test_response_tools.py app/tests/test_response_alerts.py app/tests/test_response_sources.py app/tests/test_response_postgres.py`. The private PostgreSQL tests require the existing Linux CI setting `QC_TEST_PRIVATE_POSTGRES=1`. Local acceptance and delivery timings use test adapters and simulated clocks only.
