"""Production Arrangement economics, ported one-to-one from the design model.

Field names and covenant rows are taken verbatim from the two agreements:
Production Commitment (Schedules A, B, E) and Program Activation (Addendum A,
Schedules 1-5). The A.3 guideline supplies the derived operative requirements.

This module is pure: no database, no I/O, no clock. The router, the PDF
renderer and the frontend mirror all read the same `compute()` result, so the
number a client signs is never computed in a browser.

Shape of an ``arrangement`` (the editable form, stored as JSONB):

    flat snake_case keys for every text / number field (see FIELD_RULES),
    ``products``: {product_key: {on, cur_rate, cur_premium, rate, premium,
                                 repay, comm, admin, retention, term}},
    ``thresholds``: {threshold_key: operative override or ""} (Addendum A.2),
    ``evidence``: list[str] (multi-select).

``cur_rate`` / ``cur_premium`` are what the dealer runs today, verified on the
onsite review. ``rate`` / ``premium`` are what the program commits to. The
delta between them is the whole case for the arrangement.
"""

from __future__ import annotations

import hashlib
import json
import math
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from app.services.contact_safety import is_retired_phone

STAGE_ONE_TITLE = "Production Commitment and Capital Engagement Agreement"
STAGE_TWO_TITLE = "Program Activation and Production Agreement"
STAGE_ONE_DOCUMENT_KEY = "production_commitment_v1"
STAGE_TWO_DOCUMENT_KEY = "program_activation_v1"
DOCUMENT_VERSION = "2026-09-16-2"

PRODUCT_KEYS: tuple[str, ...] = ("vsc", "gap", "theft", "appearance", "key", "tire", "maint", "power")
PRODUCT_LABELS: dict[str, str] = {
    "vsc": "Vehicle service contracts",
    "gap": "GAP products",
    "theft": "Anti-theft products",
    "appearance": "Appearance protection",
    "key": "Key replacement",
    "tire": "Tire and wheel",
    "maint": "Maintenance products",
    "power": "Powertrain products",
}
PRIMARY_PRODUCT = "vsc"
PRODUCT_FIELDS: tuple[str, ...] = (
    "on", "cur_rate", "cur_premium", "rate", "premium", "repay", "comm", "admin", "retention", "term",
    # The fee stack behind `premium`: our base product cost, other fees that
    # leave, and our margin per contract. `premium` stays the field of record
    # (Schedule B, the diff, the proposal all read it); the workspace writes it
    # as base + admin + other + markup + repay, and an attention rule catches
    # the two disagreeing.
    "base", "other", "markup",
)
# Per-product economics a rep or a share link must not set: our cost and our
# margin. `DESK_ONLY_KEYS` covers top-level keys only; `products` is one key.
DESK_ONLY_PRODUCT_FIELDS: frozenset[str] = frozenset({"base", "other", "markup", "comm", "retention"})

# Addendum A.3 guideline: 85% monthly floor, 90% rolling three-month, 125%
# remittance coverage, 100% routing, fifth business day reporting.
A3_GUIDELINE: dict[str, Any] = {
    "monthly_floor_pct": 85,
    "rolling_three_month_pct": 90,
    "remittance_pct_of_debt_service": 125,
    "routing_pct": 100,
    "reporting_deadline": "Fifth business day",
}
THRESHOLD_KEYS: tuple[str, ...] = (
    "units", "vsc_count", "vsc_pen", "vsc_pen3", "vsc_gross", "total_gross", "debt_service", "remittance",
)
THRESHOLD_LABELS: dict[str, str] = {
    "units": "Minimum monthly retail units",
    "vsc_count": "Minimum monthly VSC count",
    "vsc_pen": "Minimum single-month VSC penetration",
    "vsc_pen3": "Minimum rolling 3-month VSC penetration",
    "vsc_gross": "Minimum monthly VSC gross",
    "total_gross": "Minimum total monthly Covered Product gross",
    "debt_service": "Monthly program coverage amount",
    "remittance": "Fixed minimum Eligible Net Remittance",
}
SPREAD_FLOOR_POINTS = 3.0

STEPS: tuple[tuple[str, str, str], ...] = (
    ("parties", "Parties to the agreement", "Dealer, sponsor and relationship manager, exactly as they print on both agreements."),
    ("lot", "The lot and the verified baseline", "What the dealer has on the ground today, and the trailing production the thresholds are derived from."),
    ("products", "Covered products and attachment rates", "Which products carry a commitment, how often they attach, and what each contract is worth."),
    ("advance", "Advance and programme cost", "What the dealer is asking for, what the programme actually costs to run, and whether the deal clears."),
    ("buildout", "Policy buildout", "Whether the policies support the monthly program coverage target, and any remaining coverage shortfall."),
    ("thresholds", "Operative thresholds", "The exact figures that become enforceable at activation."),
    ("shortfall", "Shortfall billing and cure", "What happens in a month when production comes in light."),
    ("funding", "Funding facility — Schedule 1", "The facility as funded: party, amounts, dates, accounts and use of funds, from the term sheet."),
    ("disclosures", "Compensation and relationships — Schedules 2–4", "The relationship manager's compensation category, every disclosed fee, and the protected and preexisting funding relationships."),
    ("projection", "Repayment and earnout timeline", "How repayment, commissions and reserves build over the life of the deal."),
    ("preview", "Contract preview", "What prints on the agreement as it stands right now."),
    ("send", "Send and signatures", "Both stages, who has signed, and what is blocking the next one."),
)
STEP_LABELS: dict[str, str] = {
    "parties": "Parties", "lot": "Lot and baseline", "products": "Products and attachment",
    "advance": "Advance and programme cost", "buildout": "Policy buildout", "thresholds": "Operative thresholds",
    "shortfall": "Shortfall and cure", "funding": "Funding facility", "disclosures": "Compensation and relationships",
    "projection": "Projection", "preview": "Contract preview", "send": "Send and signatures",
}
STEP_STAGES: dict[str, tuple[int, ...]] = {
    "parties": (1, 2), "lot": (1, 2), "products": (1, 2), "advance": (1, 2), "buildout": (1, 2),
    "thresholds": (1, 2), "shortfall": (1, 2), "funding": (2,), "disclosures": (2,),
    "projection": (1, 2), "preview": (1, 2), "send": (1, 2),
}


def steps_for(stage: int) -> list[tuple[str, str, str]]:
    return [s for s in STEPS if stage in STEP_STAGES.get(s[0], (1, 2))]

FieldKind = Literal["text", "number", "date", "email", "phone", "select", "multiselect", "textarea", "rows", "money_group", "lines"]
RequiredFor = Literal["presentation", "stage_one", "stage_two", "never"]


@dataclass(frozen=True)
class FieldRule:
    key: str
    step: str
    label: str
    kind: FieldKind = "text"
    required_for: RequiredFor = "never"
    non_zero: bool = False
    title: str = ""
    detail: str = ""
    hint: str = ""
    always: str = ""
    options: tuple[str, ...] = ()
    # Tabular kinds ("rows", "lines"): the columns each row carries, as
    # (key, "text" | "number"); the most rows kept; the labels a blank
    # arrangement starts with.
    columns: tuple[tuple[str, str], ...] = ()
    max_rows: int = 0
    seed_labels: tuple[str, ...] = ()

    @property
    def required(self) -> bool:
        return self.required_for != "never"


ENTITY_TYPES: tuple[str, ...] = (
    "Limited liability company", "Corporation", "S corporation", "Limited partnership",
    "Limited liability partnership", "Sole proprietorship", "Trust", "Other",
)
FACILITY_TYPES: tuple[str, ...] = (
    "Dealer capital advance", "Commission advance", "Revolving commission line", "Term advance", "Hybrid",
)
EVIDENCE_OPTIONS: tuple[str, ...] = (
    "DMS unit reports", "F&I production reports", "Sponsor production reports", "Sponsor remittance statements",
    "Bank statements (Plaid)", "Bank statements (uploaded)", "Tax returns", "Dealer attestation",
)
CADENCES: tuple[str, ...] = ("month", "quarter", "balance")
ADJUSTMENTS: tuple[str, ...] = ("none", "bps", "rate")
SIZING_MODES: tuple[str, ...] = ("backsolve", "fixed")
BUILDOUT_MODES: tuple[str, ...] = ("reverse", "forward")
FUNDING_PARTIES: tuple[str, ...] = ("Sponsor", "Qualified Commercial LLC", "Lender")
TERM_OPTIONS: tuple[int, ...] = (12, 18, 24, 36)
# Checkbox groups on the agreements (slug, label as printed).
PROGRAM_SUPPORT_OPTIONS: tuple[tuple[str, str], ...] = (
    ("application_packaging", "Application and packaging support"), ("reporting_technology", "Reporting technology"),
    ("ongoing_monitoring", "Ongoing monitoring"), ("first_risk_reserve", "First-risk or reserve support"),
    ("capital_health", "Capital Health Services"), ("controlled_account", "Controlled-account support"),
    ("product_admin_platform", "Product-administration platform"), ("preferential_economics", "Preferential program economics"),
    ("other", "Other"),
)
RM_COMP_OPTIONS: tuple[tuple[str, str], ...] = (
    ("salary", "Salary"), ("fixed_recurring", "Fixed recurring account-management compensation"),
    ("hourly", "Hourly compensation"), ("disclosed_product", "Disclosed Covered Product sales or servicing compensation"),
    ("fixed_implementation", "Fixed implementation compensation for documented services"), ("other", "Other lawful compensation"),
)
SBA_OPTIONS: tuple[str, ...] = ("Not an SBA transaction", "SBA transaction; required SBA compensation documentation attached")
YES_NO: tuple[str, ...] = ("No", "Yes")
USE_OF_FUNDS_KEYS: tuple[tuple[str, str], ...] = (
    ("inventory", "Inventory"), ("debt_payoff", "Debt payoff"), ("working_capital", "Working capital allocation"),
    ("equipment", "Equipment"), ("real_estate", "Real estate"), ("program_implementation", "Program implementation"),
    ("other", "Other approved purpose"),
)
OWNER_FIELDS: tuple[str, ...] = ("name", "pct", "title", "email", "phone", "auth")
MAX_OWNERS = 5
OWNER_COLUMNS: tuple[tuple[str, str], ...] = tuple((f, "number" if f == "pct" else "text") for f in OWNER_FIELDS)
# Where the loan goes: a breakdown of the requested amount, free-form. Not
# Schedule 1's use of funds (that is the fixed split of the *funded* amount at
# stage two); this is what the dealer says the money is for, at stage one, and
# it prints on the proposal and nowhere contractual.
PROCEEDS_COLUMNS: tuple[tuple[str, str], ...] = (("label", "text"), ("amount", "number"), ("note", "text"))
PROCEEDS_SEED: tuple[str, ...] = ("New working capital", "Previous contract repayment")
MAX_PROCEEDS = 8

# Ported from the design's textField / numField opts. `required_for` "stage_one"
# is the design's `required: true`; "stage_two" is its `required: s.s1.sponsor
# !== ""` (the activation certificate). "presentation" fields gate the client
# PDF before the agreement stage.
FIELD_RULES: tuple[FieldRule, ...] = (
    # ---- parties ----
    FieldRule("dealer_name", "parties", "Dealer full legal name", required_for="presentation",
              title="Dealer legal name is blank", detail="Every schedule prints the dealer's full legal name."),
    FieldRule("dealer_state", "parties", "Dealer state of formation", kind="select", required_for="stage_one",
              title="Dealer state of formation is blank", detail="Needed on the parties block of both agreements."),
    FieldRule("dealer_entity", "parties", "Dealer entity type", kind="select", required_for="stage_one",
              title="Dealer entity type is blank", detail="Needed on the parties block of both agreements.",
              options=ENTITY_TYPES),
    FieldRule("dealer_dba", "parties", "Dealer DBA"),
    FieldRule("dealer_address", "parties", "Dealer address", required_for="stage_one",
              title="Dealer address is blank", detail="Formal notice cannot be served without it."),
    FieldRule("dealer_signer_name", "parties", "Dealer authorized signer", required_for="stage_one",
              title="Dealer authorized signer is blank",
              detail="The signer's full legal name is what the client must type to sign.",
              always="The person who signs for the dealer"),
    FieldRule("dealer_signer_title", "parties", "Dealer signer title", required_for="stage_one",
              title="Dealer signer title is blank", detail="Prints under the dealer's signature block."),
    FieldRule("sponsor_name", "parties", "Sponsor full legal name", kind="select", required_for="presentation",
              title="Sponsor legal name is blank",
              detail="The sponsor is the entity that administers the products, and it must hold a signed "
                     "Strategic Referral, Capital Advisory and Business Relationship Protection Agreement."),
    FieldRule("sponsor_state", "parties", "Sponsor state of formation", kind="select", required_for="stage_one",
              title="Sponsor state of formation is blank", detail="Needed on the parties block."),
    FieldRule("sponsor_entity", "parties", "Sponsor entity type", kind="select", required_for="stage_one",
              title="Sponsor entity type is blank", detail="Needed on the parties block.", options=ENTITY_TYPES),
    FieldRule("sponsor_address", "parties", "Sponsor principal address"),
    FieldRule("sponsor_platform", "parties", "Sponsor platform", required_for="stage_one",
              title="Sponsor platform is blank", detail="Schedule A names the platform the products are administered on.",
              always="The administration platform named on Schedule A"),
    FieldRule("sponsor_email", "parties", "Sponsor notice email", kind="email", required_for="stage_one",
              title="Sponsor notice email is blank", detail="Notice under both agreements is served by confirmed email."),
    FieldRule("rm_name", "parties", "Relationship manager", required_for="presentation",
              title="Relationship manager is blank", detail="Schedule 2 names the manager and their compensation category."),
    FieldRule("rm_employer", "parties", "Relationship manager employer", required_for="stage_one",
              title="Relationship manager employer is blank", detail="Schedule 2 names the manager's employer."),
    FieldRule("rm_user_id", "parties", "Relationship manager (team member)",
              hint="Set when the relationship manager is picked from the team list; matches the signature on file."),
    FieldRule("rm_email", "parties", "Relationship manager email", kind="email", required_for="stage_one",
              title="Relationship manager email is blank", detail="Schedule 2 needs a notice address for the manager."),
    FieldRule("rm_phone", "parties", "Relationship manager phone", kind="phone", required_for="stage_one",
              title="Relationship manager phone is blank",
              detail="Schedule 2 needs a phone number for the manager. Pick them from the team list, or ask them to add one under Profile → Your contact details.",
              hint="Set once on the person's profile; it arrives with the pick"),
    # ---- lot and baseline ----
    FieldRule("lot_units", "lot", "Vehicles in the lot", kind="number", required_for="presentation", non_zero=True,
              title="Vehicles in the lot is blank", detail="The lot count anchors the whole baseline.",
              always="Counted on the onsite review"),
    FieldRule("avg_cost", "lot", "Average cost of car", kind="number", required_for="presentation", non_zero=True,
              title="Average cost of car is blank", detail="Needed to value the lot and sanity-check the advance.",
              always="Average acquisition cost, not retail price"),
    FieldRule("monthly_units", "lot", "Average monthly retail units", kind="number", required_for="presentation",
              non_zero=True, title="Average monthly retail units is blank",
              detail="Every attachment rate is a percentage of this number.", always="Trailing twelve-month average"),
    FieldRule("cancels", "lot", "Cancellations per month", kind="number"),
    FieldRule("chargebacks", "lot", "Chargebacks per month", kind="number"),
    FieldRule("base_from", "lot", "Baseline from", kind="date", required_for="presentation",
              title="Baseline period is blank", detail="Addendum A.1 requires a baseline from and through date."),
    FieldRule("base_through", "lot", "Baseline through", kind="date", required_for="presentation",
              title="Baseline period end is blank", detail="Addendum A.1 requires a baseline from and through date."),
    FieldRule("evidence", "lot", "Evidence relied upon", kind="multiselect", required_for="presentation",
              title="Evidence relied upon is blank",
              detail="The baseline must be supported by DMS records, sponsor reports, bank records or product reports.",
              always="DMS records, sponsor reports, bank records, product reports", options=EVIDENCE_OPTIONS),
    FieldRule("seasonality", "lot", "Seasonality", kind="textarea"),
    # ---- advance and programme cost ----
    FieldRule("requested", "advance", "Requested amount", kind="number", required_for="presentation", non_zero=True,
              title="Requested amount is blank", detail="Schedule A prints the requested facility amount.",
              always="What the dealer is asking for"),
    FieldRule("min_activation", "advance", "Minimum activation amount", kind="number", required_for="presentation",
              non_zero=True, title="Minimum activation amount is blank",
              detail="No partial advance below this amount activates the agreement.",
              always="No partial advance below this activates"),
    FieldRule("facility_type", "advance", "Requested facility type", kind="select", required_for="presentation",
              title="Requested facility type is blank", detail="Schedule A prints the requested facility type.",
              options=FACILITY_TYPES),
    FieldRule("proceeds", "advance", "Where the loan goes", kind="lines",
              hint="What the requested amount is for. It prints on the dealer proposal, not on the agreement.",
              columns=PROCEEDS_COLUMNS, max_rows=MAX_PROCEEDS, seed_labels=PROCEEDS_SEED),
    FieldRule("term", "advance", "Term (months)", kind="number", required_for="presentation", non_zero=True,
              title="Term is blank", detail="The repayment term drives the whole projection."),
    FieldRule("dealer_cof", "advance", "Dealer cost of funds (%)", kind="number", required_for="presentation",
              non_zero=True, title="Dealer cost of funds is blank",
              detail="Priced on the dealer's credit profile and negotiated directly.",
              always="Negotiated with the dealer on their credit profile"),
    FieldRule("exclusivity", "advance", "Exclusivity window (days)", kind="number", required_for="never",
              non_zero=True, title="Exclusivity window is blank",
              detail="Schedule A prints the exclusivity window in days from written approval."),
    FieldRule("bank_cof", "advance", "Bank cost of funds (%)", kind="number",
              always="Near zero — we lend against a bank line"),
    FieldRule("orig_cost", "advance", "Origination and underwriting", kind="number", required_for="presentation",
              non_zero=True, title="Origination and underwriting cost is blank",
              detail="Without the real cost of writing the deal there is no spread to test it against.",
              always="One-time, carried against the whole term"),
    FieldRule("prof_fees", "advance", "Consulting and professional fees", kind="number", required_for="presentation",
              non_zero=True, title="Consulting and professional fees are blank",
              detail="This is the largest cost line on the programme and it cannot be left out of the spread.",
              always="Legal, advisory, onsite review"),
    FieldRule("mgmt_fee", "advance", "Programme management (monthly)", kind="number"),
    FieldRule("loss_prov", "advance", "Loss provision (%)", kind="number"),
    FieldRule("fund_target", "buildout", "Share of payment policies should fund (%)", kind="number"),
    # ---- the desk's financial plan on the file: original, modification, impact ----
    # Prefilled from the financial cockpit, never typed: what the desk changed
    # (payoffs, add-backs, overrides, the new loan) and what it does to the
    # figures. Desk-only by step; refreshed on every prefill.
    FieldRule("plan_dscr_before", "advance", "Debt service coverage, original", kind="number"),
    FieldRule("plan_dscr_after", "advance", "Debt service coverage, with the plan", kind="number"),
    FieldRule("plan_dscr_basis", "advance", "Coverage basis"),
    FieldRule("plan_income_before", "advance", "Income available for debt service, original (a year)", kind="number"),
    FieldRule("plan_income_after", "advance", "Income available for debt service, with the plan (a year)", kind="number"),
    FieldRule("plan_debt_service_before", "advance", "Debt service, original (a month)", kind="number"),
    FieldRule("plan_debt_service_after", "advance", "Debt service, with the plan (a month)", kind="number"),
    FieldRule("plan_net_cash_before", "advance", "Net cash flow, original (a month)", kind="number"),
    FieldRule("plan_net_cash_after", "advance", "Net cash flow, with the plan (a month)", kind="number"),
    FieldRule("plan_ending_before", "advance", "Ending balance, original (last month)", kind="number"),
    FieldRule("plan_ending_after", "advance", "Ending balance, with the plan (last month)", kind="number"),
    FieldRule("plan_loan", "advance", "New loan in the plan"),
    FieldRule("plan_modifications", "advance", "What the plan changes", kind="textarea"),
    FieldRule("plan_note", "advance", "Plan note"),
    FieldRule("plan_as_of", "advance", "Plan figures as of"),
    FieldRule("debt_service", "advance", "Monthly program coverage amount", kind="number", required_for="presentation",
              non_zero=True, title="Monthly program coverage is not set",
              detail="The minimum remittance covenant is 125% of the program coverage amount — it cannot be derived until this is filled.",
              always="Sets the 125% remittance covenant"),
    FieldRule("sizing", "advance", "Advance sizing", kind="select", options=SIZING_MODES),
    FieldRule("buildout_mode", "buildout", "Buildout mode", kind="select", options=BUILDOUT_MODES),
    # ---- shortfall and cure ----
    FieldRule("cadence", "shortfall", "Shortfall billing cadence", kind="select", options=CADENCES),
    FieldRule("cure_days", "shortfall", "Shortage cure period (business days)", kind="number",
              required_for="stage_one", non_zero=True, title="Shortage cure period is blank",
              detail="Addendum A.6 needs a number of business days.", always="Business days after notice"),
    FieldRule("corrective", "shortfall", "Corrective period", required_for="stage_one",
              title="Corrective period is blank", detail="Addendum A.6 names the period a shortage must be corrected in."),
    FieldRule("adj", "shortfall", "Program rate adjustment", kind="select", options=ADJUSTMENTS),
    FieldRule("adj_value", "shortfall", "Adjustment value", kind="number"),
    FieldRule("exclusions", "shortfall", "Approved exclusions", kind="textarea"),
    # ---- stage two: funding facility (Schedule 1) and activation certificate (Schedule 5) ----
    FieldRule("funding_party", "funding", "Funding party", kind="select", required_for="stage_two",
              title="Funding party is blank",
              detail="The activation certificate has to name the entity that advanced the capital.",
              options=FUNDING_PARTIES),
    FieldRule("funding_date", "funding", "Actual funding date", kind="date", required_for="stage_two",
              title="Actual funding date is blank",
              detail="Stage two cannot be executed until actual funding has occurred."),
    FieldRule("funded_amount", "funding", "Funded amount", kind="number", required_for="stage_two", non_zero=True,
              title="Funded amount is blank", detail="The certificate records the amount actually disbursed and cleared."),
    FieldRule("commencement", "funding", "Production commencement date", kind="date", required_for="stage_two",
              title="Production commencement date is blank", detail="Addendum A names the commencement date."),
    FieldRule("activation_date", "funding", "Activation date", kind="date", required_for="stage_two",
              title="Activation date is blank", detail="May not be earlier than actual funding.",
              always="May not be earlier than actual funding"),
    FieldRule("maturity", "funding", "Original maturity date", kind="date", required_for="stage_two",
              title="Original maturity date is blank", detail="The activation certificate records the maturity."),
    FieldRule("funding_party_name", "funding", "Funding party legal name", required_for="stage_two",
              title="Funding party legal name is blank", detail="Schedule 1 and the activation certificate name the entity that advanced the capital."),
    FieldRule("funding_docs_executed_date", "funding", "Final funding documents executed on", kind="date", required_for="stage_two",
              title="Funding documents date is blank", detail="Certificate line 1: the date the final Funding Documents were executed."),
    FieldRule("controlled_account", "funding", "Controlled account", required_for="stage_two",
              title="Controlled account is blank", detail="Schedule 1 names the controlled or remittance account."),
    FieldRule("ach_account", "funding", "ACH account", required_for="stage_two",
              title="ACH account is blank", detail="Schedule 1 names the ACH true-up account."),
    FieldRule("use_of_funds", "funding", "Approved use of funds", kind="money_group", required_for="stage_two",
              title="Use of funds is blank", detail="Schedule 1 allocates the funded amount across approved purposes."),
    FieldRule("program_support", "funding", "Program support provided", kind="multiselect",
              options=tuple(k for k, _ in PROGRAM_SUPPORT_OPTIONS)),
    FieldRule("program_support_other", "funding", "Other program support"),
    FieldRule("fp_joinder", "funding", "Funding Party joinder", kind="select", options=("no", "yes")),
    # ---- stage two: identity and owners (§9.1, §9.2) ----
    FieldRule("identity_formation_date", "parties", "Formation date", kind="date", required_for="stage_two",
              title="Formation date is blank", detail="§9.1 requires the dealer's formation date."),
    FieldRule("identity_ein", "parties", "EIN", required_for="stage_two", title="EIN is blank", detail="§9.1 requires the EIN."),
    FieldRule("identity_naics", "parties", "NAICS (6-digit)", required_for="stage_two",
              title="NAICS is blank", detail="§9.1 requires the exact six-digit NAICS activity."),
    FieldRule("identity_license", "parties", "Dealer license no."),
    FieldRule("identity_website", "parties", "Website"),
    FieldRule("owners", "parties", "Ownership schedule", kind="rows", required_for="stage_two",
              title="Ownership schedule is blank", detail="§9.2 requires every owner, totalling exactly 100.00%.",
              columns=OWNER_COLUMNS, max_rows=MAX_OWNERS),
    FieldRule("dealer_notice_email", "parties", "Dealer notice email", kind="email", required_for="stage_two",
              title="Dealer notice email is blank", detail="Formal notice is served by confirmed email."),
    FieldRule("written_approval_date", "advance", "Written approval date", kind="date"),
    FieldRule("outside_funding_date", "advance", "Outside funding date", kind="date"),
    # ---- stage two: thresholds §9.5 / §10.7 and A.5 exclusions ----
    FieldRule("audit_discrepancy_threshold", "thresholds", "Audit discrepancy threshold (%)", kind="number",
              required_for="stage_two", non_zero=True, title="Audit discrepancy threshold is blank",
              detail="§9.5: the reporting discrepancy that triggers audit-cost reimbursement (suggested 5%)."),
    FieldRule("review_threshold", "thresholds", "Right-of-first-review threshold", kind="number",
              required_for="stage_two", non_zero=True, title="Review threshold is blank",
              detail="§10.7: new business-purpose financing above this amount is offered to Qualified Commercial for review first."),
    FieldRule("exclusion_1", "shortfall", "Approved exclusion 1"),
    FieldRule("exclusion_2", "shortfall", "Approved exclusion 2"),
    FieldRule("exclusion_3", "shortfall", "Approved exclusion 3"),
    # ---- stage two: Schedules 2–4 ----
    FieldRule("rm_comp_categories", "disclosures", "Relationship manager compensation category", kind="multiselect",
              required_for="stage_two", title="Relationship manager compensation category is blank",
              detail="Schedule 2 names the compensation category; bank points and lender commissions are prohibited.",
              options=tuple(k for k, _ in RM_COMP_OPTIONS)),
    FieldRule("rm_comp_other", "disclosures", "Other lawful compensation"),
    FieldRule("comp_fp_qc_amount", "disclosures", "Funding Party → Qualified Commercial (amount or formula)"),
    FieldRule("comp_fp_qc_purpose", "disclosures", "Funding Party → Qualified Commercial (purpose)"),
    FieldRule("comp_fp_sponsor_amount", "disclosures", "Funding Party → Sponsor (amount or formula)"),
    FieldRule("comp_fp_sponsor_purpose", "disclosures", "Funding Party → Sponsor (purpose)"),
    FieldRule("comp_dealer_qc_amount", "disclosures", "Dealer → Qualified Commercial post-funding (amount or formula)"),
    FieldRule("comp_dealer_qc_purpose", "disclosures", "Dealer → Qualified Commercial post-funding (purpose)"),
    FieldRule("comp_dealer_sponsor_amount", "disclosures", "Dealer → Sponsor post-funding (amount or formula)"),
    FieldRule("comp_dealer_sponsor_purpose", "disclosures", "Dealer → Sponsor post-funding (purpose)"),
    FieldRule("program_economics_1", "disclosures", "Sponsor or product economics (line 1)"),
    FieldRule("program_economics_2", "disclosures", "Sponsor or product economics (line 2)"),
    FieldRule("program_economics_3", "disclosures", "Sponsor or product economics (line 3)"),
    FieldRule("financing_cost_included", "disclosures", "Compensation included in the cost of financing?", kind="select",
              required_for="stage_two", title="Financing-cost disclosure is blank",
              detail="Schedule 3: state whether any compensation is included in the cost of financing.", options=YES_NO),
    FieldRule("financing_cost_explain", "disclosures", "If yes, explain", kind="textarea"),
    FieldRule("conflict_disclosure_1", "disclosures", "Conflict disclosure (line 1)"),
    FieldRule("conflict_disclosure_2", "disclosures", "Conflict disclosure (line 2)"),
    FieldRule("sba_status", "disclosures", "SBA status", kind="select", required_for="stage_two",
              title="SBA status is blank", detail="Schedule 3 records whether this is an SBA transaction.", options=SBA_OPTIONS),
    FieldRule("protected_source", "disclosures", "Protected Funding Source (certificate line 15)"),
    *[FieldRule(f"protected_{i}_{f}", "disclosures", f"Protected funding source {i} — {lbl}", kind="date" if f == "date" else "text")
      for i in (1, 2, 3) for f, lbl in (("name", "legal name"), ("rel", "relationship"), ("date", "date introduced"), ("txn", "funded transaction"))],
    *[FieldRule(f"existing_{i}_{f}", "disclosures", f"Preexisting relationship {i} — {lbl}")
      for i in (1, 2, 3, 4) for f, lbl in (("name", "legal name"), ("rel", "existing relationship"), ("info", "supporting information"))],
)
FIELD_RULES_BY_KEY: dict[str, FieldRule] = {r.key: r for r in FIELD_RULES}
#: The financial plan's keys: system-derived, refreshed on every prefill, never typed.
PLAN_KEYS: frozenset[str] = frozenset(r.key for r in FIELD_RULES if r.key.startswith("plan_"))
FIELD_KEYS: frozenset[str] = frozenset(FIELD_RULES_BY_KEY)
NUMBER_KEYS: frozenset[str] = frozenset(r.key for r in FIELD_RULES if r.kind == "number")
# Keys the term sheet owns on the final; the desk changes them on the sheet, not the form.
TERM_SHEET_KEYS: frozenset[str] = frozenset({
    "requested", "sizing", "funded_amount", "dealer_cof", "term", "debt_service", "min_activation", "facility_type",
    "structure_version",
    "funding_party", "funding_party_name", "funding_date", "activation_date", "commencement", "maturity", "use_of_funds",
    "facility_kind", "facility_catalog_key", "funder_type", "repayment_structure", "payment_frequency",
    "custom_payment_frequency",
    "payments_per_year", "rate_structure", "rate_index", "rate_index_rate_pct", "rate_margin_pct",
    "rate_floor_pct", "rate_cap_pct", "rate_as_of", "apr_pct", "custom_rate_description", "initial_draw_amount", "payment_basis_amount",
    "draw_period_months", "interest_only_months", "amortization_months", "balloon_amount",
    "periodic_payment", "post_io_payment", "post_io_monthly_equivalent", "monthly_equivalent_payment", "monthly_program_coverage_amount",
    "monthly_program_coverage_basis", "lender_payment_override", "custom_payment_description",
    "first_payment_date", "expiration_days", "expires_on", "closing_estimate_days", "payment_count", "annual_debt_service",
    "total_repayment", "financing_cost", "debt_service_treatment", "retained_annual_debt_service",
})
SPONSOR_KEYS: frozenset[str] = frozenset(
    {"sponsor_name", "sponsor_state", "sponsor_entity", "sponsor_address", "sponsor_platform", "sponsor_email"}
)
# The programme economics. An agent gathers what the dealer tells them; what the
# facility costs to run, and whether it clears, is the desk's to set — a rep or a
# dealer partner editing a cost of funds is editing the deal's margin.
#
# Derived from the step rather than listed by hand, so a field added to the
# advance step cannot slip in without someone deciding who owns it.
DESK_ONLY_KEYS: frozenset[str] = frozenset(
    r.key for r in FIELD_RULES if r.step == "advance"
)
STAGE_ONE_SCOPES: frozenset[str] = frozenset({"presentation", "stage_one"})

DEFAULTS: dict[str, Any] = {
    "rm_employer": "Qualified Commercial LLC",
    "facility_type": "Dealer capital advance",
    "corrective": "Next complete reporting month",
    "sizing": "backsolve",
    "buildout_mode": "reverse",
    "cadence": "quarter",
    "adj": "bps",
    "adj_value": 200,
    "bank_cof": 0.5,
    "loss_prov": 1.5,
    "fund_target": 100,
    "term": 36,
    "cure_days": 5,
    "financing_cost_included": "No",
    "sba_status": "Not an SBA transaction",
    "audit_discrepancy_threshold": 5,
    "fp_joinder": "no",
}
DEFAULT_PRODUCT: dict[str, Any] = {
    "on": False, "cur_rate": "", "cur_premium": "", "rate": "", "premium": "", "repay": "",
    "comm": "", "admin": "", "retention": "", "term": 36,
    "base": "", "other": "", "markup": "",
}


def empty_arrangement() -> dict[str, Any]:
    """A blank arrangement with every key present, defaults applied."""
    out: dict[str, Any] = {}
    for r in FIELD_RULES:
        if r.kind == "multiselect" or r.kind == "rows":
            out[r.key] = []
        elif r.kind == "lines":
            # Seeded, so an old package gets the two lines with no migration;
            # a desk that removes them keeps them removed (the stored [] wins).
            out[r.key] = [{c: (label if c == "label" else "") for c, _ in r.columns} for label in r.seed_labels]
        elif r.kind == "money_group":
            out[r.key] = {k: "" for k, _ in USE_OF_FUNDS_KEYS} | {"other_label": ""}
        else:
            out[r.key] = ""
    out.update(DEFAULTS)
    out["products"] = {k: {**DEFAULT_PRODUCT, "on": k == PRIMARY_PRODUCT} for k in PRODUCT_KEYS}
    out["thresholds"] = {k: "" for k in THRESHOLD_KEYS}
    return out


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _num(value: Any) -> float:
    """`Number(v) || 0` from the design: blanks and junk count as zero."""
    if value is None or value == "" or isinstance(value, bool):
        return 0.0
    try:
        out = float(value)
    except (TypeError, ValueError):
        return 0.0
    if math.isnan(out) or math.isinf(out):
        return 0.0
    return out


def jsround(value: float) -> int:
    """JavaScript `Math.round`: halves go toward +infinity, unlike Python's banker's rounding."""
    return int(math.floor(value + 0.5))


def _blank_text(value: Any) -> bool:
    if isinstance(value, (list, tuple)):
        return not any(str(v).strip() for v in value)
    return value is None or not str(value).strip()


def _blank_num(value: Any, *, non_zero: bool) -> bool:
    if value is None or value == "":
        return True
    try:
        n = float(value)
    except (TypeError, ValueError):
        return True
    return bool(non_zero and n == 0)


def is_blank(rule: FieldRule, value: Any) -> bool:
    if rule.key == "rm_phone" and is_retired_phone(value):
        return True
    if rule.kind == "number":
        return _blank_num(value, non_zero=rule.non_zero)
    if rule.kind == "rows":
        return not isinstance(value, list) or not any(isinstance(r, dict) and str(r.get("name") or "").strip() for r in value)
    if rule.kind == "money_group":
        return not isinstance(value, dict) or not any(_num(v) for k, v in value.items() if k != "other_label")
    if rule.kind == "lines":
        return not isinstance(value, list) or not any(isinstance(r, dict) and _num(r.get("amount")) for r in value)
    return _blank_text(value)


def proceeds_lines(arr: dict[str, Any]) -> list[dict[str, Any]]:
    """Where the loan goes, with amounts as numbers. Rows with nothing typed are dropped."""
    raw = arr.get("proceeds") if isinstance(arr.get("proceeds"), list) else []
    out: list[dict[str, Any]] = []
    for r in raw:
        if not isinstance(r, dict):
            continue
        label = str(r.get("label") or "").strip()
        note = str(r.get("note") or "").strip()
        amount = _num(r.get("amount"))
        if label or note or amount:
            out.append({"label": label, "amount": amount, "note": note, "entered": r.get("amount") not in ("", None)})
    return out


def _money(n: float | None) -> str:
    if n is None:
        return "—"
    return "$" + f"{jsround(n):,}"


def _pct(n: float) -> str:
    return f"{round(n * 10) / 10:g}%"


def _thr_val(overrides: dict[str, Any] | None, key: str, fallback: Any) -> Any:
    if overrides and key in overrides and overrides[key] not in ("", None):
        return overrides[key]
    return fallback


# ---------------------------------------------------------------------------
# per-product economics
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ProductEcon:
    key: str
    label: str
    on: bool
    cur_rate: float
    cur_premium: float
    rate: float
    premium: float
    repay: float
    comm: float          # $ per contract
    comm_pct: float
    admin: float
    retention_pct: float
    reserve: float       # $ per contract
    term: int
    contracts: int
    cur_contracts: int
    gross: float
    cur_gross: float
    repay_m: float
    comm_m: float
    admin_m: float
    reserve_m: float
    uplift: float
    d_contracts: int
    d_gross: float
    # The fee stack (all $ per contract) and what it leaves.
    base: float = 0.0
    other: float = 0.0
    markup: float = 0.0
    stack: float = 0.0          # base + admin + other — what the product costs before margin and the loan
    cushion: float = 0.0        # cur_premium - stack — the room between today's price and our cost
    room: float = 0.0           # max(0, cushion - markup) — what is left to carry the loan
    savings: float = 0.0        # cur_premium - premium, i.e. -uplift, stated so nobody has to flip the sign
    # False when no base cost has been entered. _num(None) is 0.0, so without
    # this a legacy row would compute a cushion the size of today's whole
    # premium and a saving that is not real.
    stack_known: bool = False
    cost_same: float = 0.0      # cur_contracts * premium — today's volume at our price
    stack_m: float = 0.0
    cushion_m: float = 0.0
    room_m: float = 0.0
    markup_m: float = 0.0
    # d_gross split into "sells more contracts" and "charges more per contract".
    d_gross_from_attach: float = 0.0
    d_gross_from_price: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key, "label": self.label, "on": self.on,
            "cur_rate": self.cur_rate, "cur_premium": self.cur_premium, "rate": self.rate, "premium": self.premium,
            "repay": self.repay, "comm": self.comm, "comm_pct": self.comm_pct, "admin": self.admin,
            "retention_pct": self.retention_pct, "reserve": self.reserve, "term": self.term,
            "contracts": self.contracts, "cur_contracts": self.cur_contracts,
            "gross": self.gross, "cur_gross": self.cur_gross,
            "repay_m": self.repay_m, "comm_m": self.comm_m, "admin_m": self.admin_m, "reserve_m": self.reserve_m,
            "uplift": self.uplift, "d_contracts": self.d_contracts, "d_gross": self.d_gross,
            "base": self.base, "other": self.other, "markup": self.markup,
            "stack": self.stack, "cushion": self.cushion, "room": self.room, "savings": self.savings,
            "stack_known": self.stack_known, "cost_same": self.cost_same,
            "stack_m": self.stack_m, "cushion_m": self.cushion_m, "room_m": self.room_m, "markup_m": self.markup_m,
            "d_gross_from_attach": self.d_gross_from_attach, "d_gross_from_price": self.d_gross_from_price,
        }


@dataclass(frozen=True)
class PortfolioEcon:
    units: int
    rows: tuple[ProductEcon, ...]
    on: tuple[ProductEcon, ...]
    contracts: int
    gross: float
    cur_contracts: int
    cur_gross: float
    d_gross: float
    repay_m: float
    comm_m: float
    admin_m: float
    reserve_m: float
    max_term: int
    cost_same: float = 0.0      # today's contracts at our price
    savings_m: float = 0.0      # cur_gross - cost_same: the honest saving, volume held constant
    stack_m: float = 0.0
    cushion_m: float = 0.0
    room_m: float = 0.0
    markup_m: float = 0.0       # per-product margin dollars; distinct from the sponsor block's figure
    d_gross_from_attach: float = 0.0
    d_gross_from_price: float = 0.0

    @property
    def d_contracts(self) -> int:
        return self.contracts - self.cur_contracts

    def row(self, key: str) -> ProductEcon:
        for r in self.rows:
            if r.key == key:
                return r
        raise KeyError(key)


def product_econ(units: float, key: str, values: dict[str, Any] | None) -> ProductEcon:
    """Per-product monthly economics. Reserve is what remains of premium after
    repayment, commission and the admin fee, reduced for expected claims."""
    v = values or {}
    on = bool(v.get("on"))
    cur_rate = _num(v.get("cur_rate"))
    cur_premium = _num(v.get("cur_premium"))
    rate = _num(v.get("rate"))
    premium = _num(v.get("premium"))
    repay = _num(v.get("repay"))
    comm_pct = _num(v.get("comm"))
    admin = _num(v.get("admin"))
    retention = _num(v.get("retention"))
    term = int(_num(v.get("term"))) or 12
    base = _num(v.get("base"))
    other = _num(v.get("other"))
    markup = _num(v.get("markup"))
    stack_known = bool(str(v.get("base") if v.get("base") is not None else "").strip())
    stack = base + admin + other
    cushion = cur_premium - stack
    room = max(0.0, cushion - markup)
    savings = cur_premium - premium
    cur_contracts = jsround(units * cur_rate / 100) if on else 0
    contracts = jsround(units * rate / 100) if on else 0
    comm = premium * (comm_pct / 100)
    residual = max(0.0, premium - repay - comm - admin)
    reserve = residual * (retention / 100)
    gross = contracts * premium
    cur_gross = cur_contracts * cur_premium
    return ProductEcon(
        key=key, label=PRODUCT_LABELS.get(key, key), on=on,
        cur_rate=cur_rate, cur_premium=cur_premium, rate=rate, premium=premium,
        repay=repay, comm=comm, comm_pct=comm_pct, admin=admin, retention_pct=retention, reserve=reserve,
        term=term, contracts=contracts, cur_contracts=cur_contracts,
        gross=gross, cur_gross=cur_gross,
        repay_m=contracts * repay, comm_m=contracts * comm, admin_m=contracts * admin, reserve_m=contracts * reserve,
        uplift=premium - cur_premium, d_contracts=contracts - cur_contracts, d_gross=gross - cur_gross,
        base=base, other=other, markup=markup, stack=stack, cushion=cushion, room=room, savings=savings,
        stack_known=stack_known, cost_same=cur_contracts * premium,
        stack_m=contracts * stack, cushion_m=contracts * cushion, room_m=contracts * room, markup_m=contracts * markup,
        d_gross_from_attach=(contracts - cur_contracts) * cur_premium, d_gross_from_price=contracts * (premium - cur_premium),
    )


def portfolio_econ(units: float, products: dict[str, Any] | None) -> PortfolioEcon:
    products = products or {}
    rows = tuple(product_econ(units, k, products.get(k)) for k in PRODUCT_KEYS)
    on = tuple(r for r in rows if r.on)

    def total(attr: str) -> float:
        return sum(getattr(r, attr) for r in on)

    return PortfolioEcon(
        units=int(units), rows=rows, on=on,
        contracts=int(total("contracts")), gross=total("gross"),
        cur_contracts=int(total("cur_contracts")), cur_gross=total("cur_gross"), d_gross=total("d_gross"),
        repay_m=total("repay_m"), comm_m=total("comm_m"), admin_m=total("admin_m"), reserve_m=total("reserve_m"),
        max_term=max((r.term for r in on), default=12),
        cost_same=total("cost_same"), savings_m=total("cur_gross") - total("cost_same"),
        stack_m=total("stack_m"), cushion_m=total("cushion_m"), room_m=total("room_m"), markup_m=total("markup_m"),
        d_gross_from_attach=total("d_gross_from_attach"), d_gross_from_price=total("d_gross_from_price"),
    )


# ---------------------------------------------------------------------------
# advance sizing and spread
# ---------------------------------------------------------------------------

def pv_annuity(payment: float, annual_rate_pct: float, n_months: int) -> float:
    """Present value of a level monthly stream at the dealer's rate; at zero rate it is the plain sum."""
    r = annual_rate_pct / 100 / 12
    if r <= 0:
        return payment * n_months
    return payment * ((1 - (1 + r) ** (-n_months)) / r)


def level_payment(present_value: float, annual_rate_pct: float, n_months: int) -> float:
    """The level monthly payment that amortises `present_value` at the dealer's rate; the inverse of `pv_annuity`."""
    if n_months <= 0:
        return 0.0
    r = annual_rate_pct / 100 / 12
    if r <= 0:
        return present_value / n_months
    return present_value * r / (1 - (1 + r) ** (-n_months))


def irr_annual_pct(payment: float, n_months: int, present_value: float) -> float:
    """Rate the repayment stream actually returns on the advance: bisection on the
    monthly rate where the stream's present value equals the advance. Returns 0
    when the stream cannot repay the advance at any positive rate."""
    if payment <= 0 or present_value <= 0:
        return 0.0
    if payment * n_months <= present_value:
        return 0.0
    lo, hi = 0.0, 1.0
    for _ in range(80):
        mid = (lo + hi) / 2
        val = payment * n_months if mid == 0 else payment * ((1 - (1 + mid) ** (-n_months)) / mid)
        if val > present_value:
            lo = mid
        else:
            hi = mid
    return ((lo + hi) / 2) * 12 * 100


@dataclass(frozen=True)
class AdvanceEcon:
    term: int
    requested: float
    supported: float
    advance: float
    sizing: str
    implied_rate: float
    bank_cost: float
    orig_cost: float
    prof_fees: float
    mgmt_total: float
    loss_cost: float
    total_cost: float
    cost_rate: float
    spread: float
    clears: bool
    total_repay: float

    def cost_lines(self, mgmt_fee: float, loss_prov: float, bank_cof: float) -> list[dict[str, Any]]:
        lines = [
            ("prof_fees", "Consulting and professional fees", self.prof_fees, "One-time, at origination"),
            ("orig_cost", "Origination and underwriting", self.orig_cost, "One-time, at origination"),
            ("mgmt", "Programme management", self.mgmt_total, f"{_money(mgmt_fee)} a month for {self.term} months"),
            ("loss", "Loss provision", self.loss_cost, f"{_pct(loss_prov)} of the advance"),
            ("bank", "Bank cost of funds", self.bank_cost, f"{_pct(bank_cof)} a year on the line"),
        ]
        return [
            {"key": k, "label": label, "amount": amount, "when": when,
             "share_pct": (amount / self.total_cost * 100) if self.total_cost > 0 else None}
            for k, label, amount, when in lines
        ]


def advance_econ(arr: dict[str, Any], e: PortfolioEcon) -> AdvanceEcon:
    term = int(_num(arr.get("term"))) or 1
    requested = _num(arr.get("requested"))
    dealer_cof = _num(arr.get("dealer_cof"))
    total_repay = e.repay_m * term
    supported = pv_annuity(e.repay_m, dealer_cof, term)
    sizing = arr.get("sizing") if arr.get("sizing") in SIZING_MODES else "backsolve"
    advance = supported if sizing == "backsolve" else requested
    implied = dealer_cof if sizing == "backsolve" else irr_annual_pct(e.repay_m, term, requested)
    # Bank capital is close to free; the programme's real cost is the one-time
    # consulting, underwriting and professional work, plus running management.
    bank_cost = advance * (_num(arr.get("bank_cof")) / 100) * (term / 12)
    orig_cost = _num(arr.get("orig_cost"))
    prof_fees = _num(arr.get("prof_fees"))
    mgmt_total = _num(arr.get("mgmt_fee")) * term
    loss_cost = advance * (_num(arr.get("loss_prov")) / 100)
    total_cost = bank_cost + orig_cost + prof_fees + mgmt_total + loss_cost
    cost_rate = (total_cost / advance) * (12 / term) * 100 if advance > 0 else 0.0
    spread = implied - cost_rate
    return AdvanceEcon(
        term=term, requested=requested, supported=supported, advance=advance, sizing=sizing,
        implied_rate=implied, bank_cost=bank_cost, orig_cost=orig_cost, prof_fees=prof_fees,
        mgmt_total=mgmt_total, loss_cost=loss_cost, total_cost=total_cost, cost_rate=cost_rate,
        spread=spread, clears=spread >= SPREAD_FLOOR_POINTS, total_repay=total_repay,
    )


# ---------------------------------------------------------------------------
# thresholds (Addendum A.2 / A.3)
# ---------------------------------------------------------------------------

def derived_thresholds(arr: dict[str, Any], e: PortfolioEcon) -> dict[str, dict[str, Any]]:
    vsc = e.row(PRIMARY_PRODUCT)
    ds = _num(arr.get("monthly_program_coverage_amount")) or _num(arr.get("debt_service"))
    floor = A3_GUIDELINE["monthly_floor_pct"] / 100
    rolling = A3_GUIDELINE["rolling_three_month_pct"] / 100
    remit = A3_GUIDELINE["remittance_pct_of_debt_service"] / 100
    return {
        "units": {"base": e.units, "req": jsround(e.units * floor)},
        "vsc_count": {"base": vsc.contracts, "req": jsround(vsc.contracts * floor)},
        "vsc_pen": {"base": vsc.rate, "req": jsround(vsc.rate * floor)},
        "vsc_gross": {"base": vsc.gross, "req": jsround(vsc.gross * floor)},
        "total_gross": {"base": e.gross, "req": jsround(e.gross * floor)},
        "debt_service": {"base": None, "req": ds},
        "remittance": {"base": None, "req": jsround(ds * remit)},
        "vsc_pen3": {"base": None, "req": jsround(vsc.rate * rolling)},
    }


def threshold_rows(arr: dict[str, Any], e: PortfolioEcon) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Editable covenant rows (with the operative value resolved from overrides
    or the A.3 guideline) and the fixed rows. Returns (rows, attention)."""
    dt = derived_thresholds(arr, e)
    overrides = arr.get("thresholds") or {}
    specs = [
        ("units", dt["units"]["base"], dt["units"]["req"], "count"),
        ("vsc_count", dt["vsc_count"]["base"], dt["vsc_count"]["req"], "count"),
        ("vsc_pen", dt["vsc_pen"]["base"], dt["vsc_pen"]["req"], "pct"),
        ("vsc_pen3", dt["vsc_pen"]["base"], dt["vsc_pen3"]["req"], "pct"),
        ("vsc_gross", dt["vsc_gross"]["base"], dt["vsc_gross"]["req"], "money"),
        ("total_gross", dt["total_gross"]["base"], dt["total_gross"]["req"], "money"),
        ("debt_service", None, dt["debt_service"]["req"], "money"),
        ("remittance", None, dt["remittance"]["req"], "money"),
    ]
    rows: list[dict[str, Any]] = []
    attention: list[dict[str, Any]] = []
    for key, base, fallback, fmt in specs:
        raw = _thr_val(overrides, key, fallback)
        blank = raw in ("", None) or _num(raw) == 0
        # debt service and the remittance floor derive from the advance step; flagging
        # them here as well would report the same missing number twice.
        derives_from_advance = key in ("debt_service", "remittance")
        if blank and not derives_from_advance:
            attention.append({
                "step": "thresholds", "key": f"thresholds.{key}",
                "title": f"{THRESHOLD_LABELS[key]} is blank",
                "detail": "Addendum A.2: a blank field is not enforceable.",
            })
        rows.append({
            "key": key, "label": THRESHOLD_LABELS[key], "format": fmt,
            "baseline": base, "guideline": fallback, "operative": _num(raw) if not blank else None,
            "overridden": key in overrides and overrides.get(key) not in ("", None),
            "blank": blank, "editable": True,
        })
    fixed = [
        {"key": "coverage", "label": "Minimum remittance coverage", "value": "125%"},
        {"key": "routing", "label": "Covered Product routing compliance", "value": "100%"},
        {"key": "reporting", "label": "Monthly reporting deadline", "value": A3_GUIDELINE["reporting_deadline"]},
        {"key": "commencement", "label": "Production Commencement Date",
         "value": str(arr.get("commencement") or "").strip() or "Set at closing"},
    ]
    return rows + fixed, attention


def rolling_three_month(rows: list[dict[str, Any]], remittance_req: float) -> list[dict[str, Any]]:
    by_key = {r["key"]: r for r in rows if r.get("editable")}

    def op(key: str) -> float:
        return _num(by_key.get(key, {}).get("operative"))

    return [
        {"label": "Retail units", "value": op("units") * 3, "format": "count"},
        {"label": "VSC contracts", "value": op("vsc_count") * 3, "format": "count"},
        {"label": "VSC gross production", "value": op("vsc_gross") * 3, "format": "money"},
        {"label": "Total Covered Product gross", "value": op("total_gross") * 3, "format": "money"},
        {"label": "Aggregate Eligible Net Remittance", "value": remittance_req * 3, "format": "money"},
        {"label": "VSC penetration", "value": op("vsc_pen3"), "format": "pct"},
    ]


# ---------------------------------------------------------------------------
# policy buildout
# ---------------------------------------------------------------------------

def reverse_solve(e: PortfolioEcon, need_monthly: float) -> list[dict[str, Any]]:
    """Spread the required monthly repayment across covered products in
    proportion to what each one already earns. Rounding each per-contract
    figure leaves the monthly total a few dollars short, which would keep the
    arrangement from ever reading as fully funded, so the remainder goes on
    the product carrying the most contracts."""
    basis = sum(r.contracts * r.premium for r in e.on)
    rows: list[dict[str, Any]] = []
    for r in e.on:
        share = (r.contracts * r.premium) / basis if basis > 0 else 0.0
        per_contract = (need_monthly * share) / r.contracts if r.contracts > 0 else 0.0
        rows.append({
            "key": r.key, "label": r.label, "contracts": r.contracts, "cur_premium": r.cur_premium,
            "solve_repay": jsround(per_contract), "needed": jsround(r.cur_premium + per_contract),
        })
    if rows:
        rounded = sum(r["solve_repay"] * r["contracts"] for r in rows)
        gap = need_monthly - rounded
        if gap > 0:
            biggest = max(rows, key=lambda r: r["contracts"])
            if biggest["contracts"] > 0:
                add = math.ceil(gap / biggest["contracts"])
                biggest["solve_repay"] += add
                biggest["needed"] += add
    for r in rows:
        r["uplift"] = r["needed"] - r["cur_premium"]
        r["steep"] = r["uplift"] > r["cur_premium"] * 0.25
    return rows


def room_solve(e: PortfolioEcon, need_monthly: float) -> tuple[list[dict[str, Any]], float]:
    """Carry the payment out of each product's room — the cushion left after
    our markup — in proportion, so the dealer pays no more than today on any
    product. When the room across the covered products is short, the rest is
    spread evenly per contract on top and reported as `shortfall`, never
    silently: an attention row says the ticket has gone above today's price.

    A row with no base cost entered has no room it can vouch for; it takes
    only the even share. Returns (rows, shortfall)."""
    on = list(e.on)
    room_of = {r.key: (r.room if r.stack_known else 0.0) for r in on}
    room_m = sum(room_of[r.key] * r.contracts for r in on)
    contracts = sum(r.contracts for r in on)
    fill = min(1.0, need_monthly / room_m) if room_m > 0 else 0.0
    shortfall = max(0.0, need_monthly - room_m)
    extra = shortfall / contracts if contracts > 0 else 0.0
    rows: list[dict[str, Any]] = []
    for r in on:
        per_contract = room_of[r.key] * fill + extra
        solve_repay = jsround(per_contract)
        # premium - repay is stack + markup when the stack reconciles, and the
        # ticket without its current withholding when it does not.
        needed = jsround(r.premium - r.repay + solve_repay)
        rows.append({
            "key": r.key, "label": r.label, "contracts": r.contracts, "cur_premium": r.cur_premium,
            "room": room_of[r.key], "room_m": room_of[r.key] * r.contracts,
            "solve_repay": solve_repay, "needed": needed,
            "savings_after": r.cur_premium - needed, "over_room": solve_repay > room_of[r.key],
        })
    if rows:
        rounded = sum(r["solve_repay"] * r["contracts"] for r in rows)
        gap = need_monthly - rounded
        if gap > 0:
            # The remainder lands on the product with the most room, not the
            # most contracts — the biggest seller may already be at its edge.
            roomiest = max(rows, key=lambda r: (r["room_m"], r["contracts"]))
            if roomiest["contracts"] > 0:
                add = math.ceil(gap / roomiest["contracts"])
                roomiest["solve_repay"] += add
                roomiest["needed"] += add
                roomiest["savings_after"] -= add
                roomiest["over_room"] = roomiest["solve_repay"] > roomiest["room"]
    for r in rows:
        # Transitional names the client still reads; slice 5 drops them.
        r["uplift"] = r["needed"] - r["cur_premium"]
        r["steep"] = r["over_room"]
    return rows, shortfall


# The exclusivity window follows the size of the request: over $350,000 the
# dealer gives sixty days; at or under it, thirty or less. The desk may
# shorten under the tier and never lengthen. Every reader — compute, the
# preview, the commitment's two slots, the proposal — goes through this.
# Schedule A states it and §3.5 names it: what a proven intentional breach of
# the window costs, payable to Qualified Commercial LLC for time, resources
# and consultation on the file. One constant, so a change is a code change.
BREACH_FEE_USD = 10_000

EXCLUSIVITY_TIER_AMOUNT = 350_000
EXCLUSIVITY_DAYS_OVER = 60
EXCLUSIVITY_DAYS_UNDER = 30


def exclusivity_tier(arr: dict[str, Any]) -> int:
    return EXCLUSIVITY_DAYS_OVER if _num(arr.get("requested")) > EXCLUSIVITY_TIER_AMOUNT else EXCLUSIVITY_DAYS_UNDER


def exclusivity_days(arr: dict[str, Any]) -> int:
    """The window that governs: the tier for the request, or the desk's shorter number."""
    tier = exclusivity_tier(arr)
    stored = arr.get("exclusivity")
    if stored in ("", None):
        return tier
    n = int(_num(stored))
    return min(n, tier) if n > 0 else tier


def buildout_mode(arr: dict[str, Any]) -> str:
    """`reverse` — build program coverage into the policies; `forward` — the
    dealer funds the coverage target from operations. normalize_changes stores a select with no
    membership check, so the stored string is not trusted."""
    mode = arr.get("buildout_mode")
    return mode if mode in BUILDOUT_MODES else "reverse"


def buildout(arr: dict[str, Any], e: PortfolioEcon, adv: AdvanceEcon) -> dict[str, Any]:
    coverage_amount = _num(arr.get("monthly_program_coverage_amount")) or _num(arr.get("debt_service"))
    actual_payment = _num(arr.get("monthly_equivalent_payment")) or coverage_amount
    target = _num(arr.get("fund_target"))
    mode = buildout_mode(arr)
    build = mode != "forward"
    # With the dealer paying directly, the withholdings are not carrying the
    # loan whatever the products say.
    policy_funded = e.repay_m if build else 0.0
    funded_pct = (policy_funded / coverage_amount) * 100 if coverage_amount > 0 else 0.0
    out_of_pocket = max(0.0, coverage_amount - policy_funded)
    loan_free = coverage_amount > 0 and policy_funded >= coverage_amount
    need_monthly = coverage_amount * (target / 100)
    solve_rows, shortfall = room_solve(e, need_monthly)
    room_m = sum(r.room_m for r in e.on if r.stack_known)
    required_vs_room_pct = (need_monthly / room_m) * 100 if room_m > 0 else None
    required_per_contract = need_monthly / e.contracts if e.contracts > 0 else 0.0
    avg_cur_premium = (
        sum(r.cur_contracts * r.cur_premium for r in e.on) / max(1, e.cur_contracts) if e.contracts > 0 else 0.0
    )
    required_uplift_pct = (required_per_contract / avg_cur_premium) * 100 if avg_cur_premium > 0 else 0.0

    def scenario(with_build: bool) -> dict[str, Any]:
        funded = min(policy_funded, coverage_amount) if with_build else 0.0
        ops = max(0.0, coverage_amount - funded)
        free = with_build and coverage_amount > 0 and funded >= coverage_amount
        return {
            "key": "with" if with_build else "without",
            "title": "With policy buildout" if with_build else "Without policy buildout",
            "sub": ("The program coverage target is built into every contract the dealer already sells." if with_build
                    else "The dealer funds the program coverage target from operating cash."),
            "tag": "No coverage shortfall" if free else ("Partly funded" if with_build else "Full coverage target"),
            # ``payment`` and ``debt_service`` remain compatibility aliases for
            # older UI consumers; their value is the covenant coverage target.
            "free": free, "coverage": coverage_amount, "payment": coverage_amount,
            "actual_payment": actual_payment, "funded": funded, "from_operations": ops,
            "total_from_operations": ops * adv.term,
            "funded_pct": (funded / coverage_amount * 100) if coverage_amount > 0 else 0.0,
            "gross": e.gross if with_build else e.cur_gross,
        }

    return {
        "mode": mode, "build": build,
        "coverage_amount": coverage_amount, "actual_payment": actual_payment,
        "debt_service": coverage_amount, "fund_target_pct": target, "policy_funded": policy_funded,
        "funded_pct": funded_pct, "out_of_pocket": out_of_pocket, "loan_free": loan_free,
        "need_monthly": need_monthly, "solve_rows": solve_rows,
        "room_m": room_m, "shortfall": shortfall, "over_room": any(r["over_room"] for r in solve_rows),
        "required_vs_room_pct": required_vs_room_pct,
        "required_per_contract": required_per_contract, "required_uplift_pct": required_uplift_pct,
        "scenarios": {"with": scenario(True), "without": scenario(False)},
    }


# ---------------------------------------------------------------------------
# projection: ramp, plateau, roll-off
# ---------------------------------------------------------------------------

def projection(e: PortfolioEcon, adv: AdvanceEcon) -> dict[str, Any]:
    term = adv.term
    span = min(term + e.max_term, 48)
    bars: list[dict[str, Any]] = []
    for m in range(1, span + 1):
        originating = m <= term
        repay = e.repay_m if originating else 0.0
        comm = e.comm_m if originating else 0.0
        # Each cohort earns its reserve out over its own product term.
        reserve = 0.0
        for row in e.on:
            cohorts = min(m, row.term, term)
            active = cohorts if m <= term else max(0, row.term - (m - term))
            reserve += (row.reserve_m / row.term) * active if row.term else 0.0
        bars.append({"m": m, "repay": repay, "comm": comm, "reserve": reserve, "total": repay + comm + reserve})
    peak = max([1.0] + [b["total"] for b in bars])
    steady = next((b["m"] for b in bars if b["reserve"] >= e.reserve_m * 0.98), 0)
    total_reserve = sum(b["reserve"] for b in bars)
    retire_month = min(term, math.ceil(adv.advance / e.repay_m)) if e.repay_m > 0 else None
    return {
        "span": span, "term": term, "bars": bars, "peak": peak,
        "steady_from_month": steady or None,
        "plateau_monthly": e.repay_m + e.comm_m + e.reserve_m,
        "retire_month": retire_month, "roll_off_months": e.max_term,
        "first_month_total": bars[0]["total"] if bars else 0.0,
        "totals": {"repay": adv.total_repay, "comm": e.comm_m * term, "reserve": total_reserve},
    }


# ---------------------------------------------------------------------------
# required-field rules ("a blank field is not enforceable")
# ---------------------------------------------------------------------------

def field_attention(arr: dict[str, Any], *, scope: str) -> list[dict[str, Any]]:
    """Blank required fields for a scope: presentation | stage_one | stage_two.
    stage_one includes presentation fields; stage_two includes everything."""
    if scope == "presentation":
        wanted = {"presentation"}
    elif scope == "stage_one":
        wanted = set(STAGE_ONE_SCOPES)
    else:
        wanted = set(STAGE_ONE_SCOPES) | {"stage_two"}
    out: list[dict[str, Any]] = []
    for rule in FIELD_RULES:
        if rule.required_for not in wanted:
            continue
        if is_blank(rule, arr.get(rule.key)):
            out.append({
                "step": rule.step, "key": rule.key,
                "title": rule.title or f"{rule.label} is blank",
                "detail": rule.detail or "Required — a blank field is not enforceable",
                # Who can actually clear it. Several desk-only fields have no
                # default and no prefill and still block the send, so an agent
                # needs to see that they are waiting rather than failing.
                # The sponsor is chosen by the desk too: a rep cannot pick it, so
                # its rows are theirs to wait on, not to fail.
                "owner": "desk" if rule.key in DESK_ONLY_KEYS or rule.key in SPONSOR_KEYS else "any",
            })
    return out


def econ_attention(arr: dict[str, Any], e: PortfolioEcon, adv: AdvanceEcon, remittance_req: float) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not adv.clears:
        out.append({
            # The spread is the desk's to fix; a rep sees it under "Waiting on the desk", not as their failure.
            "step": "advance", "key": "spread", "owner": "desk",
            "title": ("The programme costs more than it returns" if adv.spread < 0
                      else "Spread is under the 3 point floor"),
            "detail": (f"Projected return is {_pct(adv.implied_rate)} against an all-in programme cost of "
                       f"{_pct(adv.cost_rate)}. Underwriting will not clear it."),
        })
    vsc = e.row(PRIMARY_PRODUCT)
    if not vsc.on:
        out.append({
            "step": "products", "key": f"products.{PRIMARY_PRODUCT}.on",
            "title": "Vehicle service contracts are not covered",
            "detail": "VSC is the primary repayment product. With it unchecked there is no production commitment on it.",
        })
    stored = _num(arr.get("exclusivity"))
    if stored > exclusivity_tier(arr):
        out.append({
            "step": "advance", "key": "exclusivity", "owner": "desk",
            "title": "Exclusivity window is longer than the request allows",
            "detail": (f"A request of {_money(_num(arr.get('requested')))} carries {exclusivity_tier(arr)} days at most; "
                       f"{int(stored)} was entered. The agreement prints {exclusivity_days(arr)}."),
        })
    requested = _num(arr.get("requested"))
    lines = proceeds_lines(arr)
    allocated = sum(float(line["amount"]) for line in lines)
    if requested and allocated and abs(allocated - requested) > 1.0:
        out.append({
            "step": "advance", "key": "proceeds", "owner": "desk",
            "title": "Where the loan goes does not add up to the requested amount",
            "detail": (f"{_money(allocated)} is allocated against a {_money(requested)} request — "
                       f"{_money(abs(requested - allocated))} {'unallocated' if requested > allocated else 'over the request'}. "
                       "The proposal prints the breakdown; make it whole or leave the amounts blank."),
        })
    build = buildout_mode(arr) != "forward"
    for row in e.on:
        if not row.stack_known:
            out.append({
                "step": "products", "key": f"products.{row.key}.base", "owner": "desk",
                "title": f"{row.label} has no base cost",
                "detail": ("Without our cost of the product there is no cushion, and the saving shown on the "
                           "proposal is not real. The desk enters it in the fee stack."),
            })
            continue
        if row.cushion < 0:
            out.append({
                "step": "products", "key": f"products.{row.key}.cushion", "owner": "desk",
                "title": f"Our base cost on {row.label.lower()} is above today's price",
                "detail": (f"The dealer pays {_money(row.cur_premium)} today; our base stack alone is "
                           f"{_money(row.stack)}. There is no cushion here."),
            })
        if row.savings < 0:
            over = -row.savings
            lever = (f"Even before the loan, our markup of {_money(row.markup)} is above the {_money(row.cushion)} cushion."
                     if row.markup > row.cushion else
                     f"The {_money(row.repay)} carried to the loan is bigger than the {_money(row.room)} of room after our markup.")
            out.append({
                "step": "products", "key": f"products.{row.key}.over",
                "title": f"{row.label} costs the dealer more than today",
                "detail": (f"+{_money(over)} a contract over the {_money(row.cur_premium)} they pay now. {lever} "
                           "Lower the markup on it, lift attachment, or move some of the loan to another product."),
            })
        if abs(row.premium - (row.stack + row.markup + row.repay)) > 1.0:
            out.append({
                "step": "products", "key": f"products.{row.key}.premium",
                "title": f"{row.label}: the premium and the fee stack disagree",
                "detail": (f"The premium is {_money(row.premium)}; base, admin, other fees, markup and the loan add up to "
                           f"{_money(row.stack + row.markup + row.repay)}. One of them is wrong."),
            })
        if build and row.room > 0 and not row.repay:
            out.append({
                "step": "products", "key": f"products.{row.key}.repay",
                "title": f"{row.label} carries none of the payment",
                "detail": (f"There is {_money(row.room)} a contract of room after our markup and none of it is "
                           "carrying the loan. Build it, or set the repayment in the fee stack."),
            })
    if not e.on:
        out.append({
            "step": "products", "key": "products",
            "title": "No covered products selected",
            "detail": "An unchecked product carries no production commitment, so there is nothing to repay against.",
        })
    if remittance_req > 0 and e.repay_m < remittance_req:
        coverage = (e.repay_m / remittance_req) * 100
        out.append({
            "step": "products", "key": "remittance_coverage",
            "title": "Repayment does not meet the remittance covenant",
            "detail": (f"{_money(e.repay_m)} a month against a {_money(remittance_req)} floor — {_pct(coverage)} of it. "
                       "Every month would open short unless attachment or the withheld amount goes up."),
        })
    return out


# ---------------------------------------------------------------------------
# contract preview rows
# ---------------------------------------------------------------------------

def _pv(label: str, value: Any, *, schedule: str) -> dict[str, Any]:
    blank = value in ("", None, "—") or (isinstance(value, (list, tuple)) and not value)
    shown = "Blank" if blank else (", ".join(str(v) for v in value) if isinstance(value, (list, tuple)) else str(value))
    return {"schedule": schedule, "label": label, "value": shown, "blank": blank}


def preview_rows(arr: dict[str, Any], computed: dict[str, Any], *, stage: int = 1) -> list[dict[str, Any]]:
    e = computed["econ"]
    vsc = next(r for r in e["rows"] if r["key"] == PRIMARY_PRODUCT)
    thr = {r["key"]: r for r in computed["thresholds"]["rows"] if r.get("editable")}
    if stage == 1:
        return [
            _pv("Dealer legal name", arr.get("dealer_name"), schedule="A"),
            _pv("Requested facility type", arr.get("facility_type"), schedule="A"),
            _pv("Requested amount", _money(_num(arr.get("requested"))) if _num(arr.get("requested")) else "", schedule="A"),
            _pv("Minimum activation amount", _money(_num(arr.get("min_activation"))) if _num(arr.get("min_activation")) else "", schedule="A"),
            _pv("Exclusivity window (days)", exclusivity_days(arr), schedule="A"),
            _pv("Breach fee (Section 3.5)", _money(BREACH_FEE_USD), schedule="A"),
            _pv("Rate, term and program support", "To be determined at closing", schedule="A"),
            _pv("Sponsor platform", arr.get("sponsor_platform"), schedule="A"),
            _pv("Sponsor legal name", arr.get("sponsor_name"), schedule="A"),
            _pv("Relationship manager", arr.get("rm_name"), schedule="A"),
            _pv("Baseline from", arr.get("base_from"), schedule="E"),
            _pv("Baseline through", arr.get("base_through"), schedule="E"),
            _pv("Average monthly retail units", e["units"], schedule="E"),
            _pv("Average monthly VSC count", vsc["contracts"], schedule="E"),
            _pv("Baseline VSC penetration", _pct(vsc["rate"]), schedule="E"),
            _pv("Average monthly VSC gross", _money(vsc["gross"]), schedule="E"),
            _pv("Average total monthly Covered Product gross", _money(e["gross"]), schedule="E"),
            _pv("Evidence relied upon", arr.get("evidence"), schedule="E"),
        ]
    remittance_req = computed["thresholds"]["remittance_req"]
    adj = arr.get("adj") or "none"
    adj_value = _num(arr.get("adj_value"))
    adj_text = "None" if adj == "none" else (f"{jsround(adj_value)} basis points" if adj == "bps" else f"{_pct(adj_value)} adjusted rate")

    def op(key: str, fmt: str) -> str:
        v = thr.get(key, {}).get("operative")
        if v is None:
            return ""
        return _money(v) if fmt == "money" else (f"{v:g}%" if fmt == "pct" else f"{v:g}")

    return [
        _pv("Dealer legal name", arr.get("dealer_name"), schedule="Addendum A"),
        _pv("Funding party", arr.get("funding_party"), schedule="Certificate"),
        _pv("Actual funding amount", _money(_num(arr.get("funded_amount"))) if _num(arr.get("funded_amount")) else "", schedule="Certificate"),
        _pv("Funding date", arr.get("funding_date"), schedule="Certificate"),
        _pv("Activation date", arr.get("activation_date"), schedule="Certificate"),
        _pv("Original maturity date", arr.get("maturity"), schedule="Certificate"),
        _pv("Production commencement date", arr.get("commencement"), schedule="Addendum A"),
        _pv("Monthly payment equivalent", _money(_num(arr.get("monthly_equivalent_payment")) or _num(arr.get("debt_service"))) if (_num(arr.get("monthly_equivalent_payment")) or _num(arr.get("debt_service"))) else "", schedule="Schedule 1"),
        _pv("Monthly program coverage amount", _money(_num(arr.get("monthly_program_coverage_amount")) or _num(arr.get("debt_service"))) if (_num(arr.get("monthly_program_coverage_amount")) or _num(arr.get("debt_service"))) else "", schedule="Addendum A"),
        _pv("Minimum monthly retail units", op("units", "count"), schedule="Schedule 1"),
        _pv("Minimum monthly VSC count", op("vsc_count", "count"), schedule="Schedule 1"),
        _pv("Minimum single-month VSC penetration", op("vsc_pen", "pct"), schedule="Schedule 1"),
        _pv("Minimum rolling 3-month VSC penetration", op("vsc_pen3", "pct"), schedule="Schedule 1"),
        _pv("Minimum monthly VSC gross", op("vsc_gross", "money"), schedule="Schedule 1"),
        _pv("Minimum total monthly Covered Product gross", op("total_gross", "money"), schedule="Schedule 1"),
        _pv("Fixed minimum Eligible Net Remittance", _money(remittance_req) if remittance_req else "", schedule="Schedule 1"),
        _pv("Minimum remittance coverage", "125%", schedule="Schedule 1"),
        _pv("Covered Product routing compliance", "100%", schedule="Schedule 1"),
        _pv("Monthly reporting deadline", A3_GUIDELINE["reporting_deadline"], schedule="Schedule 1"),
        _pv("Remittance shortage cure", f"{jsround(_num(arr.get('cure_days')))} business days" if _num(arr.get("cure_days")) else "", schedule="Addendum A"),
        _pv("Program rate adjustment", adj_text, schedule="Addendum A"),
        _pv("Funding party legal name", arr.get("funding_party_name"), schedule="Schedule 1"),
        _pv("Funding facility type", arr.get("facility_type"), schedule="Schedule 1"),
        _pv("Minimum activation amount", _money(_num(arr.get("min_activation"))) if _num(arr.get("min_activation")) else "", schedule="Schedule 1"),
        _pv("Controlled account", arr.get("controlled_account"), schedule="Schedule 1"),
        _pv("ACH account", arr.get("ach_account"), schedule="Schedule 1"),
        _pv("Approved use of funds", _money(sum(_num(v) for k, v in (arr.get("use_of_funds") or {}).items() if k != "other_label")) if isinstance(arr.get("use_of_funds"), dict) and any(_num(v) for k, v in arr["use_of_funds"].items() if k != "other_label") else "", schedule="Schedule 1"),
        _pv("Final funding documents executed on", arr.get("funding_docs_executed_date"), schedule="Certificate"),
        _pv("Audit discrepancy threshold", f"{_num(arr.get('audit_discrepancy_threshold')):g}%" if _num(arr.get("audit_discrepancy_threshold")) else "", schedule="§9.5"),
        _pv("Right-of-first-review threshold", _money(_num(arr.get("review_threshold"))) if _num(arr.get("review_threshold")) else "", schedule="§10.7"),
        _pv("Relationship manager compensation", ", ".join(dict(RM_COMP_OPTIONS).get(k, k) for k in (arr.get("rm_comp_categories") or [])) or "", schedule="Schedule 2"),
        _pv("Compensation in the cost of financing", arr.get("financing_cost_included"), schedule="Schedule 3"),
        _pv("SBA status", arr.get("sba_status"), schedule="Schedule 3"),
        _pv("Protected Funding Source", arr.get("protected_source"), schedule="Schedule 4"),
    ]


# ---------------------------------------------------------------------------
# the whole thing
# ---------------------------------------------------------------------------

def funding_attention(arr: dict[str, Any]) -> list[dict[str, Any]]:
    """Stage-two consistency rules over the funding facility (Schedule 1 / 5) and the closing schedules.
    Blanks are reported by field_attention; these fire only on filled values."""
    out: list[dict[str, Any]] = []

    def d(key: str) -> date | None:
        v = str(arr.get(key) or "").strip()
        try:
            return date.fromisoformat(v[:10]) if v else None
        except ValueError:
            return None

    def add(step: str, key: str, title: str, detail: str) -> None:
        out.append({"step": step, "key": key, "title": title, "detail": detail})

    funding, activation, commencement, maturity, docs = (d("funding_date"), d("activation_date"), d("commencement"), d("maturity"), d("funding_docs_executed_date"))
    if funding and activation and activation < funding:
        add("funding", "activation_date", "Activation date is earlier than actual funding", "§1.3: the Activation Date may not be earlier than the date Actual Funding occurs.")
    if funding and commencement and commencement < funding:
        add("funding", "commencement", "Production commencement is earlier than funding", "§5.1: the Production Commencement Date should allow an implementation period after Actual Funding.")
    if funding and maturity and maturity <= funding:
        add("funding", "maturity", "Maturity is not after the funding date", "The original maturity date must fall after Actual Funding.")
    if funding and docs and docs > funding:
        add("funding", "funding_docs_executed_date", "Funding documents dated after funding", "Certificate line 1: the final Funding Documents are executed on or before Actual Funding.")
    funded = _num(arr.get("funded_amount"))
    min_act = _num(arr.get("min_activation"))
    if funded and min_act and funded < min_act:
        add("funding", "funded_amount", "Funded amount is below the minimum activation amount", "§1.16 / §2.4: a first disbursement below the Minimum Activation Amount does not activate the agreement.")
    if arr.get("sizing") != "fixed":
        add("advance", "sizing", "The advance is not fixed to the funded amount", "On the final the advance is the amount actually funded; the term sheet fixes it.")
    if str(arr.get("funding_party") or "") == "Lender" and not str(arr.get("funding_party_name") or "").strip():
        add("funding", "funding_party_name", "Lender is not named", "Schedule 1 and the certificate name the Funding Party.")
    uof = arr.get("use_of_funds") if isinstance(arr.get("use_of_funds"), dict) else {}
    total = sum(_num(v) for k, v in uof.items() if k != "other_label")
    if funded and total and abs(total - funded) > 1.0:
        add("funding", "use_of_funds", "Use of funds does not add up to the funded amount", f"Allocated {_money(total)} against {_money(funded)} funded. Schedule 1 must account for the whole facility.")
    owners = arr.get("owners") if isinstance(arr.get("owners"), list) else []
    if owners:
        pct = sum(_num(o.get("pct")) for o in owners if isinstance(o, dict))
        if abs(pct - 100.0) > 0.01:
            add("parties", "owners", "Ownership does not total 100.00%", f"§9.2: the ownership schedule totals {pct:g}%.")
    naics = str(arr.get("identity_naics") or "").strip()
    if naics and not (naics.isdigit() and len(naics) == 6):
        add("parties", "identity_naics", "NAICS is not six digits", "§9.1 requires the exact six-digit NAICS activity.")
    if str(arr.get("financing_cost_included") or "") == "Yes" and not str(arr.get("financing_cost_explain") or "").strip():
        add("disclosures", "financing_cost_explain", "Financing-cost inclusion is not explained", "Schedule 3: explain how compensation is included in the cost of financing.")
    thr = _num(arr.get("audit_discrepancy_threshold"))
    if arr.get("audit_discrepancy_threshold") not in ("", None) and not (0 < thr <= 100):
        add("thresholds", "audit_discrepancy_threshold", "Audit discrepancy threshold is out of range", "§9.5: a percentage above 0 and at most 100.")
    return out


def compute(arrangement: dict[str, Any] | None, *, stage: int = 1) -> dict[str, Any]:
    """Everything the UI, the PDF and the send gate need, in one JSON-safe dict."""
    arr = {**empty_arrangement(), **(arrangement or {})}
    units = _num(arr.get("monthly_units"))
    e = portfolio_econ(units, arr.get("products"))
    adv = advance_econ(arr, e)
    thr_rows, thr_attention = threshold_rows(arr, e)
    dt = derived_thresholds(arr, e)
    coverage_amount = _num(arr.get("monthly_program_coverage_amount")) or _num(arr.get("debt_service"))
    remittance_req = max(_num(_thr_val(arr.get("thresholds"), "remittance", dt["remittance"]["req"])),
                         coverage_amount * (A3_GUIDELINE["remittance_pct_of_debt_service"] / 100))
    coverage = (e.repay_m / remittance_req) * 100 if remittance_req > 0 else 0.0
    build = buildout(arr, e, adv)
    proj = projection(e, adv)

    lot_units = _num(arr.get("lot_units"))
    lot = {
        "lot_value": lot_units * _num(arr.get("avg_cost")),
        "months_of_inventory": (lot_units / e.units) if lot_units and e.units else None,
        "sell_through_pct": (e.units / lot_units * 100) if lot_units else None,
    }
    markup_m = e.markup_m  # per-product dollars, summed over the covered products
    markup_pct = (markup_m / e.gross * 100) if e.gross > 0 else 0.0
    mgmt_m = _num(arr.get("mgmt_fee"))
    vsc = e.row(PRIMARY_PRODUCT)

    attention = field_attention(arr, scope="stage_two" if stage == 2 else "stage_one")
    if stage == 2:
        attention += funding_attention(arr)
    attention += thr_attention
    attention += econ_attention(arr, e, adv, remittance_req)
    if build["build"] and build["coverage_amount"] > 0 and build["policy_funded"] < build["coverage_amount"] * 0.5:
        attention.append({
            "step": "buildout", "key": "buildout",
            "title": "Policies support less than half the program coverage target",
            "detail": (f"{_money(build['policy_funded'])} against {_money(build['coverage_amount'])} of monthly program coverage. "
                       f"The remaining coverage shortfall is {_money(build['out_of_pocket'])} a month."),
        })

    computed: dict[str, Any] = {
        "document_version": DOCUMENT_VERSION,
        "stage": stage,
        "econ": {
            "units": e.units, "rows": [r.as_dict() for r in e.rows], "on": [r.key for r in e.on],
            "covered_labels": [r.label for r in e.on],
            "contracts": e.contracts, "gross": e.gross, "cur_contracts": e.cur_contracts, "cur_gross": e.cur_gross,
            "d_contracts": e.d_contracts, "d_gross": e.d_gross, "d_gross_term": e.d_gross * adv.term,
            "repay_m": e.repay_m, "comm_m": e.comm_m, "admin_m": e.admin_m, "reserve_m": e.reserve_m,
            "max_term": e.max_term,
            "blended_attach": (e.contracts / e.units) if e.units else None,
            "cur_per_vehicle": (e.cur_contracts / e.units) if e.units else None,
            "cost_same": e.cost_same, "savings_m": e.savings_m,
            "stack_m": e.stack_m, "cushion_m": e.cushion_m, "room_m": e.room_m, "markup_m": e.markup_m,
            "d_gross_from_attach": e.d_gross_from_attach, "d_gross_from_price": e.d_gross_from_price,
            # Today versus with us, on the primary product: what the dealer
            # pays now, the stack it becomes, our margin, the loan, the saving.
            "waterfall": [
                {"label": "What the dealer pays today", "value": vsc.cur_premium, "group": "today"},
                {"label": "Base product cost", "value": vsc.base, "group": "stack"},
                {"label": "Administrator fee", "value": vsc.admin, "group": "stack"},
                {"label": "Other fees", "value": vsc.other, "group": "stack"},
                {"label": "Our markup", "value": vsc.markup, "group": "margin"},
                {"label": "Carried to the loan", "value": vsc.repay, "group": "loan"},
                {"label": "What the dealer pays with us", "value": vsc.premium, "group": "total"},
                {"label": "The dealer saves", "value": vsc.savings, "group": "savings"},
            ],
        },
        "lot": lot,
        "advance": {
            "exclusivity_days": exclusivity_days(arr), "exclusivity_tier": exclusivity_tier(arr),
            "term": adv.term, "requested": adv.requested, "supported": adv.supported, "advance": adv.advance,
            "sizing": adv.sizing, "implied_rate": adv.implied_rate, "cost_rate": adv.cost_rate,
            "spread": adv.spread, "clears": adv.clears, "floor_points": SPREAD_FLOOR_POINTS,
            "bank_cost": adv.bank_cost, "orig_cost": adv.orig_cost, "prof_fees": adv.prof_fees,
            "mgmt_total": adv.mgmt_total, "loss_cost": adv.loss_cost, "total_cost": adv.total_cost,
            "total_repay": adv.total_repay,
            "cost_lines": adv.cost_lines(mgmt_m, _num(arr.get("loss_prov")), _num(arr.get("bank_cof"))),
            # Where the loan goes: the breakdown of the request, its total, and what is left of the request.
            "proceeds": proceeds_lines(arr),
            "proceeds_total": sum(float(line["amount"]) for line in proceeds_lines(arr)),
            "proceeds_gap": adv.requested - sum(float(line["amount"]) for line in proceeds_lines(arr)),
        },
        "thresholds": {
            "rows": thr_rows, "guideline": A3_GUIDELINE,
            "remittance_req": remittance_req, "coverage_pct": coverage,
            "rolling": rolling_three_month(thr_rows, remittance_req),
        },
        "buildout": build,
        "sponsor": {"markup_pct": markup_pct, "markup_m": markup_m, "mgmt_m": mgmt_m,
                    "total_over_term": (markup_m + mgmt_m) * adv.term},
        "projection": proj,
        "attention": attention,
        "attention_presentation": field_attention(arr, scope="presentation"),
        "attention_stage_two": field_attention(arr, scope="stage_two"),
    }
    computed["preview"] = {"one": preview_rows(arr, computed, stage=1), "two": preview_rows(arr, computed, stage=2)}
    return computed


def attention(arrangement: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The send gate: every reason stage one cannot go out yet."""
    return compute(arrangement)["attention"]


def presentation_attention(arrangement: dict[str, Any] | None) -> list[dict[str, Any]]:
    return field_attention({**empty_arrangement(), **(arrangement or {})}, scope="presentation")


# ---------------------------------------------------------------------------
# normalisation, snapshots and hashing
# ---------------------------------------------------------------------------

def normalize_changes(changes: dict[str, Any]) -> dict[str, Any]:
    """Coerce a PATCH body onto the arrangement shape. Unknown keys are dropped;
    numbers are stored as numbers or ""; products/thresholds are merged per key."""
    out: dict[str, Any] = {}
    for key, value in (changes or {}).items():
        if key == "products" and isinstance(value, dict):
            prods: dict[str, Any] = {}
            for pk, pv_ in value.items():
                if pk not in PRODUCT_KEYS or not isinstance(pv_, dict):
                    continue
                row: dict[str, Any] = {}
                for f in PRODUCT_FIELDS:
                    if f not in pv_:
                        continue
                    row[f] = bool(pv_[f]) if f == "on" else _coerce_number(pv_[f])
                prods[pk] = row
            out["products"] = prods
        elif key == "thresholds" and isinstance(value, dict):
            out["thresholds"] = {tk: _coerce_number(tv) for tk, tv in value.items() if tk in THRESHOLD_KEYS}
        elif key in FIELD_KEYS:
            rule = FIELD_RULES_BY_KEY[key]
            if rule.kind in ("rows", "lines"):
                out[key] = _normalize_rows(rule, value)
            elif rule.kind == "money_group":
                group = value if isinstance(value, dict) else {}
                out[key] = {k: _coerce_number(group.get(k)) for k, _ in USE_OF_FUNDS_KEYS}
                out[key]["other_label"] = "" if group.get("other_label") is None else str(group.get("other_label")).strip()
            elif rule.kind == "number":
                out[key] = _coerce_number(value)
            elif rule.kind == "multiselect":
                out[key] = [str(v).strip() for v in (value or []) if str(v).strip()] if isinstance(value, (list, tuple)) else (
                    [s.strip() for s in str(value).split(",") if s.strip()] if value else []
                )
            else:
                out[key] = "" if value is None else str(value).strip()
    return out


def _normalize_rows(rule: FieldRule, value: Any) -> list[dict[str, Any]]:
    """Rows onto the rule's columns: numbers coerced, text stripped, empty rows dropped, capped."""
    rows: list[dict[str, Any]] = []
    for row in (value or []) if isinstance(value, (list, tuple)) else []:
        if not isinstance(row, dict):
            continue
        clean = {c: (_coerce_number(row.get(c)) if kind == "number" else ("" if row.get(c) is None else str(row.get(c)).strip())) for c, kind in rule.columns}
        if any(v not in ("", None) for v in clean.values()):
            rows.append(clean)
    return rows[: rule.max_rows] if rule.max_rows else rows


def _coerce_number(value: Any) -> float | int | str:
    if value is None or value == "" or isinstance(value, bool):
        return ""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return ""
    if math.isnan(n) or math.isinf(n):
        return ""
    return int(n) if n.is_integer() else n


def merge_changes(arrangement: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
    base = {**empty_arrangement(), **(arrangement or {})}
    normalized = normalize_changes(changes)
    for key, value in normalized.items():
        if key == "products":
            merged = {k: {**DEFAULT_PRODUCT, **(base["products"].get(k) or {})} for k in PRODUCT_KEYS}
            for pk, row in value.items():
                merged[pk].update(row)
            base["products"] = merged
        elif key == "thresholds":
            base["thresholds"] = {**(base.get("thresholds") or {}), **value}
        else:
            base[key] = value
    return base


def jsonable(value: Any) -> Any:
    """Stringify UUIDs, dates and Decimals before a JSONB write."""
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    if isinstance(value, (uuid.UUID, datetime, date)):
        return value.isoformat() if not isinstance(value, uuid.UUID) else str(value)
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    return value


def canonical_json(value: Any) -> str:
    return json.dumps(jsonable(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def snapshot_hash(arrangement: dict[str, Any], *, extra: dict[str, Any] | None = None) -> str:
    payload = {"document_version": DOCUMENT_VERSION, "arrangement": arrangement, "extra": extra or {}}
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def canonical_snapshot(arrangement: dict[str, Any], computed: dict[str, Any], *,
                       sponsor: dict[str, Any] | None, parties: dict[str, Any] | None) -> dict[str, Any]:
    return jsonable({
        "document_version": DOCUMENT_VERSION,
        "arrangement": arrangement,
        "computed": computed,
        "sponsor": sponsor or {},
        "parties": parties or {},
    })


def money(n: float | None) -> str:
    return _money(n)


def pct(n: float) -> str:
    return _pct(n)


# ---------------------------------------------------------------------------
# term sheet → final package
# ---------------------------------------------------------------------------

def validate_terms(terms: dict[str, Any], stage_one: dict[str, Any] | None = None) -> list[str]:
    """Human-readable problems with a term sheet; empty when it can be recorded."""
    errors: list[str] = []
    approved = _num(terms.get("approved_amount"))
    min_act = _num(terms.get("min_activation_amount"))
    if approved <= 0:
        errors.append("Approved amount must be above zero.")
    if min_act <= 0:
        errors.append("Minimum activation amount must be above zero.")
    if approved and min_act and min_act > approved:
        errors.append("Minimum activation amount cannot exceed the approved amount.")
    if _num(terms.get("rate_pct")) < 0:
        errors.append("Rate cannot be negative.")
    if int(_num(terms.get("term_months"))) <= 0:
        errors.append("Term must be at least one month.")
    if _num(terms.get("monthly_debt_service")) <= 0:
        errors.append("Monthly debt service must be above zero.")
    if not str(terms.get("funding_party_name") or "").strip():
        errors.append("Name the funding party.")
    if str(terms.get("funding_party_kind") or "") not in FUNDING_PARTIES:
        errors.append("Choose the funding party kind.")
    if not str(terms.get("facility_type") or "").strip():
        errors.append("Choose the facility type.")

    def d(key: str) -> date | None:
        v = terms.get(key)
        if isinstance(v, date):
            return v
        v = str(v or "").strip()
        try:
            return date.fromisoformat(v[:10]) if v else None
        except ValueError:
            errors.append(f"{key.replace('_', ' ').capitalize()} is not a valid date.")
            return None

    funding, activation, commencement, maturity, first_payment = (
        d("expected_funding_date"),
        d("activation_date"),
        d("commencement_date"),
        d("maturity_date"),
        d("first_payment_date"),
    )
    if funding and activation and activation < funding:
        errors.append("Activation date may not be earlier than the funding date.")
    if funding and commencement and commencement < funding:
        errors.append("Production commencement may not be earlier than the funding date.")
    if funding and maturity and maturity <= funding:
        errors.append("Maturity must fall after the funding date.")
    if activation and commencement and activation > commencement:
        errors.append("Activation date may not fall after production commencement.")
    if activation and maturity and maturity <= activation:
        errors.append("Maturity must fall after the activation date.")
    if commencement and maturity and maturity <= commencement:
        errors.append("Maturity must fall after production commencement.")
    if funding and first_payment and first_payment < funding:
        errors.append("First payment may not be earlier than funding or opening.")
    if maturity and first_payment and first_payment > maturity:
        errors.append("First payment may not fall after maturity.")
    uof = terms.get("use_of_funds") if isinstance(terms.get("use_of_funds"), dict) else {}
    total = sum(_num(v) for k, v in uof.items() if k != "other_label")
    facility_kind = str(terms.get("facility_kind") or "")
    initial_draw = _num(terms.get("initial_draw_amount"))
    revolving_draw = facility_kind in {"revolving_loc", "heloc", "hybrid"} and terms.get("initial_draw_amount") is not None
    use_of_funds_target = initial_draw if revolving_draw else approved
    if total and use_of_funds_target >= 0 and abs(total - use_of_funds_target) > 1.0:
        target_label = "initial draw" if revolving_draw else "approved amount"
        errors.append(
            f"Use of funds ({_money(total)}) must add up to the {target_label} ({_money(use_of_funds_target)})."
        )
    return errors


def apply_term_sheet(arrangement: dict[str, Any], sheet: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Write the term sheet onto the final's arrangement. Returns (arrangement, applied {key: {before, after}})."""
    arr = {**empty_arrangement(), **(arrangement or {})}

    def iso(v: Any) -> str:
        if isinstance(v, (date, datetime)):
            return v.isoformat()[:10]
        return str(v or "").strip()[:10]

    approved = _num(sheet.get("approved_amount"))
    initial_draw = _num(sheet.get("initial_draw_amount")) if sheet.get("initial_draw_amount") is not None else approved
    monthly_payment = _num(sheet.get("monthly_equivalent_payment")) or _num(sheet.get("monthly_debt_service"))
    monthly_coverage = _num(sheet.get("monthly_program_coverage_amount")) or monthly_payment
    writes: dict[str, Any] = {
        "requested": approved or "",
        "sizing": "fixed",
        "funded_amount": initial_draw or "",
        "dealer_cof": _num(sheet.get("rate_pct")),
        "term": int(_num(sheet.get("term_months"))) or "",
        # Existing final-package math treats ``debt_service`` as the program
        # coverage input. Keep the actual payment snapshot separately so an IO
        # or non-monthly facility is not misrepresented as that covenant value.
        "debt_service": monthly_coverage or "",
        "monthly_equivalent_payment": monthly_payment or "",
        "monthly_program_coverage_amount": monthly_coverage or "",
        "min_activation": _num(sheet.get("min_activation_amount")) or "",
        "facility_type": str(sheet.get("facility_type") or ""),
        "funding_party": str(sheet.get("funding_party_kind") or ""),
        "funding_party_name": str(sheet.get("funding_party_name") or ""),
        "funding_date": iso(sheet.get("expected_funding_date")),
        "activation_date": iso(sheet.get("activation_date")),
        "commencement": iso(sheet.get("commencement_date")),
        "maturity": iso(sheet.get("maturity_date")),
    }
    for key in TERM_SHEET_KEYS:
        if key in writes or key in {
            "requested", "sizing", "funded_amount", "dealer_cof", "term", "debt_service", "min_activation",
            "facility_type", "funding_party", "funding_party_name", "funding_date", "activation_date",
            "commencement", "maturity", "use_of_funds",
        }:
            continue
        if key in sheet and sheet.get(key) is not None:
            writes[key] = sheet.get(key)
    uof = sheet.get("use_of_funds") if isinstance(sheet.get("use_of_funds"), dict) else None
    if uof is not None:
        writes["use_of_funds"] = {k: _coerce_number(uof.get(k)) for k, _ in USE_OF_FUNDS_KEYS} | {"other_label": str(uof.get("other_label") or "")}
    if str(sheet.get("funding_party_kind") or "") == "Lender" and sheet.get("funding_party_name"):
        writes.update({
            "protected_1_name": str(sheet.get("funding_party_name")), "protected_1_rel": "Funding Party",
            "protected_1_date": iso(sheet.get("expected_funding_date")), "protected_1_txn": "Funding Facility",
            "protected_source": str(sheet.get("funding_party_name")),
        })
    applied: dict[str, Any] = {}
    for key, value in writes.items():
        before = arr.get(key)
        if before != value:
            applied[key] = {"before": jsonable(before), "after": jsonable(value)}
        arr[key] = value
    return arr, applied


# ---------------------------------------------------------------------------
# original vs final
# ---------------------------------------------------------------------------

_DEALER_HIDDEN_KEYS = frozenset({"bank_cof", "orig_cost", "prof_fees", "mgmt_fee", "loss_prov"})


def _fmt(value: Any, fmt: str) -> str:
    if value in (None, "", []):
        return "—"
    if fmt == "money":
        return _money(_num(value))
    if fmt == "pct":
        return _pct(_num(value))
    if fmt == "count":
        n = _num(value)
        return f"{int(n):,}" if float(n).is_integer() else f"{n:,.2f}"
    if fmt == "bool":
        return "Yes" if value else "No"
    if isinstance(value, (list, tuple)):
        return ", ".join(str(v) for v in value)
    return str(value)


def arrangement_diff(original: dict[str, Any], final: dict[str, Any]) -> dict[str, Any]:
    """Rows comparing the executed stage-one snapshot with the final draft.
    `original`/`final` carry {arrangement, computed, sponsor?, parties?}. Values are pre-formatted."""
    oa = {**empty_arrangement(), **((original or {}).get("arrangement") or {})}
    fa = {**empty_arrangement(), **((final or {}).get("arrangement") or {})}
    oc = (original or {}).get("computed") or compute(oa, stage=1)
    fc = (final or {}).get("computed") or compute(fa, stage=2)
    rows: list[dict[str, Any]] = []

    def row(section: str, key: str, label: str, fmt: str, before: Any, after: Any, *, dealer_visible: bool = True, original_blank: bool = False) -> None:
        b, a = _fmt(before, fmt), _fmt(after, fmt)
        rows.append({"section": section, "key": key, "label": label, "format": fmt, "before": b, "after": a,
                     "changed": b != a, "original_blank": original_blank, "dealer_visible": dealer_visible})

    # Facility and terms
    for key, label, fmt in (("facility_type", "Facility type", "text"), ("facility_kind", "Facility kind", "text"),
                            ("repayment_structure", "Repayment structure", "text"), ("payment_frequency", "Payment frequency", "text"),
                            ("requested", "Approved / requested amount", "money"),
                            ("term", "Term (months)", "count"), ("dealer_cof", "Rate / dealer cost of funds", "pct"),
                            ("debt_service", "Monthly program coverage amount", "money"),
                            ("monthly_equivalent_payment", "Monthly payment equivalent", "money"),
                            ("monthly_program_coverage_amount", "Monthly program coverage amount", "money"),
                            ("initial_draw_amount", "Initial draw", "money"), ("balloon_amount", "Balloon at maturity", "money"),
                            ("min_activation", "Minimum activation amount", "money"),
                            ("exclusivity", "Exclusivity window (days)", "count"), ("funding_party", "Funding party", "text"),
                            ("funding_party_name", "Funding party legal name", "text"), ("funding_date", "Funding date", "text"),
                            ("activation_date", "Activation date", "text"), ("commencement", "Production commencement", "text"),
                            ("maturity", "Maturity", "text"), ("funded_amount", "Funded amount", "money")):
        row("Facility and terms", key, label, fmt, oa.get(key), fa.get(key), original_blank=oa.get(key) in ("", None))
    olines, flines = proceeds_lines(oa), proceeds_lines(fa)
    for i in range(max(len(olines), len(flines))):
        o = olines[i] if i < len(olines) else None
        f = flines[i] if i < len(flines) else None
        label = (f or o or {}).get("label") or f"line {i + 1}"
        row("Facility and terms", f"proceeds.{i}", f"Where the loan goes — {label}", "money",
            o["amount"] if o and o["entered"] else None, f["amount"] if f and f["entered"] else None,
            original_blank=not (o and o["entered"]))
    if olines or flines:
        row("Facility and terms", "proceeds.total", "Where the loan goes — total", "money",
            oc["advance"].get("proceeds_total") or None, fc["advance"].get("proceeds_total") or None,
            original_blank=not any(o["entered"] for o in olines))
    for key, label, fmt in (("advance", "Advance", "money"), ("sizing", "Sizing", "text"), ("implied_rate", "Implied return", "pct"),
                            ("cost_rate", "Programme cost rate", "pct"), ("spread", "Spread (points)", "pct"), ("clears", "Clears underwriting", "bool")):
        row("Facility and terms", f"advance.{key}", label, fmt, oc["advance"].get(key), fc["advance"].get(key),
            dealer_visible=key in ("advance", "sizing"))
    # Covered products
    orows = {r["key"]: r for r in oc["econ"]["rows"]}
    frows = {r["key"]: r for r in fc["econ"]["rows"]}
    for pk in PRODUCT_KEYS:
        o, f = orows.get(pk, {}), frows.get(pk, {})
        row("Covered products", f"products.{pk}.on", f"{PRODUCT_LABELS[pk]} — covered", "bool", o.get("on"), f.get("on"))
        if o.get("on") or f.get("on"):
            # cur_rate and cur_premium were absent here, so the desk could
            # rewrite the current figures between the commitment and the final
            # and the comparison stayed silent about it.
            for fld, label, fmt in (("cur_rate", "current attachment", "pct"), ("cur_premium", "current premium", "money"),
                                    ("rate", "new attachment", "pct"), ("premium", "new premium", "money"), ("repay", "repayment withheld", "money"),
                                    ("comm_pct", "commission", "pct"), ("admin", "admin fee", "money"), ("retention_pct", "retention", "pct"), ("term", "term (months)", "count"),
                                    ("base", "base cost", "money"), ("other", "other fees", "money"), ("markup", "markup / contract", "money"), ("stack", "fee stack", "money")):
                row("Covered products", f"products.{pk}.{fld}", f"{PRODUCT_LABELS[pk]} — {label}", fmt, o.get(fld), f.get(fld),
                    dealer_visible=fld not in ("base", "markup", "comm_pct"), original_blank=fld not in o)
    for key, label in (("contracts", "Contracts / month"), ("gross", "Gross / month"), ("repay_m", "Repayment / month")):
        row("Covered products", f"econ.{key}", label, "money" if key != "contracts" else "count", oc["econ"].get(key), fc["econ"].get(key))
    # Operative thresholds
    othr = {r["key"]: r for r in oc["thresholds"]["rows"] if r.get("editable")}
    fthr = {r["key"]: r for r in fc["thresholds"]["rows"] if r.get("editable")}
    for key in THRESHOLD_KEYS:
        fmt = (fthr.get(key) or othr.get(key) or {}).get("format", "count")
        row("Operative thresholds", f"thresholds.{key}", THRESHOLD_LABELS[key], fmt, (othr.get(key) or {}).get("operative"), (fthr.get(key) or {}).get("operative"))
    row("Operative thresholds", "thresholds.remittance_req", "Remittance covenant", "money", oc["thresholds"].get("remittance_req"), fc["thresholds"].get("remittance_req"))
    for i, r in enumerate(fc["thresholds"].get("rolling", [])):
        o = (oc["thresholds"].get("rolling") or [{}] * 10)[i] if i < len(oc["thresholds"].get("rolling") or []) else {}
        row("Operative thresholds", f"rolling.{i}", f"Rolling three-month — {r['label']}", r["format"], o.get("value"), r.get("value"))
    row("Operative thresholds", "audit_discrepancy_threshold", "Audit discrepancy threshold", "pct", oa.get("audit_discrepancy_threshold"), fa.get("audit_discrepancy_threshold"), original_blank=True)
    row("Operative thresholds", "review_threshold", "Right-of-first-review threshold", "money", oa.get("review_threshold"), fa.get("review_threshold"), original_blank=True)
    # Shortfall and cure
    for key, label, fmt in (("cadence", "Shortfall cadence", "text"), ("cure_days", "Cure period (business days)", "count"),
                            ("corrective", "Corrective period", "text"), ("adj", "Rate adjustment", "text"), ("adj_value", "Adjustment value", "count"),
                            ("exclusions", "Approved exclusions", "text"), ("exclusion_1", "Approved exclusion 1", "text"),
                            ("exclusion_2", "Approved exclusion 2", "text"), ("exclusion_3", "Approved exclusion 3", "text")):
        row("Shortfall and cure", key, label, fmt, oa.get(key), fa.get(key), original_blank=oa.get(key) in ("", None))
    # Parties and sponsor
    for key, label in (("dealer_name", "Dealer legal name"), ("dealer_entity", "Dealer entity type"), ("dealer_state", "Dealer state of formation"),
                       ("dealer_address", "Dealer address"), ("dealer_signer_name", "Dealer signer"), ("sponsor_name", "Sponsor"),
                       ("sponsor_entity", "Sponsor entity type"), ("sponsor_state", "Sponsor state"), ("sponsor_platform", "Sponsor platform"),
                       ("rm_name", "Relationship manager"), ("rm_email", "Relationship manager email")):
        row("Parties and sponsor", key, label, "text", oa.get(key), fa.get(key))
    osp = (original or {}).get("sponsor") or {}
    fsp = (final or {}).get("sponsor") or {}
    row("Parties and sponsor", "sponsor.agreement", "Sponsor referral-protection agreement", "text",
        (osp.get("agreement") or {}).get("contract_number"), (fsp.get("agreement") or {}).get("contract_number"))
    # Baseline (Schedule E vs Addendum A.1)
    for key, label, fmt in (("base_from", "Baseline from", "text"), ("base_through", "Baseline through", "text"),
                            ("monthly_units", "Average monthly retail units", "count"), ("lot_units", "Vehicles in the lot", "count"),
                            ("cancels", "Cancellations / month", "count"), ("chargebacks", "Chargebacks / month", "count"), ("evidence", "Evidence relied upon", "text")):
        row("Baseline", key, label, fmt, oa.get(key), fa.get(key))
    # Closing schedules (original side blank by nature)
    for key, label, fmt in (("controlled_account", "Controlled account", "text"), ("ach_account", "ACH account", "text"),
                            ("funding_docs_executed_date", "Funding documents executed on", "text"), ("protected_source", "Protected Funding Source", "text"),
                            ("financing_cost_included", "Compensation in the cost of financing", "text"), ("sba_status", "SBA status", "text")):
        row("Closing schedules", key, label, fmt, None, fa.get(key), original_blank=True, dealer_visible=key not in ("financing_cost_included",))
    uof = fa.get("use_of_funds") if isinstance(fa.get("use_of_funds"), dict) else {}
    for k, label in USE_OF_FUNDS_KEYS:
        row("Closing schedules", f"use_of_funds.{k}", f"Use of funds — {label}", "money", None, uof.get(k), original_blank=True)
    changed = sum(1 for r in rows if r["changed"])
    return {"rows": rows, "changed_count": changed}
