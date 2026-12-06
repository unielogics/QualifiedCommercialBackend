# Tax-season partner offer and reviewed local referrals

The `tax-season-2027` campaign is an explicit signed-agreement enrollment. Existing firms, agreements, fee overrides and paid entries are not migrated into it. The public offer is illustrative; neither a calculator result nor a client permission checkbox creates compensation eligibility.

## Origination-only compensation

Campaign agreements use `method: ratio`, `basis: qc_origination_fee`, `value: 0`, `share_numerator: 1`, `share_denominator: 3`, `campaign_key: tax-season-2027`, and `require_qc_collected: false`. The zero value is a percentage-field sentinel, not a waiver: the rational numerator is authoritative. Ratio inputs must be nonnegative and not exceed one. Only the final payable currency amount is rounded to cents. A $120,000 financing with an actual $4,800 QC origination charge yields $1,600. Consulting, lender/pass-through and other closing charges are excluded.

Forecasts read the current working origination charge. Accrual requires current verified funding, a hash-current signed campaign agreement effective for that funding, separate staff-reviewed firm professional/jurisdiction compensation eligibility, and exact-client purpose-specific disclosure/commission permission. Generic migration/room/financial authority does not qualify. The campaign does not wait for QC collection. Legacy agreement collection conditions remain unchanged.

The actual earned basis comes from the exact closed facility's retained terms and fee budget, or a staff-reviewed binding between the exact current funding confirmation, immutable same-profile fee obligation and its exact signed agreement PDF/hash. A working fee estimate or an arbitrary file in the client bucket cannot establish the earned basis. For this review, `GET /partner-workspace/leads/{id}/tax-campaign/closing-evidence` includes uncollected obligations. The prior collection-evidence endpoint retains its collection filter.

Existing per-file pricing endpoints support exact ratio exceptions and explicit reset to firm terms. Saving working pricing never writes money. An already-earned change requires the existing explicit, context/version-bound amendment action: it appends deltas and never reduces earnings below payments already recorded without an actual recorded payment reversal. First-earned funding cycle, beneficiary and original entries remain immutable. Current source corrections or a different cycle hold accrual and settlements for review.

## Payout timing

Payout is due three Federal Reserve Banks business days **after verified closing**, with confirmed funding required. The closing day is excluded. Saturday holidays do not close the preceding Friday; Sunday holidays observe Monday. The calendar source is <https://www.frbservices.org/about/holiday-schedules/>. Dates use America/New_York. An estimated close date cannot start the clock. If verified funding arrives after the calculated due date, the eligible unpaid amount is due immediately at verification.

The desk queue filters `payout_status=held|scheduled|due|paid` before pagination. It includes exact due/verified-close dates and explicit hold reasons. The scheduler calls `tax_partner_offers.due_alerts(db)` in a transaction every five minutes. It first drains at most 25 campaign files, oldest checked first, recording only initial eligible earned facts under deterministic source/version retry keys. These entries explicitly have a null system actor; an arbitrary staff member is never impersonated. Held files cannot starve later eligible files. The drain never applies pricing amendments, restores reversed earnings, changes legacy agreements or records settlements. Alerts are in-app only and deduplicated by payable/date/recipient. Settlement remains the existing staff-recorded external settlement process. These modules send no email/push/invitation and initiate no provider payment.

## Public configuration

`GET /public/partner-offers/tax-season-2027` uses public response schema version **2**. It exposes the timing policy, illustrative 30% funded assumption and $120,000 amount, and an allowlist of active public business programs. The campaign API exposes **no compensation split, QC fee default/cap, fee amount or internal underwriting rules**. The separate existing program-catalog API retains its existing contract.

Each program includes public amount/term bounds and published version, a `sample_financing_amount` in dollars, `sample_partner_earnings_cents`, and a nullable `earnings_model`. The model has `{kind: "proportional", partner_cents_numerator: string, financing_cents_denominator: string, rounding: "half_up"}`: it describes partner cents per financing cent only, without the underlying fee or agreement inputs. Calculate locally using exact integers: half-up(`financing_cents × partner_cents_numerator / financing_cents_denominator`). The default example is 160,000 partner cents for $120,000 of financing. The source rate and approved rational share are reduced server-side; neither is returned. Unpriced programs remain unavailable (`null` model/earnings), and an explicit zero remains known zero. Samples respect each program's public amount range.

This is a proportional partner-dollar **illustration**, rounded once to final cents. Actual signed client-charge rounding, agreement/file pricing, verified earning eligibility, accrual and settlement math are unchanged and remain authoritative. `schema_version` identifies the public DTO, while campaign `version` still identifies the actual offer template. The response model is an allowlist at every level, so accidental extra private service fields are stripped before JSON/RSC consumers receive them. Calculator inputs can stay entirely in the browser. The 30% assumption and monthly deposits do not establish funding eligibility or actual annual revenue.

Staff may append future/current offer-template versions with expected version and idempotency key. Global serialization prevents overlapping initial inserts. A template update does not alter existing signed firm agreements, per-file pricing or ledgers.

## Local tax-service referral network

Firm admins explicitly opt into service states/cities/ZIPs, specialties, credentials and availability. Staff separately reviews directory participation and compensation eligibility. The compensation review binds credentials, service-state jurisdictions and the professional/compensation/independent-engagement attestations. Changing those fields invalidates it; harmless availability/opt-in changes do not forfeit earned compensation.

The directory is staff-only. Staff creates a draft case for a genuine filing/transcript/tax-review need, then explicitly introduces it only after current client permission names the exact recipient firm. Incoming cases are visible only to that firm's active admin, not unrelated members/firms. Permission is checked again before acceptance and contact exposure. Revoked permission immediately withholds contact and case-summary content. Drafts are not visible to the recipient. Decisions/outcomes use expected version and idempotent actions with an audit trail.

Introduction never shares documents, grants client-room access, moves file ownership/attribution or promises lead volume. Tax-service engagements remain independent of funding. No automated contact is sent by these routes.

## Verification

Focused coverage: `app/tests/test_tax_partner_network.py`, `test_partner_file_compensation.py`, `test_partner_workspace.py`. Tests cover rational cents, public redaction, Federal Reserve observed holidays, late funding, source/hash/version changes, uncollected origination, amendment compatibility, firm/client eligibility, exact-recipient consent, cross-firm isolation and in-app-only alert deduplication. PostgreSQL row/advisory locks require the production database; SQLite tests validate state and query contracts, not concurrent PostgreSQL lock behavior.
