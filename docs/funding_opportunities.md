# Funding opportunity monitoring

The underwriting desk sees financial totals and funding opportunities together
in one column in the Files directory and Pipeline. Each row shows total monthly
debt obligations, total reported debt balance, annual EBITDA and DSCR without
opening the file. A persisted, advisory evaluation identifies files that
deserve another funding review. It does not approve a loan, change a pipeline
stage, send an investor message, or create financing.

Monthly responsibility includes every current active obligation, including a
loan deliberately excluded from the DSCR denominator. Total balance uses the
reported balance from the current accepted schedule, independently of payoff
quotes and estimated paydown. Each total requires complete, finite,
nonnegative amounts and a confirmed common currency. A partial total or an
unproven legacy source remains unavailable; zero is preserved when explicitly
supported. Tax-derived earnings and provisional ratios retain their estimate
labels. Pending, failed or stale results do not display old figures.

The saved `metrics` object includes `monthly_responsibility`,
`total_debt_balance`, their independent `*_complete` flags and shared
`debt_totals_currency`, `debt_totals_basis` and source context. The existing
`monthly_debt_service` remains the DSCR denominator. Version 2 of the evaluator
invalidates older summaries so the worker populates these figures without
additional per-row reads.

## Signals and evidence

- **Green — Review funding:** the current selected earnings source and accepted
  debt service support healthy coverage under the existing cockpit threshold,
  and at least one published, in-scope program passes screening without an
  unresolved review flag. This is a financial review opportunity; the closing
  package still needs its normal review.
- **Yellow — Improving coverage / Review needed:** comparable earnings or
  payment relief improved, or evidence, program screening, an estimated paydown
  or a conditional scenario warrants attention. The reason distinguishes these
  cases. Materially worsening combined earnings less debt service suppresses
  an improvement trigger even when one metric improved.
- **Neutral — Updating / Unavailable / Monitor coverage / Inactive:** evaluation
  is queued, failed, lacks sufficient evidence, establishes no opportunity, or
  belongs to an archived/funded file. Pending, failed and stale summaries never
  reuse a previous green signal.

The evaluator consumes `financial_cockpit`, `financial_authority`,
`validated_annual_pair` and published program screening. It does not call an AI
provider or calculate financial facts in a list request. Tax-derived earnings
retain their estimate label; bank cash-flow proxies and hypothetical financing
plans cannot establish green current EBITDA. Different entities, periods,
currencies or accounting bases establish a new baseline rather than a claim of
comparable financial improvement. With nonpositive earnings the comparison uses
payment relief and annual coverage shortfall, avoiding the reversed direction
of negative DSCR. Zero debt service produces an unavailable ratio, not infinity.

Versioned material-change rules currently recognize a comparable 0.10x DSCR
increase on positive earnings, annual earnings up at least 5% and $1,000, monthly
debt service down at least 5% and $100, or a meaningful reduction in the annual
coverage shortfall. Contractual debt service stays distinct from estimated
balance paydown and noncash credits.

## Refresh and activity

Accepted financial publications, source/calculation reviews, completed file
analysis, received documents, current debt schedule changes, advance changes,
bank account selection, payee links, balance dates, financial plans and readiness
updates enqueue the exact profile in the source transaction. Managed working
drafts do not replace accepted figures. Advisory failures do not reject an
authoritative user save. A bounded recovery pass catches missed hooks, policy
changes and time-based paydown estimates.

The worker drains at most ten files per minute; recovery scans at most one
hundred files every five minutes. Each file has an independently committed
evaluation, retry backoff and a locked generation counter. Readers batch the
saved summaries and check one shared program-policy fingerprint, suppressing
results from changed policies or evaluations older than two days. Recovery
queues policy changes promptly, independently of the normal daily age cutoff.

The first evaluation is a silent baseline. Subsequent meaningful positive
changes, including becoming a supported funding-review opportunity, receive a
New marker and deduplicated desk activity with a quiet period. No email, SMS or
push notification is sent. Identical financial inputs refresh the check time
without adding another historical revision.

## Access and API

Only Super Admin and Loan Executive users receive the summary or can read,
refresh and acknowledge a signal. Detail routes also apply the existing exact
profile access check. Acknowledgement uses the expected revision and rejects a
stale or queued result. It does not approve funding.

`GET /operator-files/funding-opportunities/{profile_id}` returns
`{summary, current, history}`. `POST .../refresh` queues a check and returns 202;
`POST .../review` accepts `{expected_revision}`. Both return the same detail
shape. History retains the evaluated metrics, source references and reasons.

The Files directory receives its summary directly, independently of the
Pipeline's capped collection. Its `opportunity_filter` applies before total and
pagination. The unavailable filter includes missing, unavailable and failed
evaluations. Pipeline applies the same filter contract to its loaded rows.

Migration: `0306_funding_opportunities` follows `0305_investor_loan_access`.
