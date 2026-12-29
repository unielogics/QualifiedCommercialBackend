# Application concierge operations

## Scope and data flow

Only staged 24-month UltraFlex applications can enroll. A verified mobile and the protected draft with a PIN unlock read-only guidance. An explicit request starts a conversation. Direct 3–5 year EZ Term recovery is a separate service. Its one-time email codes do not enroll a borrower in assistance.

1. The public router uses the existing origin, protected cookie, PIN, verification and active room checks. The client echoes the contact scope and monotonic conversation version. Other tabs must reload on a conflict. Phone, intake and profile cannot be selected in the payload.
2. `ai/concierge_progress.py` owns versioned program guidance. It checks current intake, profile, bucket, banking stage, saved milestones, distinct eligible uploads and current owner requirements. It returns allowlisted codes. No new bank retrieval, screening, document extraction, signing, consent or underwriting action occurs. The authenticated form alone explains the specific missing steps to the applicant.
3. `concierge/state.py` binds a keyed recipient digest to one intake. SMS and WhatsApp choices share a single atomic save. No choice grants marketing, final notices or voice automation. A separate explicit callback request also works without messaging permission. The global suppression list overrides both messaging grants, including on a new file. Repeated or ambiguous identities cannot initiate outreach.
4. `concierge/desk.py` exposes a restricted Funding queue to loan executives and super admins. Each row refers to the canonical file. Operators claim before acting, confirm completed calls and can refer a conversation to the shared urgent queue. No inbox bodies, contact exports or live-send routes exist here. Provider acceptance, carrier delivery, inbound response and a staff-attested callback are separate facts.
5. `concierge/worker.py` runs every ten seconds. Each tick handles up to twelve deadlines or inactivity checks and twelve sends. Reservation uses a separate committed transaction and skip-locked row selection. The final transaction checks draft, identity, recipient lock, current choices, global suppression, active file, coverage, channel and ownership. A confirmed refusal can retry after ten and twenty seconds, with at most three attempts. A timeout or expired sixty-second reservation requires reconciliation. An uncertain send never retries automatically. Delivery events require the original provider and reference. Restoring a dead letter only creates a supervised draft.
6. `concierge/channels.py` allows no automatic Android sends, arbitrary senders, number pools, personal WhatsApp integrations or autonomous voice. The existing guarded SMS service owns suppression and outbound ledger writes. The portal renders local approved wording. Optional Bedrock ranking receives only an enumerated phase, language, request category and fixed action choices. Unknown outputs fall back to safe wording. Human, sensitive, identity, terms and decision questions stay out of the model.
7. New products must supply their own authenticated record binding, current lifecycle and requirements adapter, localized guidance and disclosure revision, with tests for both access and suppression. No product is enrolled by a generic phone match.

## Disclosure record

`uf-assist-v1` covers application assistance and reminders only. Each preference event stores both choices, locale, disclosure version and UTC timestamp. The protected file and keyed recipient bind the record to its verified destination. Keep this historical version unchanged.

- EN choices are “Text me about my application via SMS” and “This number is on WhatsApp. Contact me there about my application.”
- EN disclosure is “I agree to receive application help and reminders from Qualified Commercial on the channels I select, including automated messages. No marketing. Optional, even if I apply. WhatsApp first if I select both. Frequency varies. Message and data rates may apply. Reply STOP to opt out.”
- ES choices are “Envíenme SMS sobre mi solicitud” and “Este número tiene WhatsApp. Contáctenme por ese medio sobre mi solicitud.”
- ES disclosure is “Acepto recibir ayuda y recordatorios sobre mi solicitud de Qualified Commercial por los canales que elija, incluidos mensajes automatizados. Sin publicidad. Es opcional, incluso si presento la solicitud. Si elijo ambos, se prioriza WhatsApp. La frecuencia varía. Pueden aplicarse tarifas de mensajes y datos. Responda STOP para cancelar.”

The two checkboxes start clear. Staff review and channel availability are disclosed alongside links to existing privacy and terms pages. Preserve all historical revisions if copy changes. No draft secrets, phone copies, raw inbound prompts, private message bodies, attachments or financial records belong in these tables. They follow the canonical protected intake's retention and physical deletion rules via cascading foreign keys. Archived files are inaccessible to the queue. The independent SMS suppression record survives the file.

## Operating defaults

| Environment variable | Default | Effect |
| --- | --- | --- |
| CONCIERGE_ENABLED | true | Portal, staff queue and worker. Set false to disable these without affecting OTP or the staged form. STOP remains independent. |
| CONCIERGE_AUTOMATION | false | Only new eligible events can become sendable. Enabling never backfills old drafts. |
| CONCIERGE_SMS_1951_APPROVED | false | Requires separate carrier and policy approval, the exact business line, signed callbacks, no pooled sender and production readiness. No fallback number. |
| CONCIERGE_ANDROID_INGRESS_APPROVED | false | Fresh, authenticated, command-only application metadata for the verified business device. Independent from outbound approval. |
| CONCIERGE_REMINDERS_APPROVED | false | Inactivity after 24 hours may create one supervised draft per file. Sending requires independent cadence approval. Resume cancels it. |
| CONCIERGE_BEDROCK | false | Optional on-demand staff action ranking through the existing Bedrock client. No customer prompts or tool execution. |

Leave the existing handset gateway stopped until the separate QCRelay privacy release, carrier scope, exact SIM, callback registration and device ownership are verified. Never test by fetching the inbox or attachments. A backend release cannot disable upstream polling or upstream logs. The legacy Android receiver no longer imports device conversations. It accepts suppression and existing delivery receipts. The scoped endpoint accepts authenticated, short-lived QC commands and receipts only. No optional command processing is active by default. STOP remains available even for ambiguous senders. An unavailable or unverified route stays blocked. For WhatsApp require separately approved official Business Platform coexistence on the same number, an approved initiation template, verified signed receipts, explicit consent and a customer-originated WhatsApp window for free-form replies. Do not pair the unofficial service or import history.

## Optional EC2 workload identity for private Claude drafts

`CONCIERGE_CLAUDE_ENABLED` and `CONCIERGE_CLAUDE_WIF_ENABLED` both default to false. This path ranks approved wording for staff only. It grants no messaging authority. A committed budget hold precedes the exchange. The worker checks the file, suppression, consent, staff ownership and hold again before inference. Neither token is stored. Budget health checks configuration only.

1. Obtain approval for the AWS account, workload isolation, Anthropic workspace, data scope and prepaid cycle before activation. Use an isolated EC2 instance profile with IMDSv2 required. Every workload able to access that profile shares its authority. Disable SDK debug logging, credential tracing and metadata proxies.
2. Have the AWS administrator verify [outbound identity federation](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_providers_outbound_policies.html). Only the worker role needs `sts:GetWebIdentityToken` on `*` with both `ForAllValues:StringEquals` on `sts:IdentityTokenAudience` equal to `https://api.anthropic.com` and `Null` on that key equal to `false`. Keep account federation management outside the worker. Require regional STS in us-east-1.
3. Follow [Anthropic's AWS setup](https://platform.claude.com/docs/en/manage-claude/wif-providers/aws). Bind the approved account issuer, audience and exact role to a restricted service account and workspace. Set the four `CONCIERGE_CLAUDE_WIF_` fields `FEDERATION_RULE_ID`, `ORGANIZATION_ID`, `SERVICE_ACCOUNT_ID` and `WORKSPACE_ID`. Remove `CONCIERGE_CLAUDE_API_KEY` from all sources. Mixed or incomplete configuration blocks drafts.
4. Verify migration 0351, the existing Response Center, and the approved `CONCIERGE_CLAUDE_START_AT`, `CONCIERGE_CLAUDE_EXPIRES_AT` and `CONCIERGE_CLAUDE_OPENING_CENTS` against the same cycle. Keep automation and Bedrock off. After approval only, enable WIF and then the draft worker. Test with synthetic staged consent and verify staff-only drafts and measured spend. A failed exchange never retries the event or switches credentials.

To roll back, disable both flags and restart all workers. Revoke the dedicated federation rule and worker role grant through their administrators. Allow issued tokens to expire. Preserve holds, hard stops and usage for reconciliation. Leave shared account federation settings unchanged.

## Staff and monitoring

Messages shows the count of pending and overdue response deadlines to authorized funding staff. Open Application concierge for current permission, urgency, assignment and the exact file. A deadline alert alone gives no permission to contact anyone.

One welcome event is created immediately on eligible opt-in. Its localized recovery link returns to normal authenticated access. It contains no applicant identifier, access token, private steps or marketing parameters. After authentication the applicant sees the current checklist and specific instructions in the secure form. A missing business confirmation appears before the banking step. Guidance refreshes after saved changes. No signed link or message bypasses OTP or the application PIN.

For a first SMS already sent manually on the authorized business line, the assigned operator can record the completed action once. The control is available only for a verified, active, SMS-only request with a pending deadline and no ambiguous attempt, reply, callback or prior response. This action has no outbound connection. The staff timestamp records the time logged. It counts in first response metrics independently of provider acceptance and delivery. A draft, assignment, escalation or canceled confirmation never counts. Check the activity log before any manual action, including after an interrupted browser request.

Open Messages → Application concierge. Verify the linked file and current contact permission before using the physical business line manually. Claim to pause automation. A request for a human remains assigned to staff until resolved or handed off. Confirm a completed callback only after it happened. Never count a draft, click or queue reservation as contact.

The deadline counts 120 staffed seconds using firm working hours, initially weekdays 09:00–18:00 Eastern when unconfigured. Outside coverage only the portal is immediate. An unanswered request becomes urgent and returns to the staff pool. Queue age, errors, replay count, paused state and transport readiness appear alongside the cohort. Investigate stalled work or a disconnected provider before any activation. The desk uses elapsed time from the first eligible request per intake to the first acceptance, recorded staff SMS or attested callback. Inbound metrics use each reply to the next response. Percentages include unanswered inquiries. Percentiles use answered inquiries. Submitted counts require an actual receipt and completions use submission after enrollment. Human review is a current queue count. No ad events or personal identifiers are exported.

## Release and rollback

Run `uv run pytest -q app/tests/test_concierge_api.py app/tests/test_concierge_progress.py app/tests/test_concierge_worker.py` with synthetic fixtures and check the single Alembic head. Merge the tested backend first. Check deployed image, schema and readiness before Dashboard and then QCWeb. Verify anonymous protected access is denied and check the public EN and ES pages without starting a file. Validate application and staff journeys only with synthetic fixtures.

For emergency pause set automation and optional integrations off. Set CONCIERGE_ENABLED=false to disable the desk and portal assistant as well. Keep inbound suppression available. Preserve the two additive tables and global suppression through any rollback. Never downgrade a populated production database. Revert frontend PRs first if rolling back the API. Keep the Android privacy gate in place or isolate the relay first. Test schema downgrade and re-upgrade only in a disposable database. Reconcile unknown sends against the original provider receipt before any further manual contact.
