import json
import traceback
from collections import deque
from datetime import datetime
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit

import pytest

from wbstock import client as api

BASE = api.INVENTORY_PATH
TASK = f"{BASE}/tasks/test-task"
START = datetime(2026, 11, 21, tzinfo=api.MOSCOW)


def response(payload, status=200, headers=None):
    return api.Response(status, headers or {}, json.dumps(payload).encode())


class ScriptedWB:
    def __init__(self, *steps):
        self.steps = deque(steps)
        self.calls = []
        self.waits = []
        self.now = 0.0

    def request(self, method, url, headers, body):
        parts = urlsplit(url)
        self.calls.append((method, parts.netloc, parts.path, parse_qs(parts.query)))
        assert body is None
        path, reply = self.steps.popleft()
        assert parts.path == path
        return reply

    def sleep(self, seconds):
        self.waits.append(seconds)
        self.now += seconds

    def client(self, **kwargs):
        return api.WBClient(self.request, sleep=self.sleep, clock=lambda: self.now, **kwargs)


def test_inventory_create_poll_and_download():
    script = ScriptedWB(
        (BASE, response({"data": {"taskId": "test-task"}})),
        (f"{TASK}/status", response({"data": {"id": "test-task", "status": "pending"}})),
        (f"{TASK}/status", response({"data": {"id": "test-task", "status": "done"}})),
        (f"{TASK}/download", response([{
            "vendorCode": "article",
            "warehouses": [
                {"warehouseName": "To the client", "quantity": 14},
                {"warehouseName": "From the client", "quantity": 4},
                {"warehouseName": "Total in warehouses", "quantity": 5},
                {"warehouseName": "Minsk", "quantity": 5},
            ],
        }])),
    )
    assert script.client().inventory() == [api.InventoryRow("article", {"Minsk": 5})]
    assert script.waits == [5]
    assert script.calls[0] == (
        "GET", "seller-analytics-api.wildberries.ru", BASE, {"locale": ["en"], "groupBySa": ["true"]}
    )
    assert not script.steps


def test_inventory_download_accepts_204_without_json():
    script = ScriptedWB(
        (BASE, response({"data": {"taskId": "test-task"}})),
        (f"{TASK}/status", response({"data": {"id": "test-task", "status": "done"}})),
        (f"{TASK}/download", api.Response(204, {})),
    )
    assert script.client().inventory() is None


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (None, "некорректный JSON"),
        ([{"vendorCode": "article", "warehouses": [{"warehouseName": "Minsk", "quantity": True}]}],
         "количество"),
        ([{"vendorCode": "article", "warehouses": [{"warehouseName": "Total in warehouses", "quantity": 5}]}],
         "расходится"),
    ],
)
def test_inventory_rejects_malformed_or_inconsistent_download(payload, message):
    script = ScriptedWB(
        (BASE, response({"data": {"taskId": "test-task"}})),
        (f"{TASK}/status", response({"data": {"status": "done"}})),
        (f"{TASK}/download", response(payload)),
    )
    with pytest.raises(api.WBError, match=message):
        script.client().inventory()


def test_inventory_stops_waiting_for_unknown_status():
    pending = response({"data": {"status": "pending"}})
    script = ScriptedWB(
        (BASE, response({"data": {"taskId": "test-task"}})),
        (f"{TASK}/status", pending),
        (f"{TASK}/status", pending),
    )
    with pytest.raises(api.WBError, match="done"):
        script.client(status_checks=2).inventory()
    assert script.waits == [5]
    assert not script.steps


@pytest.mark.parametrize(
    ("path", "method", "id_key", "fields"),
    [
        (api.SALES_PATH, "sales", "saleID", {}),
        (api.ORDERS_PATH, "orders", "srid", {"isCancel": True}),
    ],
)
def test_statistics_pages_use_exact_cursor_deduplicate_and_wait(path, method, id_key, fields):
    cursor = "2026-11-21T11:00:00.1234567+03:00"
    first = {
        id_key: "S1",
        "date": "2026-11-20T21:15:00Z",
        "supplierArticle": "demo-01",
        "lastChangeDate": cursor,
        **fields,
    }
    second = {**first, id_key: "S2", "supplierArticle": "demo-02"}
    script = ScriptedWB(
        (path, response([first])),
        (path, response([first, second])),
        (path, response([])),
    )
    rows = getattr(script.client(), method)(START)
    assert [row.article for row in rows] == ["demo-01", "demo-02"]
    assert rows[0].date == datetime(2026, 11, 21, 0, 15, tzinfo=api.MOSCOW)
    assert [call[1:] for call in script.calls] == [
        ("statistics-api.wildberries.ru", path, {"dateFrom": [date_from], "flag": ["0"]})
        for date_from in [START.isoformat(), cursor, cursor]
    ]
    assert script.waits == [60, 60]


def test_stalled_pagination_fails_without_incomplete_report():
    path = api.SALES_PATH
    page = response([{"saleID": "S1", "lastChangeDate": "2026-11-21T12:00:00"}])
    script = ScriptedWB((path, page), (path, page))
    with pytest.raises(api.WBError, match="до пустой страницы"):
        script.client().sales(START)
    assert len(script.calls) == 2


@pytest.mark.parametrize(
    ("status", "headers", "expected_wait"),
    [
        (429, {"X-Ratelimit-Retry": "75", "X-Ratelimit-Reset": "100", "X-Ratelimit-Limit": "1"}, 75),
        (429, {"x-ratelimit-reset": "80"}, 80),
        (429, {"X-Ratelimit-Retry": "2"}, 60),
        (429, {"X-Ratelimit-Retry": "bad"}, 60),
        (503, {}, 60),
    ],
)
def test_rate_and_server_errors_are_retried(status, headers, expected_wait):
    path = api.SALES_PATH
    script = ScriptedWB((path, response({}, status, headers)), (path, response([])))
    assert script.client().sales(START) == []
    assert script.waits == [expected_wait]
    assert len(script.calls) == 2


def test_zero_remaining_respects_wb_retry_on_next_status_poll():
    script = ScriptedWB(
        (BASE, response({"data": {"taskId": "test-task"}})),
        (f"{TASK}/status", response({"data": {"status": "pending"}}, headers={
            "X-Ratelimit-Remaining": "0", "X-Ratelimit-Retry": "8",
        })),
        (f"{TASK}/status", response({"data": {"status": "done"}})),
        (f"{TASK}/download", api.Response(204, {})),
    )
    assert script.client().inventory() is None
    assert script.waits == [8]


def test_retry_limit_is_bounded():
    path = api.SALES_PATH
    limited = response({}, 429, {"X-Ratelimit-Limit": "1"})
    script = ScriptedWB((path, limited), (path, limited), (path, limited))
    with pytest.raises(api.WBError, match="HTTP 429.*лимит из заголовка WB 1"):
        script.client().sales(START)
    assert script.waits == [60, 60]


@pytest.mark.parametrize("kind", ["http", "json", "network"])
def test_wb_token_only_in_authorization_and_never_in_error(monkeypatch, caplog, kind):
    token = "synthetic-secret-marker"
    monkeypatch.setenv("WB_TOKEN", token)
    calls = []

    def transport(method, url, headers, body):
        calls.append(headers)
        assert token not in url
        if kind == "network":
            raise api.TransportError(f"Эхо {token}")
        if kind == "json":
            return api.Response(200, {}, f"invalid {token}".encode())
        return response({"message": token}, 401)

    monkeypatch.setattr(api, "https_transport", lambda: transport)
    with pytest.raises(api.WBError) as error:
        api.WBClient().sales(START)
    assert calls == [{"Authorization": token}]
    assert token not in "".join(traceback.format_exception(error.value))
    assert error.value.__context__ is None
    assert token not in caplog.text


def test_urllib_transport_redacts_underlying_connection_error(monkeypatch):
    class ClosedNetwork:
        def open(self, request, timeout):
            raise URLError("synthetic-secret-marker")

    monkeypatch.setattr(api, "build_opener", lambda *handlers: ClosedNetwork())
    with pytest.raises(api.TransportError) as error:
        api.https_transport()("GET", "https://example.invalid", {}, None)
    assert "synthetic-secret-marker" not in "".join(traceback.format_exception(error.value))
    assert error.value.__context__ is None


def test_live_client_requires_environment_token(monkeypatch):
    monkeypatch.delenv("WB_TOKEN", raising=False)
    with pytest.raises(api.WBError, match="WB_TOKEN"):
        api.WBClient()
