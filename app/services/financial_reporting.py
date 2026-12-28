"""QC ledger outcomes. Keep current balances distinct from calendar postings.

Confirmed principal belongs to the funding date. Fee evidence belongs to the
current obligation, independently of when a profile entered an acquisition
cohort. A recorded obligation with no posted receipts has zero recorded cash.
No obligation, unsupported currency or a reconciliation error is unknown.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from itertools import batched
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import BaseModel
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.financial_ledger import cash_statement, ledger_statement

_NY = ZoneInfo("America/New_York")


class MonthlyFunding(BaseModel):
    month: str
    profiles: int
    principal_usd: float | None


class FundingTotals(BaseModel):
    profiles: int
    principal_usd: float | None
    ytd_profiles: int
    ytd_principal_usd: float | None
    months: list[MonthlyFunding]


class FeeTotals(BaseModel):
    obligations: int
    included: int
    excluded_currency: int
    unreconciled: int
    gross_usd: float | None
    waived_usd: float | None
    deferred_usd: float | None
    collectible_usd: float | None
    collected_usd: float | None
    ach_usd: float | None
    bank_direct_usd: float | None
    external_usd: float | None
    refunded_usd: float | None
    outstanding_usd: float | None
    fully_collected: int
    partly_collected: int
    unpaid: int
    noncollectible: int
    earned_usd: float | None
    earned_unresolved: int


class CashMonth(BaseModel):
    month: str
    receipts_usd: float | None = None
    refunds_usd: float | None = None
    returns_usd: float | None = None
    net_usd: float | None = None


class CashReport(BaseModel):
    status: Literal["recorded", "no_postings", "incomplete"]
    missing_dates: int
    unreconciled: int
    excluded_currency: int
    ytd_net_usd: float | None
    months: list[CashMonth]


class FinancialReport(BaseModel):
    as_of: datetime
    through: date
    timezone: Literal["America/New_York"] = "America/New_York"
    currency: Literal["USD"] = "USD"
    funding: FundingTotals
    fees: FeeTotals
    cash: CashReport


@dataclass(frozen=True, slots=True)
class _Fee:
    gross: int
    waived: int
    deferred: int
    ach: int
    refunded: int
    bank: int
    external: int
    earned: int | None

    @property
    def collectible(self) -> int:
        return self.gross - self.waived - self.deferred

    @property
    def collected(self) -> int:
        return self.ach + self.bank + self.external


@dataclass(frozen=True, slots=True)
class ProfileFinancials:
    principal_cents: int | None
    funded_on: date | None
    has_obligation: bool
    excluded_currency: bool
    fee: _Fee | None

    @property
    def funded(self) -> bool:
        return self.principal_cents is not None

    @property
    def collected_cents(self) -> int | None:
        return self.fee.collected if self.fee else None

    @property
    def earned_cents(self) -> int | None:
        return self.fee.earned if self.fee else None


def _reconcile(row: Row) -> _Fee | None:
    # Do not offset an overpayment on one component against another channel or file.
    gross = row.gross_fee_cents
    collectible = gross - row.waived_cents - row.deferred_cents
    if (
        row.invalid_ach
        or row.invalid_receipts
        or not 0 <= row.ach <= row.client_ach_cents
        or not 0 <= row.bank <= row.bank_direct_cents
        or not 0 <= row.external <= row.external_cents
        or collectible != row.client_ach_cents + row.bank_direct_cents + row.external_cents
        or gross != row.origination_fee_cents + row.consulting_fee_cents
    ):
        return None
    # Waivers/deferments are not allocated by earning milestone. Count earnings
    # only if every component has signed evidence and its milestone is supported.
    funded = row.actual_funding_date is not None and (
        not row.fee_package or not row.funding_package or row.funding_package == row.fee_package
    )
    verified = (
        row.verified and row.components == gross and (not row.origination_fee_cents or funded)
    )
    return _Fee(
        gross=gross,
        waived=row.waived_cents,
        deferred=row.deferred_cents,
        ach=int(row.ach),
        refunded=int(row.refunded),
        bank=int(row.bank),
        external=int(row.external),
        earned=collectible if verified else None,
    )


def _clock(as_of: datetime | None) -> datetime:
    if as_of is None:
        return datetime.now(UTC)
    if as_of.utcoffset() is None:
        raise ValueError("An aware snapshot timestamp is required")
    return as_of.astimezone(UTC)


async def _read(
    db: AsyncSession, as_of: datetime, profile_ids: list[UUID] | None
) -> dict[UUID, ProfileFinancials]:
    stmt = ledger_statement(as_of, as_of.astimezone(_NY).date(), profile_ids)
    result: dict[UUID, ProfileFinancials] = {}
    with db.no_autoflush:
        rows = await db.execute(stmt)
    for row in rows:
        if row.profile_key in result:
            # Current unique indexes normally prevent this. Fail closed on schema drift.
            raise ValueError("Ambiguous current financial records")
        amount = row.actual_funded_amount
        has_obligation = row.id is not None
        foreign = has_obligation and row.currency.lower() != "usd"
        result[row.profile_key] = ProfileFinancials(
            principal_cents=int(amount * 100) if amount is not None else None,
            funded_on=row.actual_funding_date,
            has_obligation=has_obligation,
            excluded_currency=foreign,
            fee=_reconcile(row) if has_obligation and not foreign else None,
        )
    return result


async def profile_financials(
    db: AsyncSession, profile_ids: Iterable[UUID], *, as_of: datetime | None = None
) -> dict[UUID, ProfileFinancials]:
    """Internal cohort join only. Multiple starts must never receive the same profile's revenue."""
    timestamp = _clock(as_of)
    outcomes: dict[UUID, ProfileFinancials] = {}
    # Two IN clauses per query. Bound parameter counts even for long acquisition windows.
    for batch in batched(dict.fromkeys(profile_ids), 5000):
        outcomes.update(await _read(db, timestamp, list(batch)))
    return outcomes


def _funding(rows: Iterable[ProfileFinancials], through: date) -> FundingTotals:
    last = through.year * 12 + through.month - 1
    months = {key: [] for key in range(last - 11, last + 1)}
    all_principal: list[int] = []
    ytd: list[int] = []
    for item in rows:
        day = item.funded_on
        if day is None or item.principal_cents is None:
            continue
        all_principal.append(item.principal_cents)
        if day.year == through.year:
            ytd.append(item.principal_cents)
        key = day.year * 12 + day.month - 1
        if key in months:
            months[key].append(item.principal_cents)
    return FundingTotals(
        profiles=len(all_principal),
        principal_usd=sum(all_principal) / 100 if all_principal else None,
        ytd_profiles=len(ytd),
        ytd_principal_usd=sum(ytd) / 100 if ytd else None,
        months=[
            MonthlyFunding(
                month=f"{key // 12}-{key % 12 + 1:02d}",
                profiles=len(values),
                principal_usd=sum(values) / 100 if values else None,
            )
            for key, values in months.items()
        ],
    )


def _fees(rows: Iterable[ProfileFinancials]) -> FeeTotals:
    obligations = [item for item in rows if item.has_obligation]
    fees = [item.fee for item in obligations if item.fee is not None]
    foreign = sum(item.excluded_currency for item in obligations)
    unresolved = sum(fee.earned is None for fee in fees)

    def usd(cents: Iterable[int]) -> float | None:
        return sum(cents) / 100 if fees else None

    return FeeTotals(
        obligations=len(obligations),
        included=len(fees),
        excluded_currency=foreign,
        unreconciled=len(obligations) - len(fees) - foreign,
        gross_usd=usd(fee.gross for fee in fees),
        waived_usd=usd(fee.waived for fee in fees),
        deferred_usd=usd(fee.deferred for fee in fees),
        collectible_usd=usd(fee.collectible for fee in fees),
        collected_usd=usd(fee.collected for fee in fees),
        ach_usd=usd(fee.ach for fee in fees),
        bank_direct_usd=usd(fee.bank for fee in fees),
        external_usd=usd(fee.external for fee in fees),
        refunded_usd=usd(fee.refunded for fee in fees),
        outstanding_usd=usd(fee.collectible - fee.collected for fee in fees),
        fully_collected=sum(fee.collected == fee.collectible > 0 for fee in fees),
        partly_collected=sum(0 < fee.collected < fee.collectible for fee in fees),
        unpaid=sum(fee.collected == 0 < fee.collectible for fee in fees),
        noncollectible=sum(fee.collectible == 0 for fee in fees),
        earned_usd=None
        if unresolved
        else usd(fee.earned for fee in fees if fee.earned is not None),
        earned_unresolved=unresolved,
    )


async def _cash(
    db: AsyncSession, timestamp: datetime, through: date, funding: FundingTotals
) -> CashReport:
    # The calendar is shared with funding, never the underlying financial basis.
    first = date.fromisoformat(f"{funding.months[0].month}-01")
    start = datetime(first.year, first.month, 1, tzinfo=_NY).astimezone(UTC)
    totals: dict[str, dict[str, int]] = {}
    missing = invalid = foreign = 0
    with db.no_autoflush:
        rows = await db.execute(cash_statement(start, timestamp, through))
    for row in rows:
        if row.currency.lower() != "usd":
            foreign += 1
            continue
        day = row.day
        if row.stamp is not None:
            # SQLite fixtures remove the UTC offset, PostgreSQL returns aware instants.
            instant = row.stamp.replace(tzinfo=row.stamp.tzinfo or UTC)
            day = instant.astimezone(_NY).date()
        if day is None:
            missing += 1
        elif row.invalid:
            invalid += 1
        else:
            amounts = totals.setdefault(
                day.isoformat()[:7], {"receipt": 0, "refund": 0, "return": 0}
            )
            amounts[row.kind] += row.cents

    # Undated or ambiguous postings could affect any displayed total. Never show
    # a partial sum for that window. Empty months differ from a documented net zero.
    status = "incomplete" if missing or invalid else "recorded" if totals else "no_postings"
    months: list[CashMonth] = []
    ytd: list[int] = []
    for period in funding.months:
        item = CashMonth(month=period.month)
        amounts = totals.get(period.month)
        if amounts and status == "recorded":
            net = amounts["receipt"] - amounts["refund"] - amounts["return"]
            item.receipts_usd = amounts["receipt"] / 100
            item.refunds_usd = amounts["refund"] / 100
            item.returns_usd = amounts["return"] / 100
            item.net_usd = net / 100
            if period.month.startswith(f"{through.year}-"):
                ytd.append(net)
        months.append(item)
    return CashReport(
        status=status,
        missing_dates=missing,
        unreconciled=invalid,
        excluded_currency=foreign,
        ytd_net_usd=sum(ytd) / 100 if ytd else None,
        months=months,
    )


async def financial_report(db: AsyncSession, *, as_of: datetime | None = None) -> FinancialReport:
    timestamp = _clock(as_of)
    through = timestamp.astimezone(_NY).date()
    rows = (await _read(db, timestamp, None)).values()
    funding = _funding(rows, through)
    return FinancialReport(
        as_of=timestamp,
        through=through,
        funding=funding,
        fees=_fees(rows),
        cash=await _cash(db, timestamp, through, funding),
    )
