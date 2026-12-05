import json
import traceback
from datetime import date

import pytest

from wbstock.client import Response
from wbstock.cover import Coverage, Status
from wbstock.notify import NotifyError, TelegramNotifier, render_summary, split_message


@pytest.mark.parametrize(
    "message",
    ["x" * 4096, "x" * 4097, ("кириллица\n" * 500), ("🙂" * 2200 + "\nдальше"), ""],
)
def test_split_preserves_text_under_telegram_limit(message):
    parts = split_message(message)
    assert "".join(parts) == message
    assert all(0 < len(part.encode("utf-16-le")) // 2 <= 4096 for part in parts)
    if len(message) > 4096 or message.startswith("🙂"):
        assert len(parts) > 1


def test_split_prefers_newline_when_available():
    assert split_message("abc\ndefgh\nij", 7) == ["abc\n", "defgh\n", "ij"]


def test_summary_lists_red_first_then_yellow_and_chooses_top_warehouse():
    rows = [
        Coverage("B", 3, {"Minsk": 1, "Warehouse WB Rus": 2}, 0.5, 6, Status.YELLOW, 1),
        Coverage("A", 2, {"Minsk": 2}, 1, 2, Status.RED, 0),
        Coverage("C", 10, {"Minsk": 10}, 1, 10, Status.OK, 0),
    ]
    message = render_summary(rows, start=date(2026, 11, 21), as_of=date(2026, 12, 5), demo=True)
    assert "синтетические данные" in message
    assert "Артикулов 3 · в норме 1 · заказов за окно 1" in message
    assert message.index("Красные") < message.index("Жёлтые")
    assert "A · остаток 2 шт. · дней 2,0 · топ-склад Minsk (2 шт.)" in message
    assert "B · остаток 3 шт. · дней 6,0 · топ-склад Warehouse WB Rus (2 шт.)" in message


def test_telegram_send_posts_parts_in_order(monkeypatch):
    monkeypatch.setenv("TG_BOT_TOKEN", "0:synthetic-marker")
    monkeypatch.setenv("TG_CHAT_ID", "-1000000")
    sent = []

    def transport(method, url, headers, body):
        assert method == "POST"
        assert url == "https://api.telegram.org/bot0:synthetic-marker/sendMessage"
        assert headers == {"Content-Type": "application/json"}
        payload = json.loads(body)
        assert payload["chat_id"] == "-1000000"
        assert "parse_mode" not in payload
        sent.append(payload["text"])
        return Response(200, {}, b'{"ok":true}')

    message = "Короткая сводка"
    notifier = TelegramNotifier(transport)
    notifier.send(message)
    assert sent == [message]

    long_message = "\n".join(["остаток 🟡" * 100] * 8)
    notifier.send(long_message)
    assert "".join(sent[1:]) == long_message
    assert len(sent) > 2


@pytest.mark.parametrize("status", [403, 200])
def test_telegram_failure_reports_part_and_hides_secrets(monkeypatch, status):
    token = "0:synthetic-marker"
    monkeypatch.setenv("TG_BOT_TOKEN", token)
    monkeypatch.setenv("TG_CHAT_ID", "-1000000")
    replies = iter([Response(200, {}, b'{"ok":true}'), Response(status, {}, token.encode())])
    notifier = TelegramNotifier(lambda *args: next(replies))
    with pytest.raises(NotifyError, match="часть 2 из 2") as error:
        notifier.send("т" * 5000)
    assert token not in "".join(traceback.format_exception(error.value))
