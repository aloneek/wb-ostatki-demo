import json
import os
import ssl
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

MOSCOW = timezone(timedelta(hours=3))
STATISTICS_URL = "https://statistics-api.wildberries.ru"
ANALYTICS_URL = "https://seller-analytics-api.wildberries.ru"
INVENTORY_PATH = "/api/v1/warehouse_remains"
SALES_PATH = "/api/v1/supplier/sales"
ORDERS_PATH = "/api/v1/supplier/orders"
INVENTORY_METADATA = {"To the client", "From the client", "Total in warehouses"}


class WBError(RuntimeError):
    pass


class TransportError(RuntimeError):
    pass


@dataclass(frozen=True)
class Response:
    status: int
    headers: Mapping[str, str]
    body: bytes = b""


Transport = Callable[[str, str, Mapping[str, str], bytes | None], Response]


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def https_transport() -> Transport:
    import certifi

    context = ssl.create_default_context(cafile=certifi.where())
    opener = build_opener(HTTPSHandler(context=context), NoRedirect())

    def request(method, url, headers, body):
        try:
            req = Request(url, data=body, headers=dict(headers), method=method)
            with opener.open(req, timeout=30) as reply:
                return Response(reply.status, dict(reply.headers.items()), reply.read())
        except HTTPError as reply:
            with reply:
                return Response(reply.code, dict(reply.headers.items()))
        except (URLError, OSError, HTTPException, ValueError):
            pass
        raise TransportError("Ошибка HTTPS-соединения.")

    return request


@dataclass(frozen=True)
class InventoryRow:
    article: str
    warehouses: dict[str, int]


@dataclass(frozen=True)
class Sale:
    article: str
    date: datetime
    sale_id: str


@dataclass(frozen=True)
class Order:
    article: str
    date: datetime
    cancelled: bool


def _moscow_datetime(value: object) -> datetime:
    if isinstance(value, str) and "T" in value:
        try:
            parsed = datetime.fromisoformat(value)
            return (parsed.replace(tzinfo=parsed.tzinfo or MOSCOW)).astimezone(MOSCOW)
        except (ValueError, OverflowError):
            pass
    raise WBError("WB вернул некорректную дату.")


def _object(value: object) -> dict:
    if isinstance(value, dict):
        return value
    raise WBError("WB вернул данные с неожиданной структурой.")


def _array(value: object) -> list:
    if isinstance(value, list):
        return value
    raise WBError("WB вернул данные с неожиданной структурой.")


def _string(value: object) -> str:
    if isinstance(value, str) and value.strip():
        return value
    raise WBError("WB вернул пустое или некорректное текстовое поле.")


def _inventory_row(value: object) -> InventoryRow:
    row = _object(value)
    warehouses: dict[str, int] = {}
    reported_total = None
    for entry in _array(row.get("warehouses")):
        warehouse = _object(entry)
        name = _string(warehouse.get("warehouseName"))
        quantity = warehouse.get("quantity")
        if type(quantity) is not int or quantity < 0:
            raise WBError("WB вернул некорректное количество товара.")
        if name == "Total in warehouses":
            reported_total = quantity
        if name not in INVENTORY_METADATA:
            warehouses[name] = warehouses.get(name, 0) + quantity
    if reported_total is not None and reported_total != sum(warehouses.values()):
        raise WBError("Итог WB расходится с суммой по складам.")
    return InventoryRow(_string(row.get("vendorCode")), warehouses)


def _order(row: dict) -> Order:
    cancelled = row.get("isCancel")
    if type(cancelled) is not bool:
        raise WBError("WB вернул некорректный признак отмены заказа.")
    return Order(_string(row.get("supplierArticle")), _moscow_datetime(row.get("date")), cancelled)


def _limit_header(headers: dict[str, str], name: str) -> int | None:
    try:
        value = int(headers.get(name, ""))
    except ValueError:
        return None
    return value if value >= 0 else None


class WBClient:
    def __init__(
        self,
        transport: Transport | None = None,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        attempts: int = 3,
        status_checks: int = 24,
    ):
        self._headers: dict[str, str] = {}
        if transport is None:
            token = os.environ.get("WB_TOKEN", "").strip()
            if not token:
                raise WBError("Укажите WB_TOKEN в окружении.")
            if not token.isascii() or any(char.isspace() for char in token):
                raise WBError("WB_TOKEN имеет некорректный формат.")
            self._headers["Authorization"] = token
            transport = https_transport()
        if attempts < 1 or status_checks < 1:
            raise ValueError("Число попыток должно быть положительным.")
        self._transport = transport
        self._sleep = sleep
        self._clock = clock
        self._attempts = attempts
        self._status_checks = status_checks
        self._ready_at: dict[str, float] = {}

    def _get(
        self,
        operation: str,
        url: str,
        interval: int,
        *,
        allow_no_data: bool = False,
    ):
        for attempt in range(self._attempts):
            delay = self._ready_at.get(operation, 0) - self._clock()
            if delay > 0:
                self._sleep(delay)
            try:
                reply = self._transport("GET", url, self._headers, None)
            except TransportError:
                break

            headers = {key.lower(): value for key, value in reply.headers.items()}
            retry = _limit_header(headers, "x-ratelimit-retry")
            reset = _limit_header(headers, "x-ratelimit-reset")
            remaining = _limit_header(headers, "x-ratelimit-remaining")
            retry_after = retry if retry is not None else reset
            retryable = reply.status == 429 or 500 <= reply.status <= 599
            wait = interval
            if retryable or remaining == 0:
                wait = max(interval, retry_after or 0)
            self._ready_at[operation] = self._clock() + wait

            if reply.status == 204 and allow_no_data:
                return None
            if reply.status == 200:
                try:
                    payload = json.loads(reply.body)
                except ValueError:
                    payload = None
                if payload is not None:
                    return payload
                raise WBError(f"WB вернул некорректный JSON ({operation}).")
            if retryable and attempt + 1 < self._attempts:
                continue
            limit = _limit_header(headers, "x-ratelimit-limit") if reply.status == 429 else None
            details = f", лимит из заголовка WB {limit}" if limit is not None else ""
            raise WBError(f"WB вернул HTTP {reply.status} ({operation}{details}).")
        raise WBError(f"Ошибка соединения с WB ({operation}).")

    def inventory(self) -> list[InventoryRow] | None:
        query = urlencode({"locale": "en", "groupBySa": "true"})
        base = f"{ANALYTICS_URL}{INVENTORY_PATH}"
        created = _object(self._get("создание отчёта", f"{base}?{query}", 60))
        task_id = _string(_object(created.get("data")).get("taskId"))
        task_url = f"{base}/tasks/{quote(task_id, safe='')}"

        for _ in range(self._status_checks):
            status = _object(self._get("статус отчёта", f"{task_url}/status", 5))
            if _string(_object(status.get("data")).get("status")) == "done":
                break
        else:
            raise WBError("WB не вернул статус done за отведённое число проверок.")

        report = self._get("скачивание отчёта", f"{task_url}/download", 60, allow_no_data=True)
        return None if report is None else [_inventory_row(row) for row in _array(report)]

    def _pages(self, operation: str, path: str, date_from: str, id_field: str) -> list[dict]:
        cursor = date_from
        rows: dict[str, dict] = {}
        while True:
            query = urlencode({"dateFrom": cursor, "flag": 0})
            page = _array(self._get(operation, f"{STATISTICS_URL}{path}?{query}", 60))
            if not page:
                return list(rows.values())
            previous_size = len(rows)
            for value in page:
                row = _object(value)
                rows[_string(row.get(id_field))] = row
            next_cursor = _string(_object(page[-1]).get("lastChangeDate"))
            if _moscow_datetime(next_cursor) < _moscow_datetime(cursor):
                raise WBError(f"WB вернул курсор, который движется назад ({operation}).")
            if next_cursor == cursor and len(rows) == previous_size:
                raise WBError(f"Пагинация WB остановилась до пустой страницы ({operation}).")
            cursor = next_cursor

    def sales(self, date_from: datetime) -> list[Sale]:
        rows = self._pages("продажи", SALES_PATH, date_from.isoformat(), "saleID")
        return [
            Sale(_string(row.get("supplierArticle")), _moscow_datetime(row.get("date")), row["saleID"])
            for row in rows
        ]

    def orders(self, date_from: datetime) -> list[Order]:
        return [
            _order(row)
            for row in self._pages("заказы", ORDERS_PATH, date_from.isoformat(), "srid")
        ]
