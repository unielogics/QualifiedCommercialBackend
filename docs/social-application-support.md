# Inbound application assistance

This release is disabled by default. The owner reporting connector and the sample
receiver have no authority to enroll accounts, read an inbox or reply. Never
use sample app credentials or broaden a Page grant for production.

## Processing one request

1. Expose only the selected, authorized asset after provider review. The private
   edge must handle the provider verification challenge without recording its
   query string. Forward only the exact signed POST body and signature to the
   appropriate channel under `/api/v1/concierge/social/events/`. Disable body,
   header and query capture in proxies, tracing and error reporting. Never
   subscribe to history, contacts, attachments, unrelated Pages or ad events.
2. Authenticate exact bytes, asset, direction and timestamp. Read only a bounded
   signed payload. Derive local intent, a keyed receipt and a sender digest.
   The transient destination is never a model argument. Handle opt-outs before
   ordinary requests. A human echo pauses automation without claiming a call,
   delivery, staff identity or successful contact.
3. The protected UltraFlex draft owns the file. Read `concierge/social` after
   mobile verification and PIN entry. On explicit optional agreement, post
   scope, version, channel, locale, disclosure version and agreement to
   `social/pair`. Show the one-time command for at most five minutes. The
   applicant must send it privately from that account to the correct business.
   Never put this value in a URL, logs, analytics, persistent storage or a model.
   Pairing consumes the digest once and sends nothing. Revoke with
   `social/revoke` using a fresh version. Do not restore a suppressed sender
   by reissuing a code or by inferring an identity from a name or profile.
4. Only an explicit, allowlisted application question can get a public start
   link. A direct request for the Funding Playbook, including PLAYBOOK or GUÍA,
   can receive only that educational link. General program questions get
   a brief explanation without a link. Public replies have a separate switch
   and cannot access a file. By default, one local public answer is allowed
   per day. See the optional dialogue rules below. A verified, linked request about progress or the next
   step can use the existing bounded Claude action selector. Only status codes
   and approved options can cross that boundary. Render bilingual copy locally.
   Financial and ambiguous questions, human requests and exceptions go to
   authorized staff. Use the secure portal for documents and personal data.
5. Commit the receipt before dispatch. Lock the same sender, consent and file
   on each transition. Recheck the exact turn, coverage, suppression, active
   owner, application state, clock and budget before any external action.
   The response window is measured from provider event time. Leave room for
   the bounded send within 120 seconds. A provider acceptance is separate from
   delivery, a customer reply, a human attempt or a completed callback.

## Activation and evidence

### Operator rules for Messenger and Instagram

Treat a restriction, missing proof, failed native permission or provider rate
limit as a hold. Never retry, substitute accounts, reply through another channel
or send a DM based on a follow, reaction, view, comment or bare ad click. A
signed Instagram text reply to a Story counts only as an inbound message.
Discard its Story context without fetching media. Unrecognized formats,
attachments and other unsupported interactions cannot grant reply authority.

The [Meta Send API](https://developers.facebook.com/docs/messenger-platform/send-messages/)
describes the ordinary 24-hour window. Some first messages from eligible ads
can have a longer window under [Meta's Instagram changelog](https://developers.facebook.com/documentation/business-messaging/instagram-messaging/changelog/).
QC does not assume any exception. The sender must initiate a fresh message
and the two-minute service target must still be open. There is no automated
Human Agent tag, marketing tag, follow-up or paid fallback.

Use approved bilingual wording. Do not request, repeat or quote contact
details, birth dates, IDs, passwords, verification codes, income, balances,
statements, tax numbers, credit data or other private information in a DM.
Use the verified form for private work. Do not quote individualized rates,
amounts or terms, guarantee approval, collect a signature, create urgency
or make an eligibility decision. Route staff requests and exceptions without
reporting a completed call or delivery. Treat STOP as immediate withdrawal.

The social selector has separate fixed instructions. No customer chat is
used to train a model. Restrict tools to the signed turn. Provide Claude
only the allowlisted state projection and require a recognized action.
Compare the complete message to the local catalog again at the transport.

### Optional inbound conversation

- Leave `CONCIERGE_SOCIAL_DIALOGUE` off until credit and identity checks
  pass. It also requires `CONCIERGE_SOCIAL_APPLY`. With both enabled,
  the public model sees only the language, current and previous topic codes
  and approved phrase groups. It composes one sentence. Reject any result
  outside that language and topic. QC supplies the AI introduction and
  requested link. A timeout, invalid sentence or exhausted budget holds
  the response. Never forward a DM, name, profile, identifier or file.
- Every new turn requires a fresh signed request. An unlinked person can
  ask about the program, request a guide and ask to apply, in any order.
  A greeting is valid only at the start. Allow each topic at most once
  per rolling 24 hours and only after confirmed acceptance of the prior
  turn. Single-recipient pilots retain the one-answer limit. Replays,
  unresolved responses and staff ownership cannot trigger another reply.
- Disable dialogue to revert to one locally composed public reply per
  day. Switch the channel off to halt replies entirely. See the release
  checks below for the separate coverage and credit controls.

### Conversation beyond an application

Keep `CONCIERGE_SOCIAL_DISCOVERY` off until public replies, dialogue,
the model, asset access and ordinary customer scope have been reviewed.
This switch cannot extend a role pilot, connect a different channel or
start a conversation. It only recognizes direct text requests in supported
inbound messages. A follower count, a new follow, a reaction or a comment
never qualifies.

When an unlinked person says they followed, thank them and ask what
caught their interest. If they are planning a business, expanding, adding
equipment or inventory, or exploring a partnership, start with their goal.
Welcome a general introduction and help someone explore without pushing
an application. A thank-you ends naturally. Use one relevant question at
most. Never ask about personal circumstances, finances or contact details.
Only a direct guide or application request can produce its respective link.

Classification uses the complete message locally and passes only a topic
and language. The previous accepted topic supplies conversational context.
Every example still requires a distinct signed incoming event. Cap public
answers at eight distinct topics per rolling day, including the ordinary
public topics. Hold a repeated topic, an unrecognized question, a changed
authorization or a disputed delivery. Do not enroll the sender as a lead,
pair a file or infer interest in another channel from a public conversation.
Switch off discovery to close this path. Disable the channel to stop all
replies.

### Channel clearance

Bind each review to the exact assets in the encrypted settings. Use
`CONCIERGE_SOCIAL_MESSENGER_SCOPE` or `CONCIERGE_SOCIAL_INSTAGRAM_SCOPE`.
An empty, malformed or mismatched scope disallows replies and new linking.
For a controlled pilot the format is
`channel:app:page:asset:pilot:sender_digest:file_digest`.
For an approved single public Messenger demonstration, insert
`guide-only:` immediately before `pilot:`. Keep both digests, use a fictional
file, enable only the public answer and leave the model and dialogue off.
This narrower grant rejects all application access. Only a literal incoming
`PLAYBOOK` can get the English guide during the approved clearance. Verify
the authorized recipient independently and revoke the pilot after the test.
Opt-outs and staff takeover still apply. No sender can enroll by messaging.
Use the Page ID for the Messenger asset or the linked professional account
ID for the Instagram asset. Prepare one authorized test contact using
`Route.identity` and one verified synthetic intake using
`social_scope.file_digest` offline. Never auto-enroll an event, export
identifiers or record these values in logs. The pilot expires with the
channel check. Keep the provider limited to a test role throughout.

An authorized sender can request the public Playbook before linking a
file. The pilot still requires both digests. With dialogue off, the first
eligible English PLAYBOOK request uses fixed copy and the public guide
link. It makes no model request and reads no application. Further public
requests within the pilot cannot trigger a second answer. A file-specific
request still requires a verified link to the exact authorized test intake.

Do not enable customer scope until proof of the authorized pilot, explicit
customer activation approval, verified costs and platform review. The
separate production scope has the form `channel:app:page:asset:customers`.
Changing the asset, application or Page invalidates the prior scope.
Recheck official access before recording a new grant.

Honor independently authenticated opt-outs and staff pauses in deliveries
that also contain unsupported interactions. Quoted messages may withdraw
permission but cannot open a conversation or link an application. A staff
callback from a still-verified applicant can reach the internal queue
during a send hold. It is never permission for a different transport.
Revalidate pending work after identity exchange and before inference.
Preserve a provider hold if downstream lead accounting fails and reconcile
the affected receipt without sending again.

Verify the exact asset in the provider's native status screen. Record the
actual timezone-aware check time and a separate expiration for that channel
using `CONCIERGE_SOCIAL_MESSENGER_CHECKED_AT` and `CONCIERGE_SOCIAL_MESSENGER_CLEARED_UNTIL`,
or `CONCIERGE_SOCIAL_INSTAGRAM_CHECKED_AT` and `CONCIERGE_SOCIAL_INSTAGRAM_CLEARED_UNTIL`.
Leave unset if uncertain. Each grant lasts at most 24 hours from the check.
Earlier requests remain ineligible even if still fresh. An expected
end date, elapsed time or a valid OAuth token is insufficient to grant access.
Do not schedule automatic renewal. Remove the clearance immediately upon
a restriction. Keep the opt-out handler available under approved review
access without offering new account links.

Provider HTTP 401, 403 or 429 sets a channel-wide hold under a transaction lock
and requests one private owner bell. The same rule applies to recognized Graph
[permission, policy and session errors](https://developers.facebook.com/docs/graph-api/guides/error-handling/)
and [rate limits](https://developers.facebook.com/docs/graph-api/overview/rate-limiting/)
inside the provider response, including HTTP 400 with a retry hint.
Check the native account manually.
Do not reset the hold automatically or discard the table on rollback.
Resumption requires an authorized operational review of the specific control
row and renewed permissions. Never clear an applicant's suppression.

### Release checks

- `CONCIERGE_SOCIAL_INBOUND_AFTER_HOURS` defaults off. Enabling it
  allows only a verified, fresh Messenger or Instagram inquiry within the
  firm's inbound policy. A missing or ambiguous policy row or malformed
  schedule blocks the exception. A firm row without a schedule override
  uses the standard inbound policy. This switch never extends account
  clearance, staff coverage, other channels or reminder hours. Test signed
  requests overnight, during a hold and after clearance expires. Switch it
  off to restore the normal coverage check.
- Verify [identity and Max-only credit limits](application-concierge.md#max-credits-and-ec2-workload-identity)
  for the current grant and check the owner's 20% warning with fictional
  usage first. The estimate does not track outside consumers. A local budget
  cannot prevent an upstream billing fallback.

- Keep `CONCIERGE_SOCIAL_ENABLED` false until the integration is ready. The
  independent channel modes default to `off`. Use `review` first with a
  private role account and synthetic application. Never expose production data
  to a test app. Confirm unsigned and wrong-asset requests fail, no history is
  fetched, duplicate events are harmless and both language paths work.
- Use a dedicated protected digest key, the reviewed app's verification
  secret and approved asset identifiers. Store them privately. A key change
  requires a suppression continuity plan. Do not rotate to evade an opt-out.
  The owner alert requires an eligible primary admin with funding access, a
  duty assignment and enabled in-app bells. Check the native inbox if alerts
  are unavailable. Never infer a customer identity from the notification.
- Before either Meta channel is set to `live`, verify provider approval,
  asset-specific access, a dedicated Page credential, correct echo handling,
  human escalation and a no-charge service window. Require an independently
  approved, isolated credit-only inference identity, sufficient unexpired
  reservation budget and no paid overflow for the file-aware path. Set a short,
  timezone-aware `CONCIERGE_SOCIAL_VERIFIED_UNTIL` only for that verified
  period. It expires automatically. The public-answer and Claude switches
  are separate and default off. Test first with an explicitly authorized QA
  recipient. Never count a simulation as provider delivery.
- WhatsApp supports only `off` and future signed review. It has no send
  adapter. Do not pair a number, transfer an account, synchronize chats or
  register a provider on the strength of this code release. No SMS, calling,
  email, paid templates, marketing or inactivity campaigns are enabled here.

## Monitoring and rollback

Review counts and oldest age by channel and receipt state. Investigate
`unrouted`, repeated signature failures, stuck reservations and owner coverage
before expanding. The recovery job checks at most 16 overdue items per pass.
After 40 seconds, pre-send work goes to review and an interrupted send is
unknown. Check the native inbox before human action. Never auto-retry an
uncertain send. Never copy chat content, identifiers or secrets into alerts.
Terminal receipts age out after 30 days while recovery is running. Preserve
grants, suppression and staff holds. Existing file audit retention still applies.

For an immediate send stop, disable the reply switches and return Meta channels
to review on every instance, retaining signed opt-outs. Confirm no active
dispatch and reconcile any in-flight provider call. To isolate ingress,
unsubscribe at the provider, turn off the global switch and verify empty
unsigned probes return 404. Preserve the additive tables on application
rollback. Downgrade refuses to delete populated evidence. Test both an empty
migration and the populated guard before any database rollback.
