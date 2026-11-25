"""Realized gains by year: FIFO and average cost replayed from the ledger.

The numbers in the comments are worked out by hand.
"""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.asset import Asset
from app.models.asset_transaction import AssetTransaction
from app.models.fx_rate import FxRate
from app.models.workspace import Workspace
from app.services.asset_transaction_service import _recompute
from app.services.realized_gains_service import replay_average, replay_fifo

D = Decimal
URL = "/api/assets/realized-gains"
_T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _tx(kind, qty, price, d, fee="0", n=0, old=None, new=None) -> AssetTransaction:
    return AssetTransaction(
        id=uuid.uuid4(), asset_id=uuid.uuid4(), workspace_id=uuid.uuid4(), kind=kind,
        quantity=D(qty), price=D(price), fee=D(fee), date=d,
        old_units=old, new_units=new, created_at=_T0 + timedelta(minutes=n),
    )


def _ledger() -> list[AssetTransaction]:
    """Case 1: three buys, two sells, the first splitting a lot."""
    return [
        _tx("buy", "10", "100", date(2025, 1, 10), n=1),
        _tx("buy", "10", "120", date(2025, 3, 10), n=2),
        _tx("buy", "10", "150", date(2025, 6, 10), n=3),
        _tx("sell", "15", "160", date(2026, 2, 1), n=4),
        _tx("sell", "10", "140", date(2026, 5, 1), n=5),
    ]


def _cents(value: Decimal) -> Decimal:
    return value.quantize(D("0.01"))


# --- Pure replay ----------------------------------------------------------------


def test_fifo_three_buys_two_sells_splitting_a_lot():
    s1, s2 = replay_fifo(_ledger())
    assert [(lot.acquired_on, lot.units, lot.cost) for lot in s1.lots] == [
        (date(2025, 1, 10), D("10"), D("1000")),
        (date(2025, 3, 10), D("5"), D("600")),
    ]
    assert (s1.cost, s1.proceeds, s1.proceeds - s1.cost) == (D("1600"), D("2400"), D("800"))
    assert [(lot.acquired_on, lot.units, lot.cost) for lot in s2.lots] == [
        (date(2025, 3, 10), D("5"), D("600")),
        (date(2025, 6, 10), D("5"), D("750")),
    ]
    assert (s2.cost, s2.proceeds, s2.proceeds - s2.cost) == (D("1350"), D("1400"), D("50"))


def test_average_on_the_same_ledger():
    s1, s2 = replay_average(_ledger())
    assert (_cents(s1.cost), _cents(s1.proceeds - s1.cost)) == (D("1850.00"), D("550.00"))
    assert (_cents(s2.cost), _cents(s2.proceeds - s2.cost)) == (D("1233.33"), D("166.67"))
    assert _cents(sum((s.proceeds - s.cost for s in (s1, s2)), D("0"))) == D("716.67")


def test_split_between_buys_then_sell():
    txs = [
        _tx("buy", "10", "100", date(2025, 1, 1), n=1),
        _tx("split", "0", "0", date(2025, 6, 1), n=2, old=1, new=2),
        _tx("buy", "10", "60", date(2025, 7, 1), n=3),
        _tx("sell", "25", "70", date(2026, 4, 1), n=4),
    ]
    (fifo,) = replay_fifo(txs)
    assert [(lot.acquired_on, lot.units, lot.cost) for lot in fifo.lots] == [
        (date(2025, 1, 1), D("20"), D("1000")),
        (date(2025, 7, 1), D("5"), D("300")),
    ]
    assert (fifo.cost, fifo.proceeds - fifo.cost) == (D("1300"), D("450"))
    (avg,) = replay_average(txs)
    assert (_cents(avg.cost), _cents(avg.proceeds - avg.cost)) == (D("1333.33"), D("416.67"))


@pytest.mark.parametrize("replay", [replay_fifo, replay_average])
def test_fees(replay):
    # cost 10 x 50 + 5 = 505, 4 units cost 202; proceeds 4 x 70 - 2 = 278
    (sale,) = replay([
        _tx("buy", "10", "50", date(2026, 1, 5), fee="5", n=1),
        _tx("sell", "4", "70", date(2026, 3, 1), fee="2", n=2),
    ])
    assert (sale.cost, sale.proceeds, sale.proceeds - sale.cost) == (D("202"), D("278"), D("76"))


@pytest.mark.parametrize("replay", [replay_fifo, replay_average])
def test_split_remainder_keeps_the_units_the_ledger_holds(replay):
    # 1 + 2 units through a 3 -> 1 split: 0.333333 + 0.666666 rounds down to
    # 0.999999, the ledger holds 1; the missing 0.000001 goes to the newest lot.
    txs = [
        _tx("buy", "1", "10", date(2025, 1, 1), n=1),
        _tx("buy", "2", "10", date(2025, 2, 1), n=2),
        _tx("split", "0", "0", date(2025, 3, 1), n=3, old=3, new=1),
        _tx("sell", "1", "40", date(2026, 1, 1), n=4),
    ]
    (sale,) = replay(txs)
    assert (sale.units, sale.units_short, sale.proceeds) == (D("1"), D("0"), D("40"))
    assert sum((lot.units for lot in sale.lots), D("0")) == D("1")
    # two sales of half the position
    s1, s2 = replay(txs[:3] + [
        _tx("sell", "0.5", "40", date(2026, 1, 1), n=4),
        _tx("sell", "0.5", "40", date(2026, 2, 1), n=5),
    ])
    assert (s1.units_short, s2.units_short) == (D("0"), D("0"))
    assert (s2.units, s2.proceeds) == (D("0.5"), D("20"))


@pytest.mark.parametrize("replay", [replay_fifo, replay_average])
def test_oversell_is_clamped(replay):
    (sale,) = replay([
        _tx("buy", "5", "10", date(2026, 1, 1), n=1),
        _tx("sell", "8", "20", date(2026, 2, 1), n=2),
    ])
    assert (sale.units, sale.units_short) == (D("5"), D("3"))
    assert (sale.proceeds, sale.cost, sale.proceeds - sale.cost) == (D("100"), D("50"), D("50"))


def test_average_sums_to_recompute_on_a_messy_ledger():
    txs = [
        _tx("buy", "7.5", "12.345678", date(2025, 1, 3), fee="1.99", n=1),
        _tx("buy", "3", "20.1", date(2025, 2, 3), fee="0.5", n=2),
        _tx("sell", "2.25", "25.5", date(2025, 3, 3), fee="1.1", n=3),
        _tx("split", "0", "0", date(2025, 4, 3), n=4, old=3, new=1),
        _tx("buy", "4.123456", "9.87", date(2025, 5, 3), fee="0.99", n=5),
        _tx("sell", "1.5", "11.11", date(2025, 6, 3), n=6),
        _tx("split", "0", "0", date(2025, 7, 3), n=7, old=1, new=3),
        _tx("sell", "30", "4.2", date(2025, 8, 3), fee="2", n=8),
    ]
    sales = replay_average(txs)
    assert sum((s.proceeds - s.cost for s in sales), D("0")) == _recompute(txs)["realized_gain"]
    # Each sale draws proportionally from the open buys: their costs add up to it.
    for sale in sales:
        assert abs(sum((lot.cost for lot in sale.lots), D("0")) - sale.cost) < D("0.000001")


# --- Through the service and the API --------------------------------------------


async def _asset(session, user, workspace, name="ACME", currency="BRL", **fields) -> Asset:
    asset = Asset(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name=name,
        type="stock", currency=currency, valuation_method="market_price", ticker=name,
        **fields,
    )
    session.add(asset)
    await session.commit()
    return asset


async def _row(session, asset, kind, qty, price, d, fee="0", n=0) -> None:
    session.add(AssetTransaction(
        asset_id=asset.id, workspace_id=asset.workspace_id, kind=kind, quantity=D(qty),
        price=D(price), fee=D(fee), date=d, source="manual",
        created_at=_T0 + timedelta(minutes=n),
    ))
    await session.commit()


async def _fill_case_one(session, asset) -> None:
    for i, (kind, qty, price, d) in enumerate([
        ("buy", "10", "100", date(2025, 1, 10)),
        ("buy", "10", "120", date(2025, 3, 10)),
        ("buy", "10", "150", date(2025, 6, 10)),
        ("sell", "15", "160", date(2026, 2, 1)),
        ("sell", "10", "140", date(2026, 5, 1)),
    ]):
        await _row(session, asset, kind, qty, price, d, n=i)


async def _report(client, headers, year=2026, method="fifo") -> dict:
    resp = await client.get(URL, params={"year": year, "method": method}, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _fx(session, quote, d, rate) -> None:
    session.add(FxRate(
        id=uuid.uuid4(), base_currency="USD", quote_currency=quote, date=d,
        rate=D(rate), source="test",
    ))


@pytest_asyncio.fixture
async def eur_user(session: AsyncSession, test_user):
    test_user.preferences = {**test_user.preferences, "currency_display": "EUR"}
    await session.commit()
    return test_user


async def test_fifo_report_for_the_year(client, auth_headers, session, test_user, test_workspace):
    asset = await _asset(session, test_user, test_workspace)
    await _fill_case_one(session, asset)
    body = await _report(client, auth_headers)
    assert [(s["sold_on"], D(s["cost"]), D(s["gain"])) for s in body["sales"]] == [
        ("2026-02-01", D("1600"), D("800")), ("2026-05-01", D("1350"), D("50")),
    ]
    assert D(body["gain_primary"]) == D("850")
    assert [lot["acquired_on"] for lot in body["sales"][0]["lots"]] == ["2025-01-10", "2025-03-10"]
    assert body["years"] == [2026] and body["unconverted_count"] == 0
    assert body["currency_totals"] == [
        {"currency": "BRL", "proceeds": "3800.00", "cost": "2950.00", "gain": "850.00"}
    ]
    avg = await _report(client, auth_headers, method="average")
    assert [D(s["gain"]) for s in avg["sales"]] == [D("550.00"), D("166.67")]


async def test_a_lot_bought_the_year_before_sold_this_year(
    client, auth_headers, session, test_user, test_workspace
):
    await _fill_case_one(session, await _asset(session, test_user, test_workspace))
    body = await _report(client, auth_headers, year=2025)
    assert body["sales"] == [] and body["years"] == [2026]


async def test_usd_holding_uses_the_rate_of_each_date(
    client, auth_headers, session, eur_user, test_workspace
):
    _fx(session, "EUR", date(2025, 3, 3), "0.90")
    _fx(session, "EUR", date(2026, 3, 2), "0.80")
    asset = await _asset(session, eur_user, test_workspace, currency="USD")
    await _row(session, asset, "buy", "10", "100", date(2025, 3, 3), n=1)
    await _row(session, asset, "sell", "10", "120", date(2026, 3, 2), n=2)
    (sale,) = (await _report(client, auth_headers))["sales"]
    assert (D(sale["cost"]), D(sale["proceeds"]), D(sale["gain"])) == (D("1000"), D("1200"), D("200"))
    assert (D(sale["cost_primary"]), D(sale["proceeds_primary"]), D(sale["gain_primary"])) == (
        D("900"), D("960"), D("60"),
    )
    assert sale["converted"] and D(sale["lots"][0]["cost_primary"]) == D("900")


async def test_missing_rate_is_unconverted_and_left_out_of_totals(
    client, auth_headers, session, eur_user, test_workspace
):
    asset = await _asset(session, eur_user, test_workspace, currency="JPY")
    await _row(session, asset, "buy", "10", "100", date(2025, 3, 3), n=1)
    await _row(session, asset, "sell", "10", "120", date(2026, 3, 2), n=2)
    body = await _report(client, auth_headers)
    (sale,) = body["sales"]
    assert sale["converted"] is False
    assert sale["proceeds_primary"] is None and sale["cost_primary"] is None
    assert sale["gain_primary"] is None and D(sale["gain"]) == D("200")
    assert body["unconverted_count"] == 1
    assert D(body["gain_primary"]) == 0 and D(body["proceeds_primary"]) == 0
    assert [t["currency"] for t in body["currency_totals"]] == ["JPY"]


async def _fill_fee_rounding(session, asset) -> None:
    await _row(session, asset, "buy", "3", "1", date(2025, 1, 1), fee="0.01", n=1)
    for i in range(3):
        await _row(session, asset, "sell", "1", "2", date(2026, 1, 1 + i), n=2 + i)


async def test_rounding_is_accumulated_per_holding(
    client, auth_headers, session, test_user, test_workspace
):
    # Cost 3.01, three sales of 1 @ 2: rounding each row alone loses the 0.01 fee.
    asset = await _asset(session, test_user, test_workspace)
    await _fill_fee_rounding(session, asset)
    avg = await _report(client, auth_headers, method="average")
    # running gains 0.996667, 1.993333, 2.99 round to 1.00, 1.99, 2.99
    assert [D(s["gain"]) for s in avg["sales"]] == [D("1.00"), D("0.99"), D("1.00")]
    assert [D(s["cost"]) for s in avg["sales"]] == [D("1.00"), D("1.01"), D("1.00")]
    assert sum(D(s["gain"]) for s in avg["sales"]) == D("2.99")
    fifo = await _report(client, auth_headers, method="fifo")
    assert [D(s["cost"]) for s in fifo["sales"]] == [D("1.00"), D("1.01"), D("1.00")]
    assert [D(s["gain"]) for s in fifo["sales"]] == [D("1.00"), D("0.99"), D("1.00")]
    assert sum(D(s["cost"]) for s in fifo["sales"]) == D("3.01")
    assert sum(D(s["gain"]) for s in fifo["sales"]) == D("2.99")
    for body in (avg, fifo):
        for s in body["sales"]:
            assert D(s["gain"]) == D(s["proceeds"]) - D(s["cost"])
        for s in fifo["sales"]:
            assert sum(D(lot["cost"]) for lot in s["lots"]) == D(s["cost"])
    txs = list((await session.execute(
        select(AssetTransaction).where(AssetTransaction.asset_id == asset.id)
    )).scalars())
    assert _cents(_recompute(txs)["realized_gain"]) == D("2.99")


async def test_fifo_lots_of_one_sale_add_up_to_the_row(
    client, auth_headers, session, test_user, test_workspace
):
    asset = await _asset(session, test_user, test_workspace)
    await _row(session, asset, "buy", "1", "10.005", date(2025, 1, 1), n=1)
    await _row(session, asset, "buy", "1", "10.005", date(2025, 2, 1), n=2)
    await _row(session, asset, "sell", "2", "20", date(2026, 1, 1), n=3)
    (sale,) = (await _report(client, auth_headers))["sales"]
    assert [D(lot["cost"]) for lot in sale["lots"]] == [D("10.01"), D("10.00")]
    assert D(sale["cost"]) == D("20.01")


@pytest.mark.parametrize("method", ["fifo", "average"])
async def test_split_with_a_remainder_through_the_api(
    client, auth_headers, session, test_user, test_workspace, method
):
    asset = await _asset(session, test_user, test_workspace)
    await _row(session, asset, "buy", "1", "10", date(2025, 1, 1), n=1)
    await _row(session, asset, "buy", "2", "10", date(2025, 2, 1), n=2)
    session.add(AssetTransaction(
        asset_id=asset.id, workspace_id=asset.workspace_id, kind="split", quantity=D("0"),
        price=D("0"), fee=D("0"), date=date(2025, 3, 1), source="manual",
        old_units=3, new_units=1, created_at=_T0 + timedelta(minutes=3),
    ))
    await session.commit()
    await _row(session, asset, "sell", "1", "40", date(2026, 1, 1), n=4)
    (sale,) = (await _report(client, auth_headers, method=method))["sales"]
    assert (D(sale["units"]), D(sale["units_short"]), D(sale["proceeds"])) == (D("1"), D("0"), D("40"))


async def test_approximate_rate_is_flagged(
    client, auth_headers, session, eur_user, test_workspace
):
    _fx(session, "EUR", date(2025, 3, 3), "0.90")  # nothing stored for the sale day
    asset = await _asset(session, eur_user, test_workspace, currency="USD")
    await _row(session, asset, "buy", "10", "100", date(2025, 3, 3), n=1)
    await _row(session, asset, "sell", "10", "120", date(2026, 3, 2), n=2)
    body = await _report(client, auth_headers)
    (sale,) = body["sales"]
    assert sale["converted"] and sale["rate_approximate"] is True
    assert body["approximate_count"] == 1
    # the exact-rate test above: nothing approximate
    assert (await _report(client, auth_headers, year=2025))["approximate_count"] == 0


async def test_exact_rates_are_not_approximate(
    client, auth_headers, session, eur_user, test_workspace
):
    _fx(session, "EUR", date(2025, 3, 3), "0.90")
    _fx(session, "EUR", date(2026, 3, 2), "0.80")
    asset = await _asset(session, eur_user, test_workspace, currency="USD")
    await _row(session, asset, "buy", "10", "100", date(2025, 3, 3), n=1)
    await _row(session, asset, "sell", "10", "120", date(2026, 3, 2), n=2)
    body = await _report(client, auth_headers)
    assert body["sales"][0]["rate_approximate"] is False and body["approximate_count"] == 0


async def test_lowercase_currency_is_the_primary_one(
    client, auth_headers, session, test_user, test_workspace
):
    asset = await _asset(session, test_user, test_workspace, currency="brl")
    await _fill_case_one(session, asset)
    body = await _report(client, auth_headers)
    assert {s["currency"] for s in body["sales"]} == {"BRL"}
    assert [t["currency"] for t in body["currency_totals"]] == ["BRL"]
    assert body["unconverted_count"] == 0 and body["approximate_count"] == 0
    assert D(body["gain_primary"]) == D("850")


async def test_manual_foreign_sale_without_purchase_date_is_unconverted(
    client, auth_headers, session, eur_user, test_workspace
):
    _fx(session, "EUR", date(2026, 7, 1), "0.80")
    session.add(Asset(
        id=uuid.uuid4(), user_id=eur_user.id, workspace_id=test_workspace.id, name="Flat",
        type="real_estate", currency="USD", valuation_method="manual",
        purchase_price=D("100"), sell_date=date(2026, 7, 1), sell_price=D("150"),
    ))
    await session.commit()
    body = await _report(client, auth_headers)
    (sale,) = body["sales"]
    assert sale["converted"] is False and D(sale["gain"]) == D("50")
    assert body["unconverted_count"] == 1


async def test_sold_without_purchase_price_is_counted(
    client, auth_headers, session, test_user, test_workspace, test_connection
):
    session.add(Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Flat",
        type="real_estate", currency="BRL", valuation_method="manual",
        sell_date=date(2026, 7, 1), sell_price=D("150"),
    ))
    session.add(Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Old",
        type="real_estate", currency="BRL", valuation_method="manual",
        sell_date=date(2024, 7, 1), sell_price=D("150"),
    ))
    await session.commit()
    body = await _report(client, auth_headers)
    assert body["sales"] == [] and body["excluded_no_cost"] == 1 and body["excluded_synced"] == 0


async def test_synced_sold_holding_with_a_purchase_price_enters_by_the_manual_path(
    client, auth_headers, session, test_user, test_workspace, test_connection
):
    await _asset(
        session, test_user, test_workspace, name="SYNC", units=D("3"),
        connection_id=test_connection.id, source="test", external_id="h-2",
        purchase_price=D("90"), sell_date=date(2026, 7, 1), sell_price=D("100"),
    )
    body = await _report(client, auth_headers)
    assert [(s["asset_name"], s["from_ledger"], D(s["gain"])) for s in body["sales"]] == [
        ("SYNC", False, D("10"))
    ]
    assert body["excluded_synced"] == 0 and body["excluded_no_cost"] == 0


async def test_oversell_rows_reach_the_report(
    client, auth_headers, session, test_user, test_workspace
):
    # A sale with nothing held is a row with 0 units and a gain of minus its fee,
    # the same as `_recompute` does; it is flagged through `units_short`.
    nothing = await _asset(session, test_user, test_workspace, name="NONE")
    await _row(session, nothing, "sell", "1", "10", date(2026, 1, 1), fee="2", n=0)
    for method in ("fifo", "average"):
        (row,) = (await _report(client, auth_headers, method=method))["sales"]
        assert (D(row["units"]), D(row["units_short"])) == (D("0"), D("1"))
        assert (D(row["proceeds"]), D(row["cost"]), D(row["gain"])) == (D("-2"), D("0"), D("-2"))
    await session.delete(nothing)
    await session.commit()
    asset = await _asset(session, test_user, test_workspace)
    await _row(session, asset, "buy", "5", "10", date(2026, 1, 1), n=1)
    await _row(session, asset, "sell", "8", "20", date(2026, 2, 1), n=2)
    for method in ("fifo", "average"):
        (sale,) = (await _report(client, auth_headers, method=method))["sales"]
        assert (D(sale["units"]), D(sale["units_short"])) == (D("5"), D("3"))
        assert (D(sale["proceeds"]), D(sale["cost"]), D(sale["gain"])) == (D("100"), D("50"), D("50"))


async def test_average_total_matches_the_cached_realized_gain(
    client, auth_headers, session, test_user, test_workspace
):
    asset = await _asset(session, test_user, test_workspace)
    for kind, qty, price, d in [
        ("buy", 10, 100, "2025-01-10"), ("buy", 10, 120, "2025-03-10"),
        ("buy", 10, 150, "2025-06-10"), ("sell", 15, 160, "2026-02-01"),
        ("sell", 10, 140, "2026-05-01"),
    ]:
        resp = await client.post(
            f"/api/assets/{asset.id}/transactions", headers=auth_headers,
            json={"kind": kind, "quantity": qty, "price": price, "date": d},
        )
        assert resp.status_code == 201, resp.text
    body = await _report(client, auth_headers, method="average")
    await session.refresh(asset)
    assert asset.realized_gain == D("716.67")
    assert sum(D(s["gain"]) for s in body["sales"]) == D("716.67")


async def test_average_primary_cost_is_priced_at_each_buy_date(
    client, auth_headers, session, eur_user, test_workspace
):
    _fx(session, "EUR", date(2025, 1, 10), "0.90")
    _fx(session, "EUR", date(2025, 2, 10), "0.80")
    _fx(session, "EUR", date(2026, 3, 2), "0.85")
    asset = await _asset(session, eur_user, test_workspace, currency="USD")
    await _row(session, asset, "buy", "10", "100", date(2025, 1, 10), n=1)
    await _row(session, asset, "buy", "10", "100", date(2025, 2, 10), n=2)
    await _row(session, asset, "sell", "10", "120", date(2026, 3, 2), n=3)
    (sale,) = (await _report(client, auth_headers, method="average"))["sales"]
    assert D(sale["cost"]) == D("1000")
    # 5 x 100 x 0.90 + 5 x 100 x 0.80
    assert D(sale["cost_primary"]) == D("850")
    assert D(sale["proceeds_primary"]) == D("1020")
    assert D(sale["gain_primary"]) == D("170")


@pytest.mark.parametrize("method", ["fifo", "average"])
async def test_manual_sold_holding_is_one_lot(
    client, auth_headers, session, test_user, test_workspace, method
):
    session.add(Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Flat",
        type="real_estate", currency="BRL", valuation_method="manual",
        purchase_date=date(2020, 5, 1), purchase_price=D("200000"),
        sell_date=date(2026, 7, 1), sell_price=D("250000"),
    ))
    await session.commit()
    (sale,) = (await _report(client, auth_headers, method=method))["sales"]
    assert sale["from_ledger"] is False
    assert [lot["acquired_on"] for lot in sale["lots"]] == ["2020-05-01"]
    assert D(sale["gain"]) == D("50000")


async def test_synced_holding_without_history_is_counted_and_archived_is_included(
    client, auth_headers, session, test_user, test_workspace, test_connection
):
    await _asset(session, test_user, test_workspace, name="SYNC", units=D("3"),
                 connection_id=test_connection.id, source="test", external_id="h-1")
    archived = await _asset(session, test_user, test_workspace, name="OLD", is_archived=True)
    await _fill_case_one(session, archived)
    body = await _report(client, auth_headers)
    assert body["excluded_synced"] == 1
    assert {s["asset_name"] for s in body["sales"]} == {"OLD"}


async def test_other_workspaces_sales_are_not_reported(
    client, auth_headers, session, test_user, test_workspace
):
    other = Workspace(
        id=uuid.uuid4(), name="Other", kind="personal", created_by_user_id=test_user.id,
        default_currency="BRL", locale="pt-BR",
    )
    session.add(other)
    await session.commit()
    await _fill_case_one(session, await _asset(session, test_user, other))
    body = await _report(client, auth_headers)
    assert body["sales"] == [] and body["years"] == []


async def test_viewer_can_read_the_report(
    client, viewer_auth_headers, auth_headers, session, test_user, test_workspace
):
    await _fill_case_one(session, await _asset(session, test_user, test_workspace))
    assert len((await _report(client, viewer_auth_headers))["sales"]) == 2


async def test_access_token_needs_the_assets_scope(client, auth_headers, session, test_user, test_workspace):
    await _fill_case_one(session, await _asset(session, test_user, test_workspace))

    async def token(scopes):
        resp = await client.post(
            "/api/access-tokens", headers=auth_headers, json={"name": "script", "scopes": scopes}
        )
        assert resp.status_code == 201, resp.text
        return {"Authorization": f"Bearer {resp.json()['token']}"}

    resp = await client.get(URL, params={"year": 2026}, headers=await token(["assets:read"]))
    assert resp.status_code == 200 and len(resp.json()["sales"]) == 2
    resp = await client.get(URL, params={"year": 2026}, headers=await token(["accounts:read"]))
    assert resp.status_code == 403


async def test_validation(client, auth_headers):
    assert (await client.get(URL, params={"year": 2026, "method": "lifo"}, headers=auth_headers)).status_code == 422
    assert (await client.get(URL, headers=auth_headers)).status_code == 422


@pytest.mark.parametrize("method", ["fifo", "average"])
async def test_primary_total_is_the_sum_of_the_rows_in_the_primary_currency(
    client, auth_headers, session, test_user, test_workspace, method
):
    # Bought 1 @ 0.998, sold 1 @ 1.004. Average cost rounds the gain (0.006 →
    # 0.01, the cached realized gain); FIFO rounds the lot's cost and the
    # proceeds (1.00 − 1.00). Either way the primary figures and the year's
    # total are the row's own.
    asset = await _asset(session, test_user, test_workspace, currency=test_user.primary_currency)
    await _row(session, asset, "buy", "1", "0.998", date(2026, 1, 5), n=1)
    await _row(session, asset, "sell", "1", "1.004", date(2026, 3, 5), n=2)
    body = await _report(client, auth_headers, method=method)
    (sale,) = body["sales"]
    expected = D("0.01") if method == "average" else D("0.00")
    assert (D(sale["gain"]), D(sale["gain_primary"])) == (expected, expected)
    assert D(body["gain_primary"]) == expected


async def test_primary_total_matches_the_rows_across_years(
    client, auth_headers, session, test_user, test_workspace
):
    # Two buys of 1 @ 10.005 (20.01 in all) in 2024, one sold in 2025 and one in
    # 2026. FIFO costs run 10.01 then 20.01, so 2026's row costs 10.00, gains
    # 10.00, and the year's total says the same.
    asset = await _asset(session, test_user, test_workspace, currency=test_user.primary_currency)
    await _row(session, asset, "buy", "1", "10.005", date(2024, 1, 5), n=1)
    await _row(session, asset, "buy", "1", "10.005", date(2024, 2, 5), n=2)
    await _row(session, asset, "sell", "1", "20", date(2025, 3, 5), n=3)
    await _row(session, asset, "sell", "1", "20", date(2026, 3, 5), n=4)
    body = await _report(client, auth_headers)
    (sale,) = body["sales"]
    assert (D(sale["cost"]), D(sale["gain"])) == (D("10.00"), D("10.00"))
    assert (D(body["cost_primary"]), D(body["gain_primary"])) == (D("10.00"), D("10.00"))
    assert [D(lot["cost_primary"]) for lot in sale["lots"]] == [D("10.00")]


async def test_manual_sale_without_a_sale_price_is_counted_as_left_out(
    client, auth_headers, session, test_user, test_workspace
):
    session.add(Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Car",
        type="vehicle", currency="BRL", valuation_method="manual",
        purchase_date=date(2020, 5, 1), purchase_price=D("30000"), sell_date=date(2026, 7, 1),
    ))
    await session.commit()
    body = await _report(client, auth_headers)
    assert body["sales"] == [] and body["excluded_no_cost"] == 1
