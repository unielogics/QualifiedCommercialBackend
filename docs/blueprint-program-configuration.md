# Blueprint calculation configuration

The public term calculators and the file's blueprint use `blueprint_programs`.
They never substitute the older resource calculator's illustrative rates,
coverage buffer, amortization or fee defaults.

In **Settings → Funding programs**, a program has separate published criteria
and commercial-terms versions. **Blueprint analysis** shows the capabilities of
those live versions. Editing or saving a draft does not change the live badge.
Save calculation settings as a commercial-terms draft, review them, then publish.

## Readiness

- **Green / ready:** every supported calculation capability is configured.
- **Yellow / partial:** screening is configured, but a calculation needs more
  policy or terms. A payment illustration can be configured while capacity is pending.
- **Red / setup required:** the program lacks usable, published screening rules.
- **Outside blueprint scope:** not a supported public business term program.

These statuses describe configuration, never a client's eligibility or missing
evidence. Missing client figures leave the corresponding result pending without
changing the program's badge. Unpublished or unsupported rules, future-effective
terms and expired index observations do not produce numeric ranges.

## Approved calculation policy

`FundingProgramCommercialTerms.analysis_config` is a versioned, nullable JSON
column. Null keeps calculations pending; migration 0313 supplies no lender rules.
Configuration is typed and validated by `FundingProgramAnalysisConfig`.

- Provide the lender policy source and the commercial terms' source/effective date.
- A level-payment calculation requires note interest; APR and factor pricing
  cannot substitute for a note rate.
- Fixed pricing uses the published minimum/maximum note rates. Indexed pricing
  requires the index name/value, observed date, approved validity-through date,
  and minimum/maximum margins. Totals assume that index stays unchanged.
- Choose the actual sizing method: debt-service coverage, a fraction of annual
  revenue, or the stricter result of both. Enter the exact minimum coverage ratio,
  revenue multiplier and debt-balance treatment required by that policy.
- Define eligible earnings and any permitted interest/depreciation/amortization
  add-backs. A missing permitted add-back remains unknown; zero must be explicit.
- A published annual EBITDA minimum still applies to revenue-based sizing.
- Specify all modeled fees, including fixed amounts and any QC fees. Explicit
  no-fee treatment is allowed only when it does not conflict with configured QC fees.

All public amounts are **gross note principal**. Monthly payments use that gross
principal. Net cash is separately calculated from the approved fee basis:

- Gross-principal fee basis: `net = principal × (1 − percentage) − fixed fees`.
- Net-proceeds fee basis: `net = (principal − fixed fees) ÷ (1 + percentage)`.

The fee treatment label records whether fees are deducted or financed; the
explicit fee basis controls the arithmetic and prevents ambiguous gross-up.
No existing debt payoff is assumed. Current debt service remains in coverage;
revenue-based balance subtraction occurs only when explicitly configured.

## Interfaces

- `POST /public/funding-programs/term-quote` illustrates a requested gross note
  amount using published payment configuration. It does not establish capacity.
- `build_blueprint_program_report(db, answers)` calculates conditional capacity,
  program results, missing client facts and configuration issues.
- `POST /public/resources/report` and term-resource capture use that same service;
  client-submitted rate/term/coverage overrides cannot change program calculations.
- `GET /admin/funding-programs/blueprint-health` reports sanitized configuration
  checks. It makes no provider calls and does not guarantee connectivity/delivery.

Answers support a complete annual period, revenue, reported profit, selected
add-backs and either detailed debts or the known total monthly debt payment.
Unknown debt is distinct from explicit zero. A prospective scenario uses the
same capability checks and preserves unknown/partial-period handling.

Each program result carries its criteria version, terms version and effective
date. Required earnings for a requested gross amount can be shown even when
current earnings are unknown, provided the debt and required calculation policy
are known. An amount outside published limits is flagged accordingly.

## Public mobile Playbook activation

Keep the launch switch off while configuring the Amplify site. AWS WAF must apply a
browser challenge and source-IP rate limits to the site's Playbook proxy POSTs for
start, resume, code requests, and code confirmation. The web proxy sends a server-only origin secret so the API can verify the
request came through the challenge. API
verification still enforces destination, resend, and attempt limits.

Set matching `BLUEPRINT_WAF_PROXY_SECRET` values in the site SSR and backend
runtime. Set `BLUEPRINT_WAF_SCRIPT_URL` to the Web ACL's AWS `challenge.js` URL
and register `BLUEPRINT_PLAID_REDIRECT_URI` with Plaid. Verify the WAF rule
actually challenges a request arriving without verified browser proof before
turning on `BLUEPRINT_MOBILE_ENABLED`. Settings → Connections shows configuration
status without exposing the secret.

## PDF branding

**Settings → Blueprint PDFs** owns `AppSettings.data.blueprint_branding` through
the existing audited settings API. Each PDF snapshots its branding. The actual
QC logo is bundled at `app/assets/qc-icon.svg`; no placeholder phone is generated.
Configuration health reports missing/invalid branding without changing saved PDFs.


## Product-specific bank inputs

Calculation versions can choose `revenue_basis: bank_deposits` with `sizing_method: revenue_percentage` (or combine it with DSCR). This uses eligible business deposits annualized from `bank_lookback_months` complete, consecutive closed calendar months of the selected operating account. It does not require reported tax earnings unless the program also enables DSCR or publishes an earnings minimum. Raw deposits require confirmed eligible amounts or explicit exclusions for non-revenue inflows; transfers and borrowed funds must not silently become revenue, EBITDA or tax profit.

`bank_checks` contains only the metrics selected by staff. Each enabled check has an approved minimum, maximum or both. Supported metrics are average monthly deposits/withdrawals, annualized eligible business deposits, calendar-day-weighted average daily balance, average ending balance, negative-balance days and NSF/overdraft counts. Unselected metrics do not request data or block a range. A missing selected metric keeps the range pending; an out-of-limit metric goes to manual review. An unset bound is different from an explicit zero. Incomplete checks may be saved as drafts; readiness shows why capacity remains pending. Payment-only quotes do not require bank evidence.

These choices version with the existing commercial-terms JSON configuration. No data migration or production policy defaults are introduced. Published eligibility checks remain separate and are never disabled by a calculation toggle. Staff should align those checks with the evidence the product actually uses.
