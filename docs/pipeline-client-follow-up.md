# Pipeline client follow-up

Opening a Working Capital or Funding Playbook review shows a staff-only sequence panel. Previewing the messages never enrolls an address. Use **Stop follow-up** when a client responds outside the platform, including replies to a separate mailbox or WhatsApp. A WhatsApp link opens an editable draft. No WhatsApp messages are sent by this service, and the link cannot confirm a conversation.

## Delivery

The production scheduler runs every minute. The first message is due 15 minutes after an eligible website request or opted-in Playbook enrollment. A second message is due two days after the first accepted send. The final message is due three days later. The worker spaces messages at least 24 hours away from recent marketing, resource or Playbook delivery. A completed Playbook changes the next message in the same sequence. A later submitted loan, recorded response, staff review, contact hold, stop or address change can prevent further delivery.

The Reply-To mailbox is the configured primary Super Admin. The WhatsApp destination is the support number in the Playbook branding settings. Each message uses a short staff-visible reference. Only a suitable public business label or program title goes into the WhatsApp draft. The message never carries room credentials, tax documents or bank details.

A Playbook requires recorded email opt-in and matching enrollment. Mobile sessions also require a confirmed email address. Working Capital requires the consent recorded for that specific request. Its follow-up does not subscribe anyone to marketing. Recipient unsubscribe uses a signed, address-scoped follow-up stop. GET only shows confirmation. POST also accepts one-click unsubscribe. Staff stop is file-specific.

## Operations

The migration creates an empty sequence table. No existing leads enter automatically. A scoped, authorized enrollment can call `pipeline_follow_up.enroll` after `load_case` and `reason` confirm eligibility. Repeating an enrollment never restarts a sequence. To pause, set `PIPELINE_CLIENT_FOLLOWUP_ENABLED=false`. Automatic delivery also respects the email marketing switch, suppression records and delivery readiness. Restart the worker after a configuration change.

The encrypted message history uses context `pipeline_follow_up`. A confirmed throttle retries with bounded delays. An uncertain handoff remains closed for investigation. Verify the SES ledger before considering any separate manual contact. The staff review alerts and their daily reminder operate independently.
