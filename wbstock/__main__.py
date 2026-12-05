import argparse
import json
import os
import sys
from collections import deque
from datetime import date, datetime, time, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from .client import MOSCOW, Response, WBClient, WBError
from .cover import Settings, calculate
from .export import export_csv
from .notify import NotifyError, TelegramNotifier, render_summary

ENV_KEYS = {
    "WB_TOKEN",
    "TG_BOT_TOKEN",
    "TG_CHAT_ID",
    "WB_WINDOW_DAYS",
    "WB_RED_DAYS",
    "WB_YELLOW_DAYS",
}


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not separator or key not in ENV_KEYS:
            raise ValueError(f"Некорректная запись .env в строке {number}.")
        if value[:1] in ('"', "'"):
            if len(value) < 2 or value[-1] != value[0]:
                raise ValueError(f"Незакрытые кавычки .env в строке {number}.")
            value = value[1:-1]
        if "\x00" in value:
            raise ValueError(f"Некорректное значение .env в строке {number}.")
        os.environ.setdefault(key, value)


def load_settings() -> Settings:
    defaults = Settings()
    try:
        window_days = int(os.environ.get("WB_WINDOW_DAYS", defaults.window_days))
        red_days = float(os.environ.get("WB_RED_DAYS", defaults.red_days))
        yellow_days = float(os.environ.get("WB_YELLOW_DAYS", defaults.yellow_days))
    except ValueError:
        pass
    else:
        return Settings(window_days, red_days, yellow_days)
    raise ValueError("Настройки WB_WINDOW_DAYS, WB_RED_DAYS и WB_YELLOW_DAYS должны быть числами.")


def load_articles(path: Path) -> list[str]:
    articles = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        article = line.strip()
        if article and not article.startswith("#"):
            articles.append(article)
    if not articles:
        raise ValueError("Добавьте хотя бы один приоритетный артикул в articles.txt.")
    return articles


def load_fixtures(directory: Path) -> tuple[WBClient, date, list[str]]:
    try:
        scenario = json.loads((directory / "scenario.json").read_text(encoding="utf-8"))
        as_of = date.fromisoformat(scenario["as_of"])
        articles = scenario["articles"]
        if not isinstance(articles, list) or not articles or any(
            not isinstance(article, str) or not article.strip() for article in articles
        ):
            raise ValueError
        responses = {
            path: deque(payloads) for path, payloads in scenario["responses"].items()
        }
    except (AttributeError, KeyError, TypeError, ValueError):
        pass
    else:
        def replay(method, url, headers, body):
            route = responses.get(urlsplit(url).path)
            if not route:
                raise WBError("В фикстурах закончились ответы для запроса WB.")
            payload = route.popleft()
            return Response(200, {}, json.dumps(payload).encode("utf-8"))

        return WBClient(replay, sleep=lambda _: None), as_of, articles
    raise ValueError("Некорректный формат fixtures/scenario.json.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Сводка покрытия остатков Wildberries")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="получить данные и сформировать сводку")
    run.add_argument("--dry-run", action="store_true", help="напечатать сводку в терминале")
    run.add_argument("--fixtures", type=Path, help="использовать локальные образцы без сети")
    run.add_argument("--csv", type=Path, help="сохранить расчёт по всем артикулам")
    run.add_argument("--send", action="store_true", help="с --fixtures: отправить демо-сводку в Telegram")
    args = parser.parse_args(argv)

    try:
        notifier = None
        if args.fixtures is not None:
            client, as_of, articles = load_fixtures(args.fixtures)
            settings = Settings()
        else:
            load_env(Path(".env"))
            settings = load_settings()
            articles = load_articles(Path("articles.txt"))
            as_of = datetime.now(MOSCOW).date()
            client = WBClient()
            if not args.dry_run:
                notifier = TelegramNotifier()
        if args.fixtures is not None and args.send:
            load_env(Path(".env"))
            notifier = TelegramNotifier()

        start = as_of - timedelta(days=settings.window_days)
        date_from = datetime.combine(start, time.min, tzinfo=MOSCOW)
        rows = calculate(
            articles,
            client.inventory(),
            client.sales(date_from),
            client.orders(date_from),
            as_of=as_of,
            settings=settings,
        )
        message = render_summary(rows, start=start, as_of=as_of, demo=args.fixtures is not None)
        if args.csv is not None:
            export_csv(args.csv, rows)
        if notifier is None:
            print(message)
        else:
            notifier.send(message)
    except (OSError, ValueError, WBError, NotifyError) as error:
        print(f"Ошибка запуска — {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
