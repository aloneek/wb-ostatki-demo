from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum
from math import isfinite

from .client import InventoryRow, Order, Sale


class Status(StrEnum):
    RED = "красный"
    YELLOW = "жёлтый"
    OK = "в норме"
    NO_SALES = "нет продаж"
    NO_STOCK_DATA = "нет данных об остатках"


@dataclass(frozen=True)
class Settings:
    window_days: int = 14
    red_days: float = 3
    yellow_days: float = 7

    def __post_init__(self):
        if not 1 <= self.window_days <= 90:
            raise ValueError("WB_WINDOW_DAYS должен быть от 1 до 90.")
        if not isfinite(self.yellow_days) or not 0 <= self.red_days < self.yellow_days:
            raise ValueError("Пороги должны удовлетворять 0 ≤ WB_RED_DAYS < WB_YELLOW_DAYS.")


@dataclass(frozen=True)
class Coverage:
    article: str
    stock: int | None
    warehouses: dict[str, int]
    average_sales: float
    days: float | None
    status: Status
    orders: int

    @property
    def top_warehouse(self) -> tuple[str, int] | None:
        available = [(name, qty) for name, qty in self.warehouses.items() if qty > 0]
        return min(available, key=lambda item: (-item[1], item[0]), default=None)


def calculate(
    articles: list[str],
    inventory: list[InventoryRow] | None,
    sales: list[Sale],
    orders: list[Order],
    *,
    as_of: date,
    settings: Settings,
) -> list[Coverage]:
    priority = set(articles)
    start = as_of - timedelta(days=settings.window_days)
    stock_by_article: defaultdict[str, Counter[str]] = defaultdict(Counter)
    for row in inventory or []:
        if row.article in priority:
            stock_by_article[row.article].update(row.warehouses)

    net_sales: Counter[str] = Counter()
    for sale in sales:
        if sale.article not in priority or not start <= sale.date.date() < as_of:
            continue
        match sale.sale_id[:1]:
            case "S":
                net_sales[sale.article] += 1
            case "R":
                net_sales[sale.article] -= 1
            case _:
                raise ValueError("Неизвестный тип операции WB. Проверьте правило для saleID.")

    active_orders = Counter(
        order.article
        for order in orders
        if order.article in priority and not order.cancelled and start <= order.date.date() < as_of
    )
    coverage = []
    for article in dict.fromkeys(articles):
        warehouses = dict(stock_by_article.get(article, {}))
        stock = sum(warehouses.values()) if article in stock_by_article else None
        net = max(0, net_sales[article])
        average = net / settings.window_days
        days = None
        if stock is None:
            status = Status.NO_STOCK_DATA
        elif net == 0:
            status = Status.NO_SALES
        else:
            days = stock * settings.window_days / net
            if days <= settings.red_days:
                status = Status.RED
            elif days <= settings.yellow_days:
                status = Status.YELLOW
            else:
                status = Status.OK
        coverage.append(Coverage(article, stock, warehouses, average, days, status, active_orders[article]))
    return coverage
