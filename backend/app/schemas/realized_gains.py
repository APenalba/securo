import uuid
from datetime import date
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel


class RealizedLotRead(BaseModel):
    acquired_on: Optional[date] = None
    units: Optional[Decimal] = None
    cost: Decimal
    cost_primary: Optional[Decimal] = None


class RealizedSaleRead(BaseModel):
    asset_id: uuid.UUID
    asset_name: str
    ticker: Optional[str] = None
    currency: str
    sold_on: date
    units: Optional[Decimal] = None
    units_short: Decimal
    proceeds: Decimal
    cost: Decimal
    gain: Decimal
    proceeds_primary: Optional[Decimal] = None
    cost_primary: Optional[Decimal] = None
    gain_primary: Optional[Decimal] = None
    converted: bool
    rate_approximate: bool = False
    from_ledger: bool
    lots: list[RealizedLotRead]


class RealizedCurrencyTotal(BaseModel):
    currency: str
    proceeds: Decimal
    cost: Decimal
    gain: Decimal


class RealizedGainsReport(BaseModel):
    year: int
    method: Literal["fifo", "average"]
    primary_currency: str
    sales: list[RealizedSaleRead]
    proceeds_primary: Decimal
    cost_primary: Decimal
    gain_primary: Decimal
    unconverted_count: int
    currency_totals: list[RealizedCurrencyTotal]
    years: list[int]
    excluded_synced: int
    excluded_no_cost: int = 0
    approximate_count: int = 0
