"""Realized gains by year, from the buy/sell ledger (FIFO or average cost).

Read-only: everything is replayed from the ledger on request, nothing is
stored. The average-cost replay mirrors `asset_transaction_service._recompute`
exactly, and rounding to cents is done on each holding's running totals, so
with average cost a holding's rows add up, to the cent, to its cached
`realized_gain`.
"""
import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.currency import normalize_currency_code
from app.models.asset import Asset
from app.models.asset_transaction import AssetTransaction
from app.schemas.realized_gains import (
    RealizedCurrencyTotal,
    RealizedGainsReport,
    RealizedLotRead,
    RealizedSaleRead,
)
from app.services import asset_service, fx_rate_service
from app.services.asset_transaction_service import _replay_order

Method = Literal["fifo", "average"]

_CENT = Decimal("0.01")
_UNIT = Decimal("0.000001")
_ZERO = Decimal("0")


def _d(value) -> Decimal:
    return Decimal(str(value or 0))


def _cents(value: Decimal) -> Decimal:
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def _units(value: Decimal) -> Decimal:
    return value.quantize(_UNIT, rounding=ROUND_HALF_UP)


@dataclass
class LotUse:
    """Part of a buy lot consumed by a sale."""

    acquired_on: Optional[date]
    units: Optional[Decimal]
    cost: Decimal  # unrounded, asset currency, incl. the pro-rata buy fee
    rate_on: Optional[date]  # the date whose FX rate converts this cost


@dataclass
class SaleResult:
    tx_id: Optional[uuid.UUID]
    sold_on: date
    units: Optional[Decimal]  # actually sold, after the oversell clamp (None: a manual sale without units)
    units_short: Decimal  # requested - sold
    proceeds: Decimal  # unrounded: price * units - fee
    cost: Decimal  # unrounded
    lots: list[LotUse] = field(default_factory=list)


@dataclass
class _Lot:
    acquired_on: date
    units: Decimal
    cost: Decimal


def _split(lots, tx: AssetTransaction, total: Optional[Decimal] = None) -> None:
    """Scale the open lots like `_recompute` scales the total held.

    The total is split once; the lots are rounded down one by one, so the
    difference (at most one step per lot) goes to the newest lot and the lots
    keep adding up to what the ledger holds. `total` is the held quantity after
    the split when the caller tracks it (the average replay).
    """
    assert tx.old_units is not None and tx.new_units is not None
    if total is None:
        total = asset_service.split_units(
            sum((lot.units for lot in lots), _ZERO), tx.old_units, tx.new_units
        )
    for lot in lots:
        lot.units = asset_service.split_units(lot.units, tx.old_units, tx.new_units)
    if lots:
        lots[-1].units += total - sum((lot.units for lot in lots), _ZERO)


def replay_fifo(txs: list[AssetTransaction]) -> list[SaleResult]:
    lots: list[_Lot] = []
    sales: list[SaleResult] = []
    for tx in sorted(txs, key=_replay_order):
        q, p, fee = _d(tx.quantity), _d(tx.price), _d(tx.fee)
        if tx.kind == "buy":
            lots.append(_Lot(tx.date, q, q * p + fee))
        elif tx.kind == "split":
            _split(lots, tx)
        elif tx.kind == "sell":
            held = sum((lot.units for lot in lots), _ZERO)
            sell_qty = q if q <= held else held
            remaining = sell_qty
            used_lots: list[LotUse] = []
            total_cost = _ZERO
            while remaining > 0 and lots:
                lot = lots[0]
                if lot.units <= remaining:
                    part_units, part_cost = lot.units, lot.cost
                    lots.pop(0)
                else:
                    part_units = remaining
                    part_cost = lot.cost * part_units / lot.units
                    lot.cost -= part_cost
                    lot.units -= part_units
                remaining -= part_units
                total_cost += part_cost
                used_lots.append(LotUse(lot.acquired_on, part_units, part_cost, lot.acquired_on))
            sales.append(
                SaleResult(
                    tx.id, tx.date, sell_qty, q - sell_qty,
                    p * sell_qty - fee, total_cost, used_lots,
                )
            )
    return sales


def replay_average(txs: list[AssetTransaction]) -> list[SaleResult]:
    qty = _ZERO
    cost = _ZERO
    pool: list[_Lot] = []  # the buys still open, to price each sale by buy date
    sales: list[SaleResult] = []
    for tx in sorted(txs, key=_replay_order):
        q, p, fee = _d(tx.quantity), _d(tx.price), _d(tx.fee)
        if tx.kind == "buy":
            cost += q * p + fee
            qty += q
            pool.append(_Lot(tx.date, q, q * p + fee))
        elif tx.kind == "split":
            assert tx.old_units is not None and tx.new_units is not None
            qty = asset_service.split_units(qty, tx.old_units, tx.new_units)
            _split(pool, tx, qty)
        elif tx.kind == "sell":
            avg = (cost / qty) if qty > 0 else _ZERO
            sell_qty = q if q <= qty else qty
            used_lots: list[LotUse] = []
            if sell_qty > 0:
                if sell_qty == qty:
                    used_lots = [LotUse(b.acquired_on, b.units, b.cost, b.acquired_on) for b in pool]
                    pool = []
                else:
                    fraction = sell_qty / qty
                    for lot in pool:
                        part_units = lot.units * fraction
                        part_cost = lot.cost * fraction
                        lot.units -= part_units
                        lot.cost -= part_cost
                        used_lots.append(LotUse(lot.acquired_on, part_units, part_cost, lot.acquired_on))
            sales.append(
                SaleResult(
                    tx.id, tx.date, sell_qty, q - sell_qty,
                    p * sell_qty - fee, avg * sell_qty, used_lots,
                )
            )
            cost -= avg * sell_qty
            qty -= sell_qty
            if qty <= 0:
                pool = []
    return sales


def _code(value: Optional[str]) -> str:
    return (normalize_currency_code(value) or "").strip()


class _Rates:
    """Per-request FX cache; never falls back to 1:1.

    `convert_or_none` may settle for the closest stored date. `rate` also says
    whether it did, so the report can flag the figures that rest on it.
    """

    def __init__(self, session: AsyncSession, primary: str):
        self._session = session
        self.primary = primary
        self._cache: dict[tuple[str, date], tuple[Optional[Decimal], bool]] = {}

    async def rate(self, currency: str, on: Optional[date]) -> tuple[Optional[Decimal], bool]:
        """(rate to the primary currency or None, whether it is approximate)."""
        if currency == self.primary:
            return Decimal("1"), False
        if on is None:
            return None, False
        key = (currency, on)
        if key not in self._cache:
            _, rate = await fx_rate_service.convert_or_none(
                self._session, Decimal("1"), currency, self.primary, on
            )
            approximate = False
            if rate is not None:
                for side in (currency, self.primary):
                    if side != "USD" and await fx_rate_service._get_exact_date_rate(
                        self._session, side, on
                    ) is None:
                        approximate = True
            self._cache[key] = (rate, approximate)
        return self._cache[key]


@dataclass
class _Holding:
    asset: Asset
    sales: list[SaleResult]  # every sale of the holding, in ledger order
    from_ledger: bool


class _Running:
    """Rounds a running total to cents and hands out each step's difference."""

    def __init__(self) -> None:
        self._total = _ZERO
        self._rounded = _ZERO

    def add(self, value: Decimal) -> Decimal:
        self._total += value
        rounded = _cents(self._total)
        step = rounded - self._rounded
        self._rounded = rounded
        return step


def _lot_read(lot: LotUse, cost: Decimal, cost_primary: Optional[Decimal]) -> RealizedLotRead:
    return RealizedLotRead(
        acquired_on=lot.acquired_on,
        units=_units(lot.units) if lot.units is not None else None,
        cost=cost,
        cost_primary=cost_primary,
    )


def _row(
    holding: _Holding,
    sale: SaleResult,
    currency: str,
    proceeds: Decimal,
    cost: Decimal,
    gain: Decimal,
    proceeds_primary: Optional[Decimal],
    cost_primary: Optional[Decimal],
    gain_primary: Optional[Decimal],
    approximate: bool,
    lots: list[RealizedLotRead],
) -> RealizedSaleRead:
    converted = gain_primary is not None
    return RealizedSaleRead(
        asset_id=holding.asset.id,
        asset_name=holding.asset.name,
        ticker=holding.asset.ticker,
        currency=currency,
        sold_on=sale.sold_on,
        units=_units(sale.units) if sale.units is not None else None,
        units_short=_units(sale.units_short),
        proceeds=proceeds,
        cost=cost,
        gain=gain,
        proceeds_primary=proceeds_primary,
        cost_primary=cost_primary,
        gain_primary=gain_primary,
        converted=converted,
        rate_approximate=converted and approximate,
        from_ledger=holding.from_ledger,
        lots=lots,
    )


async def _holding_rows(
    holding: _Holding, year: int, method: Method, rates: _Rates
) -> list[RealizedSaleRead]:
    asset = holding.asset
    currency = _code(asset.currency)
    # Native: running from the holding's first sale, whatever the year.
    n_proceeds, n_gain, n_lot_cost = _Running(), _Running(), _Running()
    # Primary: running from the first sale of the year (no stored reference).
    p_proceeds, p_lot_cost = _Running(), _Running()
    rows: list[RealizedSaleRead] = []
    for sale in holding.sales:
        proceeds = n_proceeds.add(sale.proceeds)
        gain_step = n_gain.add(sale.proceeds - sale.cost)
        lot_costs = [n_lot_cost.add(lot.cost) for lot in sale.lots]
        if method == "fifo":
            cost = sum(lot_costs, _ZERO)
            gain = proceeds - cost
        else:
            gain = gain_step
            cost = proceeds - gain
        if sale.sold_on.year != year:
            continue

        if currency == rates.primary:
            # Already in the primary currency: the native figures are the
            # primary ones, so the year's total is the sum of the rows shown.
            rows.append(
                _row(
                    holding, sale, currency, proceeds, cost, gain,
                    proceeds, cost, gain, False,
                    [_lot_read(lot, lot_cost, lot_cost) for lot, lot_cost in zip(sale.lots, lot_costs)],
                )
            )
            continue

        approximate = False
        sale_rate, approx = await rates.rate(currency, sale.sold_on)
        approximate = approximate or approx
        proceeds_primary = (
            p_proceeds.add(sale.proceeds * sale_rate) if sale_rate is not None else None
        )
        lot_reads: list[RealizedLotRead] = []
        cost_primary: Optional[Decimal] = _ZERO
        for lot, lot_cost in zip(sale.lots, lot_costs):
            lot_rate, approx = await rates.rate(currency, lot.rate_on)
            approximate = approximate or approx
            lot_primary = p_lot_cost.add(lot.cost * lot_rate) if lot_rate is not None else None
            if lot_primary is None:
                cost_primary = None
            elif cost_primary is not None:
                cost_primary += lot_primary
            lot_reads.append(_lot_read(lot, lot_cost, lot_primary))
        gain_primary = (
            proceeds_primary - cost_primary
            if proceeds_primary is not None and cost_primary is not None
            else None
        )
        rows.append(
            _row(
                holding, sale, currency, proceeds, cost, gain,
                proceeds_primary, cost_primary, gain_primary, approximate, lot_reads,
            )
        )
    return rows


def _manual_sale(asset: Asset) -> Optional[SaleResult]:
    if asset.sell_date is None or asset.sell_price is None or asset.purchase_price is None:
        return None
    cost = _d(asset.purchase_price)
    units = _d(asset.units) if asset.units is not None else None
    lot = LotUse(asset.purchase_date, units, cost, asset.purchase_date)
    return SaleResult(None, asset.sell_date, units, _ZERO, _d(asset.sell_price), cost, [lot])


async def get_realized_gains(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    year: int,
    method: Method,
    primary_currency: str,
) -> RealizedGainsReport:
    primary = _code(primary_currency)
    assets = list(
        (await session.execute(select(Asset).where(Asset.workspace_id == workspace_id)))
        .scalars()
        .all()
    )
    by_id = {a.id: a for a in assets}
    ledger: dict[uuid.UUID, list[AssetTransaction]] = {}
    rows = await session.execute(
        select(AssetTransaction).where(AssetTransaction.workspace_id == workspace_id)
    )
    for tx in rows.scalars().all():
        if tx.asset_id in by_id:
            ledger.setdefault(tx.asset_id, []).append(tx)

    replay = replay_fifo if method == "fifo" else replay_average
    holdings: list[_Holding] = []
    years: set[int] = set()
    excluded_synced = 0
    excluded_no_cost = 0
    for asset in assets:
        txs = ledger.get(asset.id, [])
        if any(tx.kind in ("buy", "sell") for tx in txs):
            sales = replay(txs)
            holdings.append(_Holding(asset, sales, True))
        else:
            manual = _manual_sale(asset)
            if manual is not None:
                sales = [manual]
                holdings.append(_Holding(asset, sales, False))
            else:
                sales = []
                if (
                    asset.sell_date is not None
                    and (asset.purchase_price is None or asset.sell_price is None)
                    and asset.sell_date.year == year
                ):
                    excluded_no_cost += 1
                elif asset.connection_id is not None:
                    excluded_synced += 1
        years.update(sale.sold_on.year for sale in sales)

    rates = _Rates(session, primary)
    sales_out: list[RealizedSaleRead] = []
    for holding in holdings:
        sales_out.extend(await _holding_rows(holding, year, method, rates))
    sales_out.sort(key=lambda r: (r.sold_on, r.asset_name))

    converted = [s for s in sales_out if s.converted]
    totals: dict[str, list[Decimal]] = {}
    for s in sales_out:
        t = totals.setdefault(s.currency, [_ZERO, _ZERO, _ZERO])
        t[0] += s.proceeds
        t[1] += s.cost
        t[2] += s.gain
    return RealizedGainsReport(
        year=year,
        method=method,
        primary_currency=primary,
        sales=sales_out,
        proceeds_primary=_cents(sum((s.proceeds_primary or _ZERO for s in converted), _ZERO)),
        cost_primary=_cents(sum((s.cost_primary or _ZERO for s in converted), _ZERO)),
        gain_primary=_cents(sum((s.gain_primary or _ZERO for s in converted), _ZERO)),
        unconverted_count=len(sales_out) - len(converted),
        approximate_count=sum(1 for s in converted if s.rate_approximate),
        currency_totals=[
            RealizedCurrencyTotal(currency=c, proceeds=t[0], cost=t[1], gain=t[2])
            for c, t in sorted(totals.items())
        ],
        years=sorted(years, reverse=True),
        excluded_synced=excluded_synced,
        excluded_no_cost=excluded_no_cost,
    )
