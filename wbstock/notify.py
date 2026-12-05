import json
import os
from datetime import date, timedelta

from .client import Transport, TransportError, https_transport
from .cover import Coverage, Status

TELEGRAM_LIMIT = 4096


class NotifyError(RuntimeError):
    pass


def _article_line(row: Coverage) -> str:
    top = row.top_warehouse
    warehouse = f"{top[0]} ({top[1]} шт.)" if top else "—"
    stock = f"{row.stock} шт." if row.stock is not None else "—"
    days = f"{row.days:.1f}".replace(".", ",") if row.days is not None else "—"
    return f"{row.article} · остаток {stock} · дней {days} · топ-склад {warehouse}"


def render_summary(rows: list[Coverage], *, start: date, as_of: date, demo: bool = False) -> str:
    title = "Остатки Wildberries"
    if demo:
        title += " · синтетические данные"
    end = as_of - timedelta(days=1)
    lines = [
        title,
        f"На {as_of:%d.%m.%Y} · продажи с {start:%d.%m.%Y} по {end:%d.%m.%Y} (МСК)",
        f"Артикулов {len(rows)} · в норме {sum(row.status == Status.OK for row in rows)}"
        f" · заказов за окно {sum(row.orders for row in rows)}",
    ]
    for status, label in (
        (Status.RED, "Красные"),
        (Status.YELLOW, "Жёлтые"),
        (Status.NO_SALES, "Нет продаж"),
        (Status.NO_STOCK_DATA, "Нет данных об остатках"),
    ):
        group = [row for row in rows if row.status == status]
        if group:
            lines.extend(("", f"{label} ({len(group)})"))
            for row in sorted(group, key=lambda item: (item.days or 0, item.article)):
                lines.append(_article_line(row))
    return "\n".join(lines)


def split_message(text: str, limit: int = TELEGRAM_LIMIT) -> list[str]:
    if limit < 1:
        raise ValueError("Лимит сообщения должен быть положительным.")
    parts = []
    start = 0
    while start < len(text):
        units = 0
        stop = start
        while stop < len(text):
            units += 2 if ord(text[stop]) > 0xFFFF else 1
            if units > limit:
                break
            stop += 1
        if stop == start:
            raise ValueError("Лимит сообщения меньше одного символа.")
        if stop < len(text):
            newline = text.rfind("\n", start, stop)
            if newline >= start:
                stop = newline + 1
        parts.append(text[start:stop])
        start = stop
    return parts


class TelegramNotifier:
    def __init__(self, transport: Transport | None = None):
        token = os.environ.get("TG_BOT_TOKEN", "").strip()
        self._chat_id = os.environ.get("TG_CHAT_ID", "").strip()
        if not token or not self._chat_id:
            raise NotifyError("Укажите TG_BOT_TOKEN и TG_CHAT_ID в окружении.")
        if not token.isascii() or any(not (char.isalnum() or char in ":_-") for char in token):
            raise NotifyError("TG_BOT_TOKEN имеет некорректный формат.")
        self._url = f"https://api.telegram.org/bot{token}/sendMessage"
        self._transport = transport if transport is not None else https_transport()

    def send(self, message: str) -> None:
        parts = split_message(message)
        for index, part in enumerate(parts, 1):
            body = json.dumps({"chat_id": self._chat_id, "text": part}, ensure_ascii=False).encode("utf-8")
            failure = self._send_part(body)
            if failure:
                raise NotifyError(f"Telegram, часть {index} из {len(parts)} — {failure}.")

    def _send_part(self, body: bytes) -> str | None:
        try:
            reply = self._transport("POST", self._url, {"Content-Type": "application/json"}, body)
        except TransportError:
            return "ошибка соединения"
        if reply.status != 200:
            return f"HTTP {reply.status}"
        try:
            payload = json.loads(reply.body)
            if isinstance(payload, dict) and payload.get("ok") is True:
                return None
        except ValueError:
            pass
        return "отправка не подтверждена"
