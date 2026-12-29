# Read-only owner briefing

The Claude app can ask for an aggregate report through one Streamable HTTP tool, `qc_lead_briefing`. The `qc_morning_report` prompt describes a written briefing. This connector has no access to staff actions, provider credentials, the internal event executor, inboxes or arbitrary queries. Calling it does not invoke any model on the QC server. Claude usage and OAuth permissions belong to the connected account.

## What the numbers mean

- Choose `today`, `yesterday`, `last_24_hours` or `last_7_days`. The calendar uses America/New_York. The seven-day report includes today.
- New files count the first qualifying response clock per visible file. Reopened conversations remain activity. Historical periods stop at their end, even if a response arrives the next day. Archived and deletion-requested files are excluded from all periods.
- The combined two-minute measure counts the first provider acceptance, completed callback or confirmed conversation. The separate action counts can overlap. A staff claim, an attempt and a delivery receipt are different events. Unanswered clocks under 120 seconds at cutoff are pending. Percentiles cover responses only.
- Submission conversion excludes files already submitted at entry. Activity counts distinct files by event, including older files. The queue is always current. A source tag cannot establish inbox access or contact permission.
- Top-line counts are exact, including single outstanding callbacks. Source and queue-stage groups below five and small complements are suppressed. Percentiles below five responses are withheld. The briefing contains no file links, identifiers, contact details, private messages, financial values, UTM strings or document contents. A fixed link opens the staff queue behind QC sign-in.

## Release and sign-in

1. Ship with `OWNER_BRIEFING_MODE=off` (default). The resource and its path-specific discovery endpoint return 404. No schema or credential migration is needed.
2. Before a separate authorized preview, check cost, review existing OAuth clients and save current provider settings. Use the existing [Clerk OAuth provider](https://clerk.com/docs/guides/configure/auth-strategies/oauth/client-id-metadata-documents). Register the exact HTTPS resource ending in `/api/v1/owner/briefing/mcp` with audience binding. Require signed OAuth access tokens. Pre-register only [Claude's published client](https://claude.ai/oauth/mcp-oauth-client-metadata), with exact HTTPS callback, explicit consent, S256 PKCE, custom scope `qc:leads:read` and refresh access. Keep dynamic registration off. Restrict metadata clients to pre-registered clients before advertising support. Do not change other integrations, default scopes or tenant-wide access without review.
3. Use `preview` first. Check that the unauthenticated challenge points at `/.well-known/oauth-protected-resource/api/v1/owner/briefing/mcp` and that discovery advertises the exact resource and configured issuer. Neither endpoint trusts request host names. Preview verifies the owner's login but returns a fixed fictional report without reading any lead table.
4. In [Claude connectors](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp), add the resource URL, choose OAuth and Claude's OAuth client (CIMD). Sign in through QC as the designated owner. Decline any additional scopes. Never paste credentials into a chat. Ask for yesterday's two-minute results. Confirm it says fictional, ten new files and eight inside the target. Try asking it to send a text. The tool list must have only the aggregate read.
5. Before live access, confirm signature, audience, scope, client identity, revocation, owner role and duty checks against the real sign-in. Verify that the OAuth credential cannot sign in to the staff API. Review [Clerk token verification](https://clerk.com/docs/guides/configure/auth-strategies/oauth/verify-oauth-tokens) if a grant shape differs. Do not relax those checks to make a failed connection work. Get approval for sharing aggregate business counts with the authenticated Claude account before selecting `live`.
6. For [scheduled reports](https://support.claude.com/en/articles/13854387-schedule-recurring-tasks-in-claude-cowork), review the schedule and scope from the owner's Claude app. Configure only this read tool for unattended use. A task can wait if approval is needed. Test a scheduled run and verify the result in Claude. Keep urgent notifications on QC's independent response clock.

## Operations

The API checks the current unique primary account, active Funding superadmin role and duty assignment on every tool request. The OAuth resource is independent of dashboard sessions, including in development. It uses Clerk's signed JWT and current grant verification. Unsupported or revoked tokens get no report. The service records mode and period only. Never log Authorization, Clerk claims, report data or request bodies.

Limit per API process is 12 briefing reads and 90 signed credential checks per minute. A 429 calls for a pause. Report unavailability on timeout, failure or revoked grants. Never substitute zero or reuse an old report as current.

For immediate removal, revoke the grant in Clerk, disconnect the connector and stop its scheduled tasks. Return `OWNER_BRIEFING_MODE` to `off`, reload via the reviewed service workflow, and verify readiness plus 404 on both paths. Revert connector-specific provider settings only after checking dependencies. Existing staff notifications, marketing, customer messaging and model switches are independent.

Run `pytest -q app/tests/test_owner_briefing.py app/tests/test_concierge_reports.py`. CI also sets `QC_TEST_PRIVATE_POSTGRES=1` for the disposable socket-only regression. Use fictional data and mock identity verification during development.
