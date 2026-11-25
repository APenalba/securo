"""Realized gains by year, from the buy/sell ledger (FIFO or average cost).

Read-only: everything is replayed from the ledger on request, nothing is
stored. The average-cost replay mirrors `asset_transaction_service._recompute`
exactly, so the unrounded gains add up to the holding's cached `realized_gain`.
"""
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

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
    units: Decimal  # actually sold, after the oversell clamp
    units_short: Decimal  # requested - sold
    proceeds: Decimal  # unrounded: price * units - fee
    cost: Decimal  # unrounded
    lots: list[LotUse] = field(default_factory=list)


@dataclass
class _Lot:
    acquired_on: date
    units: Decimal
    cost: Decimal


def _split(lots, tx: AssetTransaction) -> None:
    assert tx.old_units is not None and tx.new_units is not None
    for lot in lots:
        lot.units = asset_service.split_units(lot.units, tx.old_units, tx.new_units)


def replay_fifo(txs: list[AssetTransaction]) -> list[SaleResult]:
    lots: deque[_Lot] = deque()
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
                    lots.popleft()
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
            _split(pool, tx)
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


class _Rates:
    """Per-request FX cache; never falls back to 1:1."""

    def __init__(self, session: AsyncSession, primary: str):
        self._session = session
        self._primary = primary
        self._cache: dict[tuple[str, date], Optional[Decimal]] = {}

    async def rate(self, currency: str, on: Optional[date]) -> Optional[Decimal]:
        if currency == self._primary:
            return Decimal("1")
        if on is None:
            return None
        key = (currency, on)
        if key not in self._cache:
            _, rate = await fx_rate_service.convert_or_none(
                self._session, Decimal("1"), currency, self._primary, on
            )
            self._cache[key] = rate
        return self._cache[key]


@dataclass
class _Raw:
    asset: Asset
    sold_on: date
    units: Optional[Decimal]
    units_short: Decimal
    proceeds: Decimal
    cost: Decimal
    lots: list[LotUse]
    from_ledger: bool


async def _build_sale(raw: _Raw, rates: _Rates) -> RealizedSaleRead:
    currency = raw.asset.currency
    proceeds = _cents(raw.proceeds)
    cost = _cents(raw.cost)

    sale_rate = await rates.rate(currency, raw.sold_on)
    proceeds_primary = _cents(raw.proceeds * sale_rate) if sale_rate is not None else None

    lot_reads: list[RealizedLotRead] = []
    cost_primary_raw: Optional[Decimal] = _ZERO
    for lot in raw.lots:
        lot_rate = await rates.rate(currency, lot.rate_on)
        lot_primary = lot.cost * lot_rate if lot_rate is not None else None
        if lot_primary is None:
            cost_primary_raw = None
        elif cost_primary_raw is not None:
            cost_primary_raw += lot_primary
        lot_reads.append(
            RealizedLotRead(
                acquired_on=lot.acquired_on,
                units=_units(lot.units) if lot.units is not None else None,
                cost=_cents(lot.cost),
                cost_primary=_cents(lot_primary) if lot_primary is not None else None,
            )
        )
    if not raw.lots:
        # Nothing consumed (a sale with no units held): no cost to convert.
        cost_primary_raw = _ZERO
    cost_primary = _cents(cost_primary_raw) if cost_primary_raw is not None else None
    gain_primary = (
        proceeds_primary - cost_primary
        if proceeds_primary is not None and cost_primary is not None
        else None
    )
    return RealizedSaleRead(
        asset_id=raw.asset.id,
        asset_name=raw.asset.name,
        ticker=raw.asset.ticker,
        currency=currency,
        sold_on=raw.sold_on,
        units=_units(raw.units) if raw.units is not None else None,
        units_short=_units(raw.units_short),
        proceeds=proceeds,
        cost=cost,
        gain=proceeds - cost,
        proceeds_primary=proceeds_primary,
        cost_primary=cost_primary,
        gain_primary=gain_primary,
        converted=gain_primary is not None,
        from_ledger=raw.from_ledger,
        lots=lot_reads,
    )


def _manual_sale(asset: Asset) -> Optional[_Raw]:
    if asset.sell_date is None or asset.sell_price is None or asset.purchase_price is None:
        return None
    cost = _d(asset.purchase_price)
    lot = LotUse(
        asset.purchase_date,
        _d(asset.units) if asset.units is not None else None,
        cost,
        asset.purchase_date,
    )
    return _Raw(
        asset, asset.sell_date,
        _d(asset.units) if asset.units is not None else None,
        _ZERO, _d(asset.sell_price), cost, [lot], False,
    )


async def get_realized_gains(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    year: int,
    method: Method,
    primary_currency: str,
) -> RealizedGainsReport:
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
    raws: list[_Raw] = []
    years: set[int] = set()
    excluded_synced = 0
    for asset in assets:
        txs = ledger.get(asset.id, [])
        if any(tx.kind in ("buy", "sell") for tx in txs):
            for sale in replay(txs):
                years.add(sale.sold_on.year)
                if sale.sold_on.year == year:
                    raws.append(
                        _Raw(
                            asset, sale.sold_on, sale.units, sale.units_short,
                            sale.proceeds, sale.cost, sale.lots, True,
                        )
                    )
            continue
        manual = _manual_sale(asset)
        if manual is not None:
            years.add(manual.sold_on.year)
            if manual.sold_on.year == year:
                raws.append(manual)
        elif asset.connection_id is not None:
            excluded_synced += 1

    raws.sort(key=lambda r: (r.sold_on, r.asset.name))
    rates = _Rates(session, primary_currency)
    sales = [await _build_sale(raw, rates) for raw in raws]

    converted = [s for s in sales if s.converted]
    totals: dict[str, list[Decimal]] = {}
    for s in sales:
        t = totals.setdefault(s.currency, [_ZERO, _ZERO, _ZERO])
        t[0] += s.proceeds
        t[1] += s.cost
        t[2] += s.gain
    return RealizedGainsReport(
        year=year,
        method=method,
        primary_currency=primary_currency,
        sales=sales,
        proceeds_primary=sum((s.proceeds_primary or _ZERO for s in converted), _ZERO),
        cost_primary=sum((s.cost_primary or _ZERO for s in converted), _ZERO),
        gain_primary=sum((s.gain_primary or _ZERO for s in converted), _ZERO),
        unconverted_count=len(sales) - len(converted),
        currency_totals=[
            RealizedCurrencyTotal(currency=c, proceeds=t[0], cost=t[1], gain=t[2])
            for c, t in sorted(totals.items())
        ],
        years=sorted(years, reverse=True),
        excluded_synced=excluded_synced,
    )
