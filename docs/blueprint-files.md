# Blueprint Screening files

The term-loan path of `/business-funding-check` starts with English / Español, then saves a normal Screening file. It never records application submission or credit permission merely because a blueprint was started.

## Identity and lifecycle

One `PublicUnderwritingIntake`, `ApplicationProfile`, bucket and PIN room persist throughout the journey. File lifecycle is `screening`; the independent AI processing status starts at `collecting`. Contact delivery destinations and channel consent are recorded before financial collection. Every save uses an expected revision. Changing the file type is a staff action that retains evidence and history; actual application submission advances the converted file to Submitted.

## Client surfaces

The financial step combines tax upload/manual/later, optional Plaid, term-loan and more-than-two-MCA questions. Source suggestions require confirmation. Multiple bank accounts require an explicit operating-account choice. Bank deposits are never substituted for filed earnings. The existing portal exposes only blueprint tasks, source collection, report versions and authorized sharing.

## Programs and configuration

See `blueprint-program-configuration.md`. The public calculator and blueprint use the same versioned program engine. Unsupported or incomplete configuration leaves amounts pending. The administrative readiness view identifies program, integration, storage and branding prerequisites. No lender policies are inferred from marketing examples.

## PDF and delivery

Blueprint snapshots capture inputs, evidence identity, published program versions, language and branding. PDFs are private bucket files. The scheduler drains PDF work every 30 seconds; failed PDF attempts back off and can be retried explicitly. Owner delivery is idempotent per file. Accountant grants contain exactly one PDF with preview/download enabled and other permissions disabled. Grants expire after 14 days and can be revoked. Delivery claims and outbox records distinguish unsent work from uncertain provider handoffs; uncertain sends are not repeated automatically.

Branding lives in Settings → Blueprint PDFs. Defaults use the actual QC logo, 275 Huyler St, Hackensack, NJ 07606, support@qualifiedcommercial.com and +18623841951 (Text / WhatsApp). Preparation guides contain no client data. Samples are explicitly marked fictitious and can be regenerated using `scripts/render_blueprint_samples.py`.

## Release order

1. Deploy backend code and migrations 0313 then 0314.
2. Deploy dashboard portal, file lifecycle and settings changes.
3. Deploy the public site. `NEXT_PUBLIC_BLUEPRINT_FUNNEL_ENABLED=false` retains the legacy term flow; MCA/RBF flows remain separate.
4. Configure and publish approved program analysis models; verify readiness before enabling numeric estimates.
5. Check consented access/delivery in a controlled test file, then enable campaign traffic.

Local automated checks use mocked transports and provider responses. They do not establish live Plaid, SMS, email or storage availability. No production deployment is performed by the local validation scripts.
