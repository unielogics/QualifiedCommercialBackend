# CPA and tax-preparer partner workspace

New professional firm applications use `/public/partner-applications`; the existing foreclosure application alias remains compatible. Accounting practice approvals provision the unified Referral Partner role. Approval does not replace an existing client account or create a compensation entitlement. Individual Platform Access and company Referral Protection signatures remain required.

## Firm operations

The partner workspace has Files, Clients and Earnings. Firm administrators can manage their firm book, assignments, collaborators, prospects, follow-up dates and member handoff. Ordinary members see only their assigned or explicitly shared files. The immutable file-origin record is separate from current assignment. Prospect capture does not create a client room or bypass final application validation. A conversion runs the existing application creation workflow and preserves origin.

Legacy Real Estate Originator accounts retain their assigned book. They are not assigned a synthetic referral firm or silently promoted to a firm administrator.

## Client financial authority

Authority is recorded per financial profile with purpose, recipient, scopes, evidence reference, exact document hash when supplied, identity binding and optional expiry. Recording external evidence is attributed to the authenticated preparer. Secure-room acknowledgement is stored separately and identifies the room holder; it is not a claim of independently verified identity or the legal sufficiency of a tax-information consent. Client account, credit and banking authorization remain separate.

The financial preparation interface reuses canonical P&L, balance-sheet, debt, PFS and earnings-plan drafts. Partner mode withholds QC approval and goal-review controls. Read, preparation, upload and filing permissions remain separate. Expiry, identity change and revocation close the relevant data paths. Basic contact/navigation and room recovery remain available without exposing prior documents, AI history or private staff notes.

## Partner compensation operations

QC staff use **Partner operations** (`/admin/partner-compensation`) to review firm applications, configure agreements and record settlements. No common commission rate is seeded. Each firm/program agreement requires an exact signed PDF from its private firm agreement vault, staff eligibility and signed-document review, effective dates, percentage or flat amount, and the contracted calculation basis. This document vault is not linked to a client/profile room and has no client invitation or public share link. Administrators upload through the existing bucket workflow.

Projected partner income is distinct from QC origination earnings. Earned income uses current verified funding and, when contracted, actual collected QC fees. Exact package identity or a reviewed funding-to-obligation evidence binding is required; similar amounts/dates do not establish a match. A changed source version or financial cycle requires review. Effective agreement windows preserve the applicable historical rate. Reconciliation and settlement requests are idempotent and version-checked.

The payable ledger records earned amounts, external payments and explicit reversals. No route in this feature initiates an ACH or other money transfer. Payment entries require evidence reference, event date, reason and available earned balance; a ledger entry is not proof of a provider transfer performed by this application.

## Release ordering and validation

Apply migrations `0308_partner_workspace` then `0309_partner_client_authority` with the backend release before publishing the dependent dashboard and public onboarding pages. They add records; they do not backfill client consent, assign commission rates, approve agreements, or make payments.

Regression coverage includes actual ORM/ASGI file and firm isolation, legacy profile upload/write paths, signed authority and revocation, canonical form preparation with denied QC approvals, immutable origin, prospect conversion, exact collection binding, agreement effective dates, exact monetary precision, idempotent accrual/payment/reversal, and synthetic desktop/mobile browser journeys. Production verification should read only after rollout; do not create client grants, partner agreements or payments as a release smoke test.
