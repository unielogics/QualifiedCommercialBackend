"""Metric engines — Stream 3.

compute_metrics is a PURE function (no IO, unit-testable) that turns trailing
monthly periods + verified add-backs + effective targets into the full metric
tree, score and tier. recompute_snapshot is the DB choke point: it loads the
inputs, calls the pure engine, persists a new immutable DealerMetricSnapshot,
writes lineage edges (which periods/add-backs/targets fed each metric), and
raises floor alerts. It flushes but never commits — callers own the
transaction boundary.
"""

from __future__ import annotations

import hashlib
import json
import types
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import financial_version_selection
from app.services.debt_terms import normalize_terms
from app.services.underwriting_intelligence import calculate_dscr

from ..models import (
    DealerAccount,
    DealerAddback,
    DealerAlert,
    DealerBusiness,
    DealerCashEvent,
    DealerDebt,
    DealerFinancialPeriod,
    DealerMetricLineage,
    DealerMetricSnapshot,
    DealerMetricTarget,
    DealerProgramSetting,
    DealerTaxFiling,
)

# 4% lender haircut: bankable EBITDA = adjusted * 0.96
BANKABLE_FACTOR = 0.96

# A funding path at or above this readiness raises a fundability_<key> alert.
FUNDABILITY_READINESS_PCT = 90.0

# metric_key of a target row -> metric family it feeds (for lineage edges).
# Targets outside this map (e.g. reconcile_sla_days) are not consumed here.
_TARGET_LINEAGE: dict[str, str] = {
    "ebitda_target": "ebitda",
    "dscr_target": "dscr",
    "dscr_floor": "dscr",
    "adb_target": "adb",
    "adb_floor": "adb",
    "liquidity_operating_floor": "liquidity",
    "nsf_tolerance": "nsf",
}


def _avg(values: Iterable[float | None]) -> float | None:
    vals = [float(v) for v in values if v is not None]
    return sum(vals) / len(vals) if vals else None


def _round2(v: float | None) -> float | None:
    return round(v, 2) if v is not None else None


def _gap(target: float | None, current: float | None) -> float | None:
    if target is None or current is None:
        return None
    return round(max(0.0, target - current), 2)



# EBITDA components as they appear on a business return. Names vary by form and
# preparer, so each maps to a list of accepted keys.
_TAX_EARNINGS_BASE_FIELDS = (
    "ordinary_business_income", "ordinary_business_income_loss_current", "ordinary_business_income_loss",
    "net_income", "net_profit", "net_income_per_books_current", "net_income_per_books", "book_income", "taxable_income",
)


def _tax_ebitda(filing, *, business_entity: str | None = None) -> float | None:
    """The legacy tax-derived earnings estimate, scoped to the business.

    Personal returns never supply business earnings. Only known current-year
    interest and D&A augment the return's income; unknown deductions stay
    unknown rather than becoming asserted zeroes or full reconciled EBITDA.
    """
    if filing is None or not isinstance(getattr(filing, "detail", None), dict):
        return None
    from app.services.financial_tax_earnings import entities_match, normalize_tax_earnings
    from app.services.public_underwriting_packet_pdf import _num

    detail = {**filing.detail}
    if not any(detail.get(key) for key in ("entity_name", "business_name", "taxpayer")) and getattr(filing, "entity_name", None):
        detail["entity_name"] = filing.entity_name
    if not detail.get("form_type") and getattr(filing, "form_type", None):
        detail["form_type"] = filing.form_type
    normalized = normalize_tax_earnings(detail)
    source_entity = detail.get("entity_name") or detail.get("business_name") or detail.get("taxpayer")
    if not normalized["business_tax_source"] or not entities_match(business_entity, source_entity):
        return None
    if normalized["currency"] is not None and normalized["currency"] != "USD":
        return None
    first, last = normalized["period_start"], normalized["period_end"]
    if first or last:
        # Explicit short or malformed periods are not annual income. A
        # legacy filing's bare year retains its existing annual semantics.
        if not first or not last or last < first:
            return None
        start, end = date.fromisoformat(first), date.fromisoformat(last)
        if (end.year - start.year) * 12 + end.month - start.month + 1 != 12:
            return None
    base = None
    for key in _TAX_EARNINGS_BASE_FIELDS:
        raw = detail.get(key)
        value = _num(raw.get("value") if isinstance(raw, dict) else raw)
        if value is not None:
            base = value
            break
    if base is None:
        return None
    return round(base + (normalized["interest"] or 0) + (normalized["depreciation"] or 0), 2)


def _latest_business_tax_earnings(filings, *, business_entity: str | None) -> float | None:
    for filing in filings:
        value = _tax_ebitda(filing, business_entity=business_entity)
        if value is not None:
            return value
    return None


def compute_metrics(
    periods: list[dict],
    addbacks_annual_verified: float,
    targets: dict[str, float | None],
    fallbacks: dict[str, float | None] | None = None,
) -> dict:
    """Pure metric engine over up to 6 trailing monthly periods.

    ``periods`` is most-recent-first; each dict carries ebitda_reported,
    debt_service, avg_daily_balance, ending_balance, low_balance, nsf_count,
    deposits (floats or None). Deterministic — same inputs, same output.

    ``fallbacks`` supplies figures bank statements cannot carry, so the two
    headline pillars are not permanently null on a statements-only dealer:

      tax_ebitda_annual     EBITDA rebuilt from the latest business tax return
                            (ordinary income + interest + D&A). Bank statements
                            have no income statement, so without this
                            ebitda_reported is NULL on every period and the
                            whole EBITDA -> DSCR chain never computes.
      debt_schedule_monthly Total monthly payment from the debt schedule
                            (dos_debts), used when no period carries observed
                            debt service.

    A completed saved debt schedule supersedes every automated denominator.
    Before that boundary, fallbacks fill gaps in observed values. Each metric
    reports its `source` so the UI can show where the number came from.
    """
    fallbacks = fallbacks or {}
    ebitda_target = targets.get("ebitda_target")
    dscr_target = targets.get("dscr_target")
    dscr_floor = targets.get("dscr_floor")
    adb_target = targets.get("adb_target")
    adb_floor = targets.get("adb_floor")
    liquidity_floor = targets.get("liquidity_operating_floor")
    nsf_tolerance = targets.get("nsf_tolerance")

    # --- EBITDA ladder: reported TTM -> adjusted -> bankable ---------------
    monthly_ebitda = _avg(p.get("ebitda_reported") for p in periods)
    ebitda_reported_ttm = _round2(monthly_ebitda * 12) if monthly_ebitda is not None else None
    ebitda_source = "periods"
    if ebitda_reported_ttm is None:
        tax_ebitda = fallbacks.get("tax_ebitda_annual")
        if tax_ebitda is not None:
            ebitda_reported_ttm = _round2(float(tax_ebitda))
            ebitda_source = "tax_return"
        else:
            ebitda_source = "none"
    ebitda_adjusted = (
        _round2(ebitda_reported_ttm + float(addbacks_annual_verified or 0.0))
        if ebitda_reported_ttm is not None
        else None
    )
    ebitda_bankable = _round2(ebitda_adjusted * BANKABLE_FACTOR) if ebitda_adjusted is not None else None

    # --- DSCR --------------------------------------------------------------
    # Completed saved schedule first. Before completion: statement debt service > OBSERVED
    # ledger debits to debt-like lenders (loans/floorplan — credit cards
    # excluded: a card paid monthly is operating spend routed through a
    # card, not debt service, unless an admin confirms a carried balance
    # on the schedule) > the drafted schedule total.
    schedule_authoritative = bool(fallbacks.get("debt_schedule_authoritative"))
    monthly_ds = (float(fallbacks.get("debt_schedule_monthly") or 0) if schedule_authoritative
                  else _avg(p.get("debt_service") for p in periods))
    ds_source = "accepted_debt_schedule" if schedule_authoritative else "periods"
    if monthly_ds is None and not schedule_authoritative:
        # ONE composed denominator: the schedule (observed-wins per row,
        # human toggles law) PLUS observed debits to lenders NOT on the
        # schedule — the two are disjoint by construction, so an include/
        # exclude toggle ALWAYS moves this number.
        observed = float(fallbacks.get("debt_service_observed_monthly") or 0)
        drafted = float(fallbacks.get("debt_schedule_monthly") or 0)
        total = round(drafted + observed, 2)
        if total > 0:
            monthly_ds = total
            ds_source = (
                "debt_schedule" if observed <= 0
                else "observed_ledger" if drafted <= 0
                else "schedule+observed"
            )
        else:
            ds_source = "none"
    annual_ds = _round2(monthly_ds * 12) if monthly_ds is not None else None
    dscr = calculate_dscr(ebitda_bankable, annual_ds)

    # Cash-flow cross-check, fully ledger-derived: what the account actually
    # kept each month vs what it paid lenders. (net + debt) / debt — the
    # cash-based DSCR a statement lender computes by hand.
    # DRAFT DSCR: when nothing is confirmed, the system still derives a
    # ratio from IDENTIFIED debt-like activity (cards included) vs the
    # inbound-derived numerator — never a blank tile, never an infinity.
    draft_ds = None if schedule_authoritative else fallbacks.get("debt_service_draft_monthly")
    dscr_draft = None
    if draft_ds and float(draft_ds) > 0 and ebitda_bankable is not None:
        dscr_draft = round(ebitda_bankable / (float(draft_ds) * 12.0), 3)

    # DSCR at the funding goal: coverage of (current DS + the goal's implied
    # payment) — defined even at zero current debt.
    goal_payment = (fallbacks or {}).get("goal_monthly_payment")
    dscr_at_goal = None
    if goal_payment and ebitda_bankable is not None and monthly_ds is not None:
        goal_ds_annual = (monthly_ds + float(goal_payment)) * 12.0
        if goal_ds_annual > 0:
            dscr_at_goal = round(ebitda_bankable / goal_ds_annual, 3)

    dep_avg = _avg(p.get("deposits") for p in periods)
    wd_avg = _avg(p.get("withdrawals") for p in periods)
    dscr_cash_flow = None
    net_cash_flow_monthly = None
    if dep_avg is not None and wd_avg is not None:
        net_cash_flow_monthly = _round2(dep_avg - wd_avg)
        if monthly_ds is not None and monthly_ds > 0:
            dscr_cash_flow = round((net_cash_flow_monthly + monthly_ds) / monthly_ds, 3)

    # --- ADB (fall back to avg ending balance when no ADB observed) --------
    adb = _avg(p.get("avg_daily_balance") for p in periods)
    adb_source = "average_daily_balance"
    if adb is None:
        adb = _avg(p.get("ending_balance") for p in periods)
        adb_source = "ending_balance_proxy" if adb is not None else "none"
    adb = _round2(adb)

    # --- Liquidity: latest observed ending balance -------------------------
    liquidity_current = next(
        (float(p["ending_balance"]) for p in periods if p.get("ending_balance") is not None), None
    )
    liquidity_current = _round2(liquidity_current)
    liquidity_excess = (
        _round2(liquidity_current - liquidity_floor)
        if liquidity_current is not None and liquidity_floor is not None
        else None
    )
    # Deployable cash is computed HERE, once, and read everywhere. The Treasury
    # chart used to derive its own — subtracting the operating floor AND the
    # debt reserve — while this block subtracted only the operating floor, so
    # the same dealer showed "excess $25,851" on one screen and "deployable $0"
    # on another. Deployable is the stricter figure (what is genuinely free
    # after every required reserve) and is floored at zero: you cannot deploy
    # cash you do not have.
    debt_reserve = targets.get("liquidity_debt_reserve")
    required_reserve = _round2(
        sum(v for v in (liquidity_floor, debt_reserve) if v is not None)
    ) if (liquidity_floor is not None or debt_reserve is not None) else None
    deployable = (
        _round2(max(0.0, liquidity_current - (required_reserve or 0.0)))
        if liquidity_current is not None
        else None
    )
    # Negative headroom is the number that actually matters to an operator —
    # how far BELOW the required reserves they are — and clamping hides it.
    reserve_shortfall = (
        _round2(max(0.0, (required_reserve or 0.0) - liquidity_current))
        if liquidity_current is not None and required_reserve is not None
        else None
    )

    # --- NSF ---------------------------------------------------------------
    nsf_6mo = sum(int(p.get("nsf_count") or 0) for p in periods)

    # --- Score: deterministic 0-100 ----------------------------------------
    score: float | None = None
    if periods:
        s = 40.0
        if ebitda_bankable is not None and ebitda_target is not None and ebitda_target > 0:
            s += 20.0 * min(1.0, ebitda_bankable / ebitda_target)
        if dscr is not None and dscr_target is not None and dscr_target > 0:
            s += 25.0 * min(1.0, dscr / dscr_target)
        if adb is not None and adb_target is not None and adb_target > 0:
            s += 10.0 * min(1.0, adb / adb_target)
        if liquidity_current is not None and liquidity_floor is not None and liquidity_current >= liquidity_floor:
            s += 5.0
        if nsf_6mo > 0:
            s -= min(10.0, 3.0 * nsf_6mo)
        score = round(min(100.0, max(0.0, s)), 1)

    # --- Tier --------------------------------------------------------------
    tier: str | None = None
    if (
        dscr is not None
        and dscr_target is not None
        and adb is not None
        and adb_target is not None
        and dscr >= dscr_target
        and adb >= adb_target
    ):
        tier = "Tier 1 ready"
    elif dscr is not None and dscr_floor is not None and dscr >= dscr_floor:
        tier = "Tier 2"
    elif periods:
        tier = "Tier 3"

    return {
        "score": score,
        "tier": tier,
        "ebitda": {
            "source": ebitda_source,
            "basis": "tax_earnings_estimate" if ebitda_source == "tax_return" else ebitda_source,
            "label": "Tax-derived earnings estimate" if ebitda_source == "tax_return" else "Reported EBITDA",
            "provisional": ebitda_source == "tax_return",
            "reported_ttm": ebitda_reported_ttm,
            "adjusted": ebitda_adjusted,
            "bankable": ebitda_bankable,
            "target": ebitda_target,
            "gap": _gap(ebitda_target, ebitda_bankable),
        },
        "dscr": {
            "source": ds_source,
            "schedule_authoritative": schedule_authoritative,
            "cash_flow": dscr_cash_flow,
            "at_goal": dscr_at_goal,
            "draft": dscr_draft,
            "draft_monthly_ds": _round2(float(draft_ds)) if draft_ds else None,
            "display": (
                "confirmed" if dscr is not None
                else "draft" if dscr_draft is not None
                else "cash_flow" if dscr_cash_flow is not None
                else "insufficient"
            ),
            "net_cash_flow_monthly": net_cash_flow_monthly,
            "ebitda_source": ebitda_source,
            "monthly_debt_service": _round2(monthly_ds),
            "current": dscr,
            "target": dscr_target,
            "floor": dscr_floor,
            "gap": _gap(dscr_target, dscr),
        },
        "adb": {
            "source": adb_source,
            "current": adb,
            "target": adb_target,
            "floor": adb_floor,
            "gap": _gap(adb_target, adb),
        },
        "liquidity": {
            "current": liquidity_current,
            "floor": liquidity_floor,
            "excess": liquidity_excess,
            "debt_reserve": debt_reserve,
            "required_reserve": required_reserve,
            "deployable": deployable,
            "reserve_shortfall": reserve_shortfall,
        },
        "nsf": {
            "count_6mo": nsf_6mo,
            "tolerance": nsf_tolerance,
        },
        "periods_used": len(periods),
    }


async def _ensure_alert(
    db: AsyncSession,
    dealer_id: UUID,
    kind: str,
    severity: str,
    message: str,
    ref_kind: str | None = None,
    ref_id: UUID | None = None,
) -> DealerAlert | None:
    """Raise an alert unless an unresolved one of the same kind already exists."""
    existing = (
        await db.execute(
            select(DealerAlert.id)
            .where(
                DealerAlert.dealer_id == dealer_id,
                DealerAlert.kind == kind,
                DealerAlert.resolved_at.is_(None),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return None
    alert = DealerAlert(
        dealer_id=dealer_id,
        kind=kind,
        severity=severity,
        message=message[:320],
        ref_kind=ref_kind,
        ref_id=ref_id,
    )
    db.add(alert)
    return alert


def _f(v) -> float | None:
    return float(v) if v is not None else None


@dataclass(frozen=True)
class MetricInputs:
    """Everything compute_metrics needs for one dealer, loaded once.

    period_rows keep .id/.period for lineage edges; periods are the plain
    dicts the pure engine takes (most-recent-first). addback_rows carry EVERY
    status — recompute_snapshot filters to verified, the read-only simulator
    also wants the candidate/review pool."""

    period_rows: list
    periods: list[dict]
    addback_rows: list
    target_rows: list
    targets: dict[str, float | None]
    fallbacks: dict[str, float | None]
    accepted_debt_rows: list[dict] | None = None
    source_dependencies: dict | None = None

    @property
    def addbacks_annual_verified(self) -> float:
        # annual_amount wins; a monthly-only addback annualizes x12 (it used
        # to contribute 0 — a real bug the DSCR-composition round fixed).
        total = 0.0
        for a in self.addback_rows:
            if a.status != "verified":
                continue
            if a.annual_amount is not None:
                total += float(a.annual_amount)
            elif a.monthly_amount is not None:
                total += float(a.monthly_amount) * 12.0
        return total


async def load_metric_inputs(
    db: AsyncSession, dealer_id: UUID, *, exclude_debt_ids: set | None = None
) -> MetricInputs:
    """Shared input loader for recompute_snapshot and the what-if simulator —
    one place decides how per-account period rows collapse into months and
    which fallbacks apply. Read-only: selects, never writes.

    exclude_debt_ids (refinance what-if): treat these schedule rows as GONE —
    out of the drafted pool AND their vendors suppressed from the observed/
    draft ledger tiers (otherwise a removed lender's debits would re-enter as
    an "unscheduled" observed lender and the removal would never move DSCR)."""
    accepted_version = await financial_version_selection.accepted_debt_schedule_snapshot_for_dealer(db, dealer_id)
    accepted_rows = None if accepted_version is None else [
        normalize_terms(row) for row in financial_version_selection.active_debt_schedule_rows(accepted_version.body)
    ]
    # Per-account rows mean one calendar month can span several rows. Fetch a
    # wider window, collapse to one dict per month (flow fields summed across
    # accounts, balance fields preferring the primary operating account, then
    # legacy null-account rows), THEN take the trailing 6 months — so tagged and
    # legacy rows never double-count.
    raw_rows = (
        (
            await db.execute(
                select(DealerFinancialPeriod)
                .where(DealerFinancialPeriod.dealer_id == dealer_id)
                .order_by(DealerFinancialPeriod.period.desc())
                .limit(36)
            )
        )
        .scalars()
        .all()
    )
    primary_ids = {
        r[0]
        for r in (
            await db.execute(
                select(DealerAccount.id).where(
                    DealerAccount.dealer_id == dealer_id,
                    DealerAccount.role == "primary_operating",
                )
            )
        ).all()
    }

    def _rank(row) -> int:  # lower = preferred for balance-type fields
        if row.account_id in primary_ids:
            return 0
        if row.account_id is None:
            return 1
        return 2

    by_month: dict = {}
    seen_flow_sig: set = set()
    for row in raw_rows:
        # Duplicate-attribution guard (user-confirmed data defect): the same
        # statement ingested twice shows as two rows with identical
        # deposits+withdrawals in one month under different accounts. Summing
        # them double-counts every flow metric — keep the first.
        sig = (row.period, row.deposits, row.withdrawals, row.ending_balance)
        if row.account_id is not None and None not in sig[1:] and sig in seen_flow_sig:
            continue
        if row.account_id is not None and None not in sig[1:]:
            seen_flow_sig.add(sig)
        by_month.setdefault(row.period, []).append(row)
    period_rows = []
    for month in sorted(by_month, reverse=True)[:6]:
        rows = sorted(by_month[month], key=_rank)
        merged = rows[0]
        if len(rows) > 1:

            legacy_rows = [r for r in rows if r.account_id is None]
            tagged_rows = [r for r in rows if r.account_id is not None]

            def _sum(field, legacy_rows=legacy_rows, tagged_rows=tagged_rows, rows=rows):
                # A legacy (blended) statement row already contains whatever
                # tagged rows re-attribute from it — summing both double-
                # counts (user-confirmed defect). When both exist, take the
                # LARGER of blended vs tagged-sum: never overstates flows.
                def _tot(rs):
                    vals = [float(getattr(r, field)) for r in rs if getattr(r, field) is not None]
                    return sum(vals) if vals else None
                if legacy_rows and tagged_rows:
                    a, b = _tot(legacy_rows), _tot(tagged_rows)
                    if a is None:
                        return b
                    if b is None:
                        return a
                    return max(a, b)
                return _tot(rows)

            def _pref(field, rows=rows):
                for r in rows:
                    v = getattr(r, field)
                    if v is not None:
                        return float(v)
                return None

            merged = types.SimpleNamespace(
                id=rows[0].id,
                period=month,
                deposits=_sum("deposits"),
                withdrawals=_sum("withdrawals"),
                nsf_count=(
                    max(
                        sum(int(r.nsf_count or 0) for r in legacy_rows),
                        sum(int(r.nsf_count or 0) for r in tagged_rows),
                    )
                    if legacy_rows and tagged_rows
                    else sum(int(r.nsf_count or 0) for r in rows)
                ),
                ebitda_reported=_pref("ebitda_reported"),
                debt_service=_pref("debt_service"),
                avg_daily_balance=_pref("avg_daily_balance"),
                starting_balance=_pref("starting_balance"),
                ending_balance=_pref("ending_balance"),
                low_balance=_pref("low_balance"),
            )
        period_rows.append(merged)
    addback_rows = (
        (
            await db.execute(
                select(DealerAddback).where(DealerAddback.dealer_id == dealer_id)
            )
        )
        .scalars()
        .all()
    )
    target_rows = (
        (
            await db.execute(
                select(DealerMetricTarget).where(DealerMetricTarget.dealer_id == dealer_id)
            )
        )
        .scalars()
        .all()
    )
    targets = {
        t.metric_key: (float(t.effective_value) if t.effective_value is not None else None)
        for t in target_rows
    }

    periods = [
        {
            # calendar month key — consumers that adjust per-month (the
            # refinance replay) key on this; the metric math ignores it.
            "period": p.period,
            "ebitda_reported": _f(p.ebitda_reported),
            "debt_service": _f(p.debt_service),
            "avg_daily_balance": _f(p.avg_daily_balance),
            "starting_balance": _f(p.starting_balance),
            "ending_balance": _f(p.ending_balance),
            "low_balance": _f(p.low_balance),
            "nsf_count": int(p.nsf_count or 0),
            "deposits": _f(p.deposits),
            "withdrawals": _f(p.withdrawals),
        }
        for p in period_rows
    ]

    # Before a complete schedule is saved, observed values fill missing terms.
    # The debt schedule IS the DSCR denominator ledger (0129): every active
    # row with count_in_dscr contributes. For vendor-linked rows the OBSERVED
    # monthly debits win over the stated figure (primary source = what the
    # statements actually show); stated monthly_payment is the fallback.
    from .document_version_projection import current_dealer_document_source

    dscr_debt_rows = [] if accepted_rows is not None else (
        (
            await db.execute(
                select(DealerDebt).where(
                    DealerDebt.dealer_id == dealer_id,
                    DealerDebt.status == "active",
                    DealerDebt.count_in_dscr.is_(True),
                    or_(DealerDebt.origin != "ai_draft", current_dealer_document_source(DealerDebt.document_id)),
                )
            )
        )
        .scalars()
        .all()
    )
    from .vendors import lender_identity_key as _row_identity

    _removed_vendor_keys: list = []   # real vendor keys — containment matching
    _removed_exact_keys: set = set()  # name-derived — EXACT ledger-key equality only
    if exclude_debt_ids and accepted_rows is None:
        # What-if removal: the rows leave the schedule pool here, and the
        # removed LENDER's identity joins the suppression below so its debits
        # can't resurface through any tier. Fetched by id — NOT from the
        # count_in_dscr-filtered pool above — so a row a human toggled out of
        # the DSCR still suppresses its vendor when refinanced away. A row
        # with a real vendor_key suppresses by containment (the ledger
        # identity space). A keyless hand-added row falls back to its typed
        # lender name, but that name only ever suppresses an EXACT ledger-key
        # match: under containment, a semi-generic name like "Business
        # Funding" would swallow a different lender ("EVEREST BUSINESS
        # FUNDING") and overstate the what-if DSCR (review-confirmed).
        removed_rows = (
            (
                await db.execute(
                    select(DealerDebt).where(
                        DealerDebt.dealer_id == dealer_id,
                        DealerDebt.id.in_(exclude_debt_ids),
                    )
                )
            )
            .scalars()
            .all()
        )
        for _rr in removed_rows:
            if _rr.vendor_key:
                _removed_vendor_keys.append(_rr.vendor_key)
            else:
                _rk = _row_identity(None, _rr.lender)
                if _rk:
                    _removed_exact_keys.add(_rk)
        dscr_debt_rows = [r for r in dscr_debt_rows if r.id not in exclude_debt_ids]

    # OBSERVED debt service: what the ledger actually paid to debt-like
    # lenders (loans/floorplan) in the months the periods cover — credit
    # cards excluded for the same reason as above. Preferred over the
    # drafted schedule; statement-carried debt_service still wins overall.
    observed_ds_monthly = None
    draft_ds_monthly = None
    observed_avg_by_debt: dict = {}
    event_rows = []
    if period_rows and accepted_rows is None:
        from ..models import DealerCategoryRule
        from .vendors import rollup_vendors

        rule_rows = (
            (
                await db.execute(
                    select(DealerCategoryRule).where(
                        (DealerCategoryRule.dealer_id == dealer_id)
                        | (DealerCategoryRule.dealer_id.is_(None))
                    )
                )
            )
            .scalars()
            .all()
        )
        overrides = {r.pattern: r.category for r in rule_rows if r.active}

        months_covered = {r.period for r in period_rows}
        earliest = min(months_covered)
        event_rows = (
            (
                await db.execute(
                    select(DealerCashEvent)
                    .where(
                        DealerCashEvent.dealer_id == dealer_id,
                        DealerCashEvent.period >= earliest,
                        current_dealer_document_source(DealerCashEvent.document_id),
                    )
                    .order_by(DealerCashEvent.occurred_on.desc())
                    .limit(8000)
                )
            )
            .scalars()
            .all()
        )
        if event_rows:
            rolled = rollup_vendors(event_rows, overrides=overrides)
            debt_keys = {
                v.key
                for v in rolled
                if v.debt_like and v.category != "credit_card"
            }
            # DRAFT universe: every debt-like vendor INCLUDING cards —
            # the always-drafts-something tier. Human-excluded schedule rows
            # (origin='admin', count_in_dscr=false) pull their vendors out.
            draft_keys = {v.key for v in rolled if v.debt_like}
            if debt_keys or draft_keys:
                from .refinance import key_matches as _km
                from .vendors import normalize_vendor
                excluded_rows = (
                    (
                        await db.execute(
                            select(DealerDebt.vendor_key).where(
                                DealerDebt.dealer_id == dealer_id,
                                DealerDebt.status == "active",
                                DealerDebt.origin == "admin",
                                DealerDebt.count_in_dscr.is_(False),
                                DealerDebt.vendor_key.is_not(None),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                # Reconciled aliases are tombstones, not fresh unscheduled
                # lenders. Keep per-canonical-row observed attribution intact.
                reconciled_rows = (
                    (await db.execute(select(DealerDebt).where(
                        DealerDebt.dealer_id == dealer_id,
                        DealerDebt.status.in_(["dismissed", "deleted", "duplicate", "paid_off"]),
                    ))).scalars().all()
                )
                reconciled_keys = [r.vendor_key for r in reconciled_rows if r.vendor_key]
                reconciled_exact = {
                    identity for r in reconciled_rows if not r.vendor_key
                    if (identity := _row_identity(None, r.lender))
                }
                # What-if removals suppress exactly like human exclusions.
                excluded_rows = list(excluded_rows) + _removed_vendor_keys
                # Vendors covered by ANY active schedule row are the
                # schedule's jurisdiction (per-row observed-wins there) —
                # the observed tier only carries UNSCHEDULED lenders, and
                # human exclusions apply to both tiers. Deliberately keyed on
                # vendor_key ONLY: a name-derived identity here would let a
                # semi-generic lender name hijack a different unscheduled
                # lender's debits out of the live headline (review-confirmed).
                scheduled_keys = [r.vendor_key for r in dscr_debt_rows if r.vendor_key]
                by_month: dict = {}
                draft_by_month: dict = {}
                for r in event_rows:
                    amt = float(r.amount or 0)
                    if amt >= 0:
                        continue
                    ev_key = normalize_vendor(r.description or "")
                    if (ev_key in _removed_exact_keys or ev_key in reconciled_exact
                            or any(_km(x, ev_key) for x in [*excluded_rows, *reconciled_keys])):
                        continue
                    mkey = date(r.period.year, r.period.month, 1)
                    if ev_key in debt_keys and not any(_km(x, ev_key) for x in scheduled_keys):
                        by_month[mkey] = by_month.get(mkey, 0.0) + (-amt)
                    if ev_key in draft_keys:
                        draft_by_month[mkey] = draft_by_month.get(mkey, 0.0) + (-amt)
                # Average over the covered months (months with zero debt
                # debits count as zero — a skipped payment is information).
                if by_month:
                    total = sum(by_month.get(m, 0.0) for m in months_covered)
                    observed_ds_monthly = round(total / max(len(months_covered), 1), 2)
                if draft_by_month:
                    total = sum(draft_by_month.get(m, 0.0) for m in months_covered)
                    draft_ds_monthly = round(total / max(len(months_covered), 1), 2)

        # Per-schedule-row observed averages (containment-tolerant identity —
        # the same matcher the refinance workbench uses).
        if dscr_debt_rows and event_rows:
            from .refinance import key_matches as _km_sib
            from .refinance import observed_monthly as _debt_observed
            from .vendors import normalize_vendor as _norm_sib

            attributable = event_rows
            if _removed_vendor_keys or _removed_exact_keys:
                # A kept sibling row for the SAME lender must not re-absorb a
                # removed row's debits (observed-wins would refill the pool
                # and the removal would never move the headline) — the kept
                # position falls back to its stated payment instead. Name-
                # derived identities suppress on exact key equality only.
                attributable = [
                    r
                    for r in event_rows
                    if (_ek := _norm_sib(r.description or "")) not in _removed_exact_keys
                    and not any(_km_sib(k, _ek) for k in _removed_vendor_keys)
                ]
            # Attribution stays vendor_key-only: a name-derived identity
            # would pull card/operating flows (or a different lender's
            # debits) into observed-wins on the LIVE path (review-confirmed).
            per_debt = _debt_observed(attributable, dscr_debt_rows)
            n_months = max(len(months_covered), 1)
            for row in dscr_debt_rows:
                by_m = per_debt.get(row.id) or {}
                if by_m:
                    observed_avg_by_debt[row.id] = round(
                        sum(by_m.get(m, 0.0) for m in months_covered) / n_months, 2
                    )

    from .refinance import key_matches as _km_rows
    from .refinance import monthly_equivalent as _stated_monthly

    drafted_monthly = 0.0
    _counted_keys: list = []
    for row in dscr_debt_rows:
        if row.vendor_key and any(_km_rows(k, row.vendor_key) for k in _counted_keys):
            continue  # two schedule rows covering one lender count once
        if row.vendor_key:
            _counted_keys.append(row.vendor_key)
        observed = observed_avg_by_debt.get(row.id)
        if observed is not None and observed > 0:
            drafted_monthly += observed
        else:
            # Stated fallback = the row's FULL monthly equivalent. A weekly/
            # daily contract carrying only payment_amount used to count zero
            # here while freed_monthly counted it (review-confirmed drift).
            stated = _stated_monthly(row)
            if stated > 0:
                drafted_monthly += stated
    drafted_monthly = round(drafted_monthly, 2)
    if accepted_rows is not None:
        # Accepted obligations have stable identities. Separate loans at the
        # same lender each count, even when they share one banking payee.
        drafted_monthly = float(financial_version_selection.debt_schedule_monthly(
            accepted_version.body, exclude_debt_ids=exclude_debt_ids,
        ))
    # DSCR-at-goal: the payment the funding goal implies at the desk's
    # conventional terms — gives the tile a meaningful ratio even at zero
    # current debt ("there is always a DSCR ratio").
    goal_payment = None
    business = (
        await db.execute(select(DealerBusiness).where(DealerBusiness.id == dealer_id))
    ).scalar_one_or_none()
    goal_row = getattr(business, "funding_goal", None)
    if goal_row:
        from .paths import merged_settings, monthly_payment_for_goal

        setting_rows = (
            (await db.execute(select(DealerProgramSetting))).scalars().all()
        )
        goal_payment = monthly_payment_for_goal(
            float(goal_row), settings=merged_settings(setting_rows)
        )

    tax_filings = (
        await db.execute(
            select(DealerTaxFiling)
            .where(
                DealerTaxFiling.dealer_id == dealer_id,
                current_dealer_document_source(DealerTaxFiling.document_id),
            )
            .order_by(DealerTaxFiling.year.desc())
        )
    ).scalars().all()

    return MetricInputs(
        period_rows=period_rows,
        periods=periods,
        addback_rows=addback_rows,
        target_rows=target_rows,
        targets=targets,
        accepted_debt_rows=accepted_rows,
        source_dependencies={
            "published_debt_version_id": str(getattr(accepted_version, "id", None)) if accepted_version else None,
            "primary_account_ids": sorted(str(value) for value in primary_ids),
            "periods": sorted([{
                key: str(getattr(row, key, None)) for key in ("id", "account_id", "period", "source", "updated_at")
            } for row in raw_rows], key=lambda row: (row["period"], row["id"])),
            "tax_filings": sorted([{
                "id": str(getattr(row, "id", None)), "document_id": str(getattr(row, "document_id", None)),
                "year": str(getattr(row, "year", None)),
                "detail_hash": hashlib.sha256(json.dumps(getattr(row, "detail", None), sort_keys=True, default=str).encode()).hexdigest(),
            } for row in tax_filings], key=lambda row: (row["year"], row["id"])),
        },
        fallbacks={
            "debt_schedule_authoritative": accepted_rows is not None,
            "debt_service_observed_monthly": observed_ds_monthly or None,
            "debt_service_draft_monthly": draft_ds_monthly or None,
            "debt_schedule_monthly": drafted_monthly if accepted_rows is not None else drafted_monthly or None,
            "goal_monthly_payment": goal_payment,
            "tax_ebitda_annual": _latest_business_tax_earnings(tax_filings,
                business_entity=getattr(business, "legal_name", None) or getattr(business, "name", None)),
        },
    )


def metric_input_authority(inputs: MetricInputs) -> dict[str, str]:
    """Stable source/policy identity for a saved metric projection, not a plan."""
    from app.services.financial_calculation_policy import CALCULATION_POLICY_VERSION

    dependency = {"policy_version": CALCULATION_POLICY_VERSION, "periods": inputs.periods,
                  "verified_addbacks": inputs.addbacks_annual_verified,
                  "targets": inputs.targets, "fallbacks": inputs.fallbacks,
                  "accepted_debt_rows": inputs.accepted_debt_rows,
                  "sources": inputs.source_dependencies,
                  "period_ids": sorted(str(getattr(row, "id", None)) for row in inputs.period_rows),
                  "addback_ids": sorted(str(getattr(row, "id", None)) for row in inputs.addback_rows if row.status == "verified"),
                  "target_ids": sorted(str(getattr(row, "id", None)) for row in inputs.target_rows)}
    signature = hashlib.sha256(json.dumps(dependency, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
    return {"policy_version": CALCULATION_POLICY_VERSION, "source_signature": signature}


def current_input_metrics(inputs: MetricInputs) -> dict:
    metrics = compute_metrics(inputs.periods, inputs.addbacks_annual_verified, inputs.targets, fallbacks=inputs.fallbacks)
    return {**metrics, "_financial_calculation": metric_input_authority(inputs)}


def metric_snapshot_is_current(snapshot: DealerMetricSnapshot, inputs: MetricInputs) -> bool:
    return (snapshot.metrics or {}).get("_financial_calculation") == metric_input_authority(inputs)


def metric_snapshot_policy_current(snapshot: DealerMetricSnapshot) -> bool:
    """Batched lists can reject old policy without loading each file's inputs."""
    from app.services.financial_calculation_policy import CALCULATION_POLICY_VERSION

    stamp = (snapshot.metrics or {}).get("_financial_calculation")
    return bool(isinstance(stamp, dict) and stamp.get("policy_version") == CALCULATION_POLICY_VERSION
                and isinstance(stamp.get("source_signature"), str) and len(stamp["source_signature"]) == 64)


async def current_snapshot_metrics(db: AsyncSession, dealer_id: UUID, snapshot: DealerMetricSnapshot) -> dict:
    """Read current operands without changing an older saved interpretation."""
    inputs = await load_metric_inputs(db, dealer_id)
    return snapshot.metrics if metric_snapshot_is_current(snapshot, inputs) else current_input_metrics(inputs)


async def current_snapshot_row(db: AsyncSession, dealer_id: UUID, snapshot: DealerMetricSnapshot | None) -> DealerMetricSnapshot | None:
    """Lineage needs a stored current row; append it without alerts or sends."""
    if snapshot is None:
        return None
    inputs = await load_metric_inputs(db, dealer_id)
    if metric_snapshot_is_current(snapshot, inputs):
        return snapshot
    # Serialize cache fills. A second reader rechecks after the first commits.
    await db.execute(select(DealerBusiness.id).where(DealerBusiness.id == dealer_id).with_for_update())
    latest = (await db.execute(select(DealerMetricSnapshot).where(DealerMetricSnapshot.dealer_id == dealer_id)
        .order_by(DealerMetricSnapshot.as_of.desc(), DealerMetricSnapshot.created_at.desc()).limit(1))).scalar_one_or_none()
    inputs = await load_metric_inputs(db, dealer_id)
    if latest is not None and metric_snapshot_is_current(latest, inputs):
        return latest
    return await recompute_snapshot(db, dealer_id, inputs=inputs, emit_alerts=False)


async def recompute_snapshot(db: AsyncSession, dealer_id: UUID, *, inputs: MetricInputs | None = None, emit_alerts: bool = True) -> DealerMetricSnapshot:
    """Recompute and persist a new metric snapshot with full lineage + alerts.

    Flushes but does NOT commit — the caller owns the transaction boundary.
    """
    inputs = inputs if inputs is not None else await load_metric_inputs(db, dealer_id)
    period_rows = inputs.period_rows
    # Only verified add-backs feed the persisted snapshot (and its lineage).
    addback_rows = [a for a in inputs.addback_rows if a.status == "verified"]
    target_rows = inputs.target_rows

    metrics = current_input_metrics(inputs)

    snapshot = DealerMetricSnapshot(
        dealer_id=dealer_id,
        as_of=date.today(),
        metrics=metrics,
        score=metrics["score"],
        tier=metrics["tier"],
    )
    db.add(snapshot)
    await db.flush()  # snapshot.id needed for lineage edges

    # --- Lineage: which rows fed which metric ------------------------------
    for metric_key in ("ebitda", "dscr", "adb", "liquidity"):
        for p in period_rows:
            db.add(
                DealerMetricLineage(
                    snapshot_id=snapshot.id,
                    metric_key=metric_key,
                    ref_kind="period",
                    ref_id=p.id,
                    period=p.period,
                )
            )
    for a in addback_rows:
        db.add(
            DealerMetricLineage(
                snapshot_id=snapshot.id, metric_key="ebitda", ref_kind="addback", ref_id=a.id
            )
        )
    for t in target_rows:
        metric_key = _TARGET_LINEAGE.get(t.metric_key)
        if metric_key is not None:
            db.add(
                DealerMetricLineage(
                    snapshot_id=snapshot.id, metric_key=metric_key, ref_kind="target", ref_id=t.id
                )
            )

    if not emit_alerts:
        await db.flush()
        return snapshot

    # --- Floor alerts (skip when an unresolved alert of the kind exists) ---
    adb_current = metrics["adb"]["current"]
    adb_floor = metrics["adb"]["floor"]
    if adb_current is not None and adb_floor is not None and adb_current < adb_floor:
        await _ensure_alert(
            db,
            dealer_id,
            kind="adb_floor",
            severity="danger",
            message=(
                f"Average daily balance ${adb_current:,.0f} is below the ${adb_floor:,.0f} floor"
            ),
            ref_kind="snapshot",
            ref_id=snapshot.id,
        )
    liq_current = metrics["liquidity"]["current"]
    liq_floor = metrics["liquidity"]["floor"]
    if liq_current is not None and liq_floor is not None and liq_current < liq_floor:
        await _ensure_alert(
            db,
            dealer_id,
            kind="liquidity_floor",
            severity="danger",
            message=(
                f"Operating liquidity ${liq_current:,.0f} is below the ${liq_floor:,.0f} floor"
            ),
            ref_kind="snapshot",
            ref_id=snapshot.id,
        )
    nsf_count = metrics["nsf"]["count_6mo"]
    nsf_tolerance = metrics["nsf"]["tolerance"]
    if nsf_tolerance is not None and nsf_count > nsf_tolerance:
        await _ensure_alert(
            db,
            dealer_id,
            kind="nsf",
            severity="warn",
            message=(
                f"{nsf_count} NSF event(s) in the trailing 6 months exceeds the "
                f"tolerance of {int(nsf_tolerance)}"
            ),
            ref_kind="snapshot",
            ref_id=snapshot.id,
        )

    # --- Fundability alerts (Phase 3 Wave 2): a path at >= 90% readiness is a
    # positive, actionable signal — surface it once (deduped by kind via
    # _ensure_alert) so the team starts a funding file while the window is open.
    from .paths import compute_paths, merged_settings  # local import — paths is pure, no cycle risk

    program_rows = (await db.execute(select(DealerProgramSetting))).scalars().all()
    for path in compute_paths(metrics, inputs.targets, settings=merged_settings(program_rows)):
        readiness = float(path.get("readiness_pct") or 0.0)
        if readiness >= FUNDABILITY_READINESS_PCT:
            await _ensure_alert(
                db,
                dealer_id,
                kind=f"fundability_{path['key']}",
                severity="info",
                message=(
                    f"{path['label']} readiness {readiness:.0f}% — ready to start a funding file"
                ),
                ref_kind="path",
                ref_id=None,
            )

    await db.flush()
    return snapshot
