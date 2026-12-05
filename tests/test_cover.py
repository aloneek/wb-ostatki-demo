from datetime import date, datetime

import pytest

from wbstock.client import MOSCOW, InventoryRow, Order, Sale
from wbstock.cover import Settings, Status, calculate

AS_OF = date(2026, 12, 5)


def event(day, hour=0):
    return datetime(2026, 12, day, hour, tzinfo=MOSCOW)


def test_coverage_aggregates_inventory_and_net_sales_over_completed_moscow_days():
    stocks = [
        InventoryRow("A", {"Minsk": 3, "Warehouse WB Rus": 1}),
        InventoryRow("A", {"Minsk": 2, "Warehouse WB Rus": 0}),
        InventoryRow("other", {"Minsk": 100}),
    ]
    sales = [
        Sale("A", event(1), "S1"),
        Sale("A", event(4, 23), "S2"),
        Sale("A", event(2), "S3"),
        Sale("A", event(4), "R1"),
        Sale("A", datetime(2026, 11, 30, 23, tzinfo=MOSCOW), "S4"),
        Sale("A", event(5), "S5"),
        Sale("other", event(2), "S6"),
    ]
    orders = [
        Order("A", event(1), False),
        Order("A", event(2), True),
        Order("A", event(5), False),
        Order("other", event(4), False),
    ]
    [row] = calculate(["A", "A"], stocks, sales, orders, as_of=AS_OF, settings=Settings(4))
    assert row.stock == 6
    assert row.warehouses == {"Minsk": 5, "Warehouse WB Rus": 1}
    assert row.top_warehouse == ("Minsk", 5)
    assert row.average_sales == 0.5
    assert row.days == 12
    assert row.status == Status.OK
    assert row.orders == 1


@pytest.mark.parametrize(
    ("quantity", "days", "status"),
    [(0, 0, Status.RED), (1, 2, Status.RED), (2, 4, Status.YELLOW), (3, 6, Status.OK)],
)
def test_coverage_threshold_boundaries_and_explicit_zero(quantity, days, status):
    [row] = calculate(
        ["A"], [InventoryRow("A", {"Minsk": quantity})], [Sale("A", event(4), "S1")], [],
        as_of=AS_OF, settings=Settings(2, 2, 4),
    )
    assert row.stock == quantity
    assert (row.days, row.status) == (days, status)
    assert row.top_warehouse == (("Minsk", quantity) if quantity else None)


@pytest.mark.parametrize("operations", [[], ["R1"], ["S1", "R1"]])
def test_no_sales_for_empty_window_or_nonpositive_net_demand(operations):
    sales = [Sale("A", event(4), sale_id) for sale_id in operations]
    [row] = calculate(
        ["A"], [InventoryRow("A", {"Minsk": 0})], sales, [],
        as_of=AS_OF, settings=Settings(),
    )
    assert row.stock == 0
    assert row.average_sales == 0
    assert row.days is None
    assert row.status == Status.NO_SALES


@pytest.mark.parametrize("inventory", [None, [], [InventoryRow("B", {"Minsk": 2})]])
def test_missing_stock_is_unknown_instead_of_zero(inventory):
    [row] = calculate(
        ["A"], inventory, [Sale("A", event(4), "S1")], [],
        as_of=AS_OF, settings=Settings(),
    )
    assert row.stock is None
    assert row.average_sales == 1 / 14
    assert row.days is None
    assert row.status == Status.NO_STOCK_DATA


def test_unknown_sale_type_fails_instead_of_corrupting_demand():
    with pytest.raises(ValueError, match="saleID"):
        calculate(
            ["A"], [], [Sale("A", event(4), "X-unknown")], [],
            as_of=AS_OF, settings=Settings(),
        )


@pytest.mark.parametrize("values", [(0, 3, 7), (91, 3, 7), (14, -1, 7), (14, 7, 7), (14, 3, float("inf"))])
def test_invalid_settings_are_rejected(values):
    with pytest.raises(ValueError):
        Settings(*values)
