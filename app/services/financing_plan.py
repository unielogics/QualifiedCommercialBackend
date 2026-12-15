"""Version the internal financing worksheet without writing offers or posting funding."""

from datetime import UTC, datetime
from itertools import combinations
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import JSON, column, func, select, true

from app.models.financing_plan import FinancingPlanRevision
from app.schemas.financing_plan import (
    FinancingDecisionsWrite,
    FinancingHistoryEntry,
    FinancingLoan,
    FinancingLoanHistory,
    FinancingPlan,
    FinancingPlanWrite,
    FinancingRecord,
    LoanDecision,
    SavedPayoff,
    ServicedLoan,
)
from app.services import application_profiles, financial_cockpit, servicing_portfolio
from app.services.financial_workspace import lock_financial_profile
from app.services.funding_programs import new_loan_ucc_by_program
from app.services.loan_schedule import build_schedule
from app.services.local_time import firm_today


class _Snapshot(BaseModel):
    plan: FinancingPlan | None = None
    # Retain the last sequence number of removed IDs so old decisions cannot be replayed.
    versions: dict[UUID, int] = Field(default_factory=dict)
    decisions: dict[UUID, LoanDecision] = Field(default_factory=dict)
    payoffs: dict[str, SavedPayoff] = Field(default_factory=dict)

    @property
    def loans(self):
        return {loan.id: loan for loan in self.plan.loans} if self.plan else {}


async def _latest(db, profile, expected_revision=None):
    if expected_revision is not None:
        # Serializes even two first-time saves. Debt edits use this same lock order.
        await lock_financial_profile(db, profile)
        await db.refresh(profile)
    row = await db.scalar(
        select(FinancingPlanRevision)
        .where(FinancingPlanRevision.profile_id == profile.id)
        .order_by(FinancingPlanRevision.revision.desc())
        .limit(1)
    )
    if expected_revision is not None and expected_revision != (row.revision if row else 0):
        raise HTTPException(
            409, "The financing plan changed in another session. Reload before saving."
        )
    return row, _Snapshot.model_validate(row.snapshot) if row else _Snapshot()


async def _record(db, profile, user, row, state):
    portfolio = await servicing_portfolio.portfolio_rows(
        db, user, firm_today(), profile_id=profile.id
    )
    return FinancingRecord(
        profile_id=profile.id,
        revision=row.revision if row else 0,
        updated_at=row.recorded_at if row else None,
        plan=state.plan,
        versions={key: state.versions[key] for key in state.loans},
        decisions=state.decisions,
        payoffs=state.payoffs,
        new_loan_ucc_by_program=await new_loan_ucc_by_program(db),
        servicing=[
            ServicedLoan(
                id=item["id"],
                name=item["creditor_name"] or item["closing_reference"] or "Serviced loan",
                principal=item["original_principal_cents"] / 100,
                closed_on=item["closed_on"],
                status=item["status"],
            )
            for item in portfolio
        ],
    )


async def read(db, profile, user):
    return await _record(db, profile, user, *await _latest(db, profile))


def _history_query(profile_id: UUID, loan_id: UUID, dialect: str):
    # Expand only the loan array on this profile's revisions. Do not return the file
    # snapshot, other proposals, or their decision notes to the application layer.
    revision = FinancingPlanRevision
    data = revision.snapshot
    key = str(loan_id)
    expand = func.json_each if dialect == "sqlite" else func.json_array_elements
    rows = expand(data["plan"]["loans"]).table_valued(column("value", JSON))
    return (
        select(
            revision.revision,
            revision.recorded_at,
            data["versions"][key].as_integer().label("version"),
            rows.c.value.label("loan"),
            data["decisions"][key].label("decision"),
        )
        .select_from(revision)
        .join(rows, true())
        .where(revision.profile_id == profile_id, rows.c.value["id"].as_string() == key)
        .order_by(revision.revision)
    )


async def history(db, profile_id: UUID, loan_id: UUID):
    query = _history_query(profile_id, loan_id, db.get_bind().dialect.name)
    entries = []
    previous = None
    # Keep the first timestamp for each change, then present the newest event first.
    async for row in await db.stream(query):
        current = row.version, row.loan, row.decision
        if current != previous:
            entries.append(FinancingHistoryEntry.model_validate(row._mapping))
            previous = current
    if not entries:
        raise HTTPException(404, "This loan has no saved versions on this file.")
    entries.reverse()
    return FinancingLoanHistory(profile_id=profile_id, loan_id=loan_id, entries=entries)


async def _append(db, profile, user, revision, state, action, loan_ids):
    row = FinancingPlanRevision(
        profile_id=profile.id,
        revision=revision + 1,
        recorded_by=user.id,
        recorded_at=datetime.now(UTC),
        snapshot=state.model_dump(mode="json"),
    )
    db.add(row)
    await db.flush()
    await application_profiles.log_profile_action(
        db,
        profile,
        user,
        f"financing_plan.{action}",
        f"Updated the internal financing worksheet ({action}, revision {row.revision}).",
        metadata={"revision": row.revision, "loan_ids": [str(key) for key in loan_ids]},
    )
    return await _record(db, profile, user, row, state)


def _validate_assignments(plan: FinancingPlan) -> None:
    loans = {loan.id: loan for loan in plan.loans}
    if len(loans) != len(plan.loans):
        raise HTTPException(422, "Each financing loan needs a unique ID.")
    ends = {loan.id: loan.start_month + loan.term_months for loan in plan.loans}
    selected = [loan for loan in plan.loans if loan.included]
    replaced = set()
    for loan in plan.loans:
        for peer_id in loan.linked_ids:
            peer = loans.get(peer_id)
            if (
                not peer
                or loan.id not in peer.linked_ids
                or not (loan.stackable and peer.stackable)
            ):
                raise HTTPException(
                    422, f"Link {loan.name} only to other mutually stackable loans."
                )
        if loan.takeout_id:
            prior = loans.get(loan.takeout_id)
            if (
                not prior
                or not prior.start_month < loan.start_month < prior.start_month + prior.term_months
            ):
                raise HTTPException(
                    422, "A takeout must start after the earlier loan starts and before it matures."
                )
            if loan.included:
                if not prior.included or prior.id in replaced:
                    raise HTTPException(
                        422, "Include the earlier loan and select only one takeout for it."
                    )
                replaced.add(prior.id)
                ends[prior.id] = loan.start_month
    for left, right in combinations(selected, 2):
        if set(left.debt_ids).intersection(right.debt_ids):
            raise HTTPException(422, f"{left.name} and {right.name} cannot pay off the same debt.")
        if (
            left.start_month < ends[right.id]
            and right.start_month < ends[left.id]
            and right.id not in left.linked_ids
        ):
            raise HTTPException(
                422, f"{left.name} and {right.name} overlap. Link them as stackable or select one."
            )


async def _payoffs(db, profile, loans):
    # Confirm file ownership from the same accepted/legacy projection as Financials.
    # Do not persist a changing per-day balance estimate as a change to saved terms.
    assigned = {key for loan in loans for key in loan.debt_ids}
    if not assigned:
        return {}
    cockpit = await financial_cockpit.load_cockpit(db, profile)
    result = {}
    for debt in cockpit["debt"]["obligations"]:
        key = debt["id"]
        if key in assigned:
            result[key] = SavedPayoff.model_validate(debt)
    if assigned != result.keys():
        raise HTTPException(
            409, "A selected debt is no longer on this file. Review the payoff selections."
        )
    return result


def _terms(loan: FinancingLoan):
    # An alternative's position and selection do not change its terms.
    value = loan.model_dump(exclude={"included"})
    for key in ("linked_ids", "collateral", "debt_ids"):
        value[key] = sorted(value[key])
    return value


def _revise(previous: _Snapshot, plan: FinancingPlan, payoffs: dict) -> _Snapshot:
    old = previous.loans
    current = {loan.id: loan for loan in plan.loans}
    changed = set()
    for key, decision in previous.decisions.items():
        if decision.closing == "funded" and key not in current:
            raise HTTPException(409, "A loan tracked as funded cannot be removed.")
        if (
            (key not in current or not current[key].included)
            and decision.client in {"sent", "accepted"}
            and decision.closing not in {"lost", "funded"}
        ):
            raise HTTPException(
                409, "Resolve the open client offer before removing or excluding this loan."
            )

    state = _Snapshot(plan=plan, versions=previous.versions.copy(), payoffs=payoffs)
    for loan in sorted(plan.loans, key=lambda item: item.start_month):
        key = loan.id
        decision = previous.decisions.get(key)
        archived = decision and decision.closing == "funded" and not loan.included
        # Re-dating a future scenario changes active loan versions, but does not
        # reprice an archived takeout just because its predecessor was re-dated.
        terms_changed = (
            key not in old
            or _terms(loan) != _terms(old[key])
            or loan.takeout_id in changed
            or any(previous.payoffs.get(debt) != payoffs.get(debt) for debt in loan.debt_ids)
        )
        if terms_changed:
            changed.add(key)
        if terms_changed or (not archived and previous.plan.funding_date != plan.funding_date):
            if decision and decision.closing == "funded":
                raise HTTPException(
                    409, f"{loan.name} is tracked as funded. Its saved terms are locked."
                )
            state.versions[key] = state.versions.get(key, 0) + 1
        elif decision:
            state.decisions[key] = decision
    return state


async def save(db, profile, user, payload: FinancingPlanWrite):
    row, previous = await _latest(db, profile, payload.expected_revision)
    plan = payload.plan
    _validate_assignments(plan)
    funded = {key for key, decision in previous.decisions.items() if decision.closing == "funded"}
    payoffs = await _payoffs(db, profile, [loan for loan in plan.loans if loan.id not in funded])
    # A later debt schedule may no longer contain debts retired at a tracked closing.
    for key in funded:
        for debt in previous.loans[key].debt_ids:
            payoffs.setdefault(debt, previous.payoffs[debt])
    state = _revise(previous, plan, payoffs)
    if state == previous:
        return await _record(db, profile, user, row, previous)
    return await _append(db, profile, user, payload.expected_revision, state, "saved", state.loans)


def _takeout(loan: FinancingLoan, amount: float, reserve: float, elapsed: int) -> float:
    """Use the same contractual schedule and month-end extra payments as the projection."""
    periods = {"monthly": 12, "weekly": 51.96, "daily": 252}[loan.frequency]
    try:
        schedule = build_schedule(
            amount,
            loan.rate_pct,
            loan.term_months,
            structure=loan.structure,
            interest_only_months=loan.io_months,
            periods_per_year=periods,
        )
    except (ValueError, ArithmeticError) as exc:
        raise HTTPException(422, f"Review the payment schedule for {loan.name}.") from exc
    balance = amount
    for row in schedule["rows"]:
        period = row["period"]
        month = int((period - 0.5) * 12 / periods) + 1
        if month > elapsed:
            break
        principal = row["principal"]
        if loan.extra_monthly and row["phase"] == "amortizing":
            principal = round(
                row["payment"] - round(balance * (loan.rate_pct / 100 / periods), 2), 2
            )
        if int((period + 0.5) * 12 / periods) + 1 > month:
            principal += loan.extra_monthly
        balance = round(balance - principal, 2)
        if balance <= 0:
            raise HTTPException(422, f"{loan.name} has no balance at the takeout date.")
    return max(0, round(balance - reserve, 2))


def _price(
    loan: FinancingLoan, payoffs: dict[str, SavedPayoff], takeout: float
) -> tuple[float, float]:
    payoff = takeout
    for key in loan.debt_ids:
        debt = payoffs[key]
        value = debt.payoff if debt.payoff is not None else debt.balance
        if value is None or value <= 0 or debt.payoff_requires_review or debt.monthly is None:
            raise HTTPException(422, f"Confirm the payoff and monthly payment for {debt.lender}.")
        payoff += value
    payoff = round(payoff, 2)
    reserve = round(payoff * loan.reserve_pct / 100, 2)
    costs = round(loan.closing_costs + reserve, 2)
    rate = loan.fee_pct / 100
    on_loan = loan.fee_basis == "loan"
    if loan.amount_mode == "built":
        base = round(payoff + loan.funds, 2)
        amount = round(
            (base + costs) / (1 - rate) if on_loan else base + costs + round(base * rate, 2), 2
        )
    else:
        amount = round(loan.amount, 2)
        fee = round(amount * rate if on_loan else max(0, amount - costs) * rate / (1 + rate), 2)
        if round(amount - payoff - costs - fee, 2) < 0:
            raise HTTPException(422, f"{loan.name} does not cover its payoffs, reserve and costs.")
    if not 0 < amount <= 1e10:
        raise HTTPException(
            422, f"Review the loan amount for {loan.name} before tracking approval."
        )
    return amount, reserve


_TRANSITIONS = {
    "desk": {
        "pending": {"approved", "exception", "declined"},
        "declined": {"approved", "exception"},
    },
    "lender": {
        "pending": {"submitted", "prequalified", "conditional", "approved", "declined"},
        "declined": {"submitted", "conditional", "approved"},
        "prequalified": {"submitted", "conditional", "approved", "declined"},
        "submitted": {"conditional", "approved", "declined"},
        "conditional": {"approved", "declined"},
    },
    "client": {
        "pending": {"sent"},
        "sent": {"accepted", "declined"},
        "declined": {"sent"},
    },
    "closing": {"pending": {"scheduled", "lost"}, "scheduled": {"funded", "lost"}},
}


def _validate_step(loan: FinancingLoan, decision: LoanDecision, old: LoanDecision | None):
    if old and old.closing == "funded":
        raise HTTPException(409, f"{loan.name} is already tracked as funded.")
    changes = [
        key for key in _TRANSITIONS if getattr(old, key, "pending") != getattr(decision, key)
    ]
    if len(changes) > 1:
        raise HTTPException(422, "Record one decision step at a time per loan.")
    if changes:
        field = changes[0]
        prior = getattr(old, field, "pending")
        new = getattr(decision, field)
        if (old and old.closing == "lost") or new not in _TRANSITIONS[field].get(prior, set()):
            raise HTTPException(422, f"Record the next available {field} step for {loan.name}.")
        if (
            prior == "conditional"
            and new == "approved"
            and any(not c.cleared for c in decision.conditions)
        ):
            raise HTTPException(422, "Clear the outstanding lender conditions before approval.")
    if not decision.note and any(
        getattr(decision, key) in {"exception", "declined", "lost", "funded"}
        for key in _TRANSITIONS
    ):
        raise HTTPException(422, "Add a note with the decision or funding details.")
    if decision.lender != "pending" and decision.desk not in {"approved", "exception"}:
        raise HTTPException(422, "Record desk approval before tracking a lender response.")
    if decision.client != "pending":
        if not loan.included and (not old or old.client != decision.client):
            raise HTTPException(422, "Include this loan before recording client delivery.")
        if decision.lender != "approved" or any(
            not condition.cleared for condition in decision.conditions
        ):
            raise HTTPException(
                422, "Record lender approval and clear all conditions before client delivery."
            )
    if decision.closing in {"scheduled", "funded"}:
        if not loan.included or decision.client != "accepted" or not decision.closing_date:
            raise HTTPException(
                422, "Include this loan, record client acceptance and set the closing date."
            )
        if decision.closing == "funded" and decision.closing_date > firm_today():
            raise HTTPException(422, "Funding cannot be tracked for a future date.")


async def track(db, profile, user, payload: FinancingDecisionsWrite):
    row, state = await _latest(db, profile, payload.expected_revision)
    loans = state.loans
    decisions = state.decisions.copy()
    affected = set()
    required = {}
    for update in payload.updates:
        key = update.loan_id
        if key in affected:
            raise HTTPException(422, "Submit each loan only once per decision update.")
        affected.add(key)
        if key not in loans or state.versions[key] != update.version:
            raise HTTPException(409, "Reload this loan and review its saved terms version.")
        loan, decision = loans[key], update.decision
        _validate_step(loan, decision, decisions.get(key))
        decisions[key] = decision
        if decision.desk in {"approved", "exception"} and decision.closing != "lost":
            while loan and loan.id not in required:
                required[loan.id] = loan
                loan = loans.get(loan.takeout_id)

    # Validate only the selected loan and its dependencies. An incomplete alternative
    # must not prevent staff tracking an unrelated, complete application.
    current = await _payoffs(
        db,
        profile,
        [
            loan
            for loan in required.values()
            if not ((prior := state.decisions.get(loan.id)) and prior.closing == "funded")
        ],
    )
    if any(state.payoffs[key] != value for key, value in current.items()):
        raise HTTPException(
            409, "A selected payoff or payment changed. Review and save the plan again."
        )
    prices = {}
    for loan in sorted(required.values(), key=lambda item: item.start_month):
        takeout = 0
        if loan.takeout_id:
            prior = loans[loan.takeout_id]
            takeout = _takeout(prior, *prices[prior.id], loan.start_month - prior.start_month)
        prices[loan.id] = _price(loan, state.payoffs, takeout)
    if state.decisions == decisions:
        return await _record(db, profile, user, row, state)
    state.decisions = decisions
    return await _append(db, profile, user, payload.expected_revision, state, "tracking", affected)
