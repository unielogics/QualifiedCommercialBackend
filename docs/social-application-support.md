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
   link. This path has a separate switch and a one-day limit. It cannot access
   a file or invoke Claude. A verified, linked request about progress or the next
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
  period. It expires automatically. The application-link and Claude switches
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
