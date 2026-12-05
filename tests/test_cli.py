import csv
import json
from pathlib import Path

import pytest

from wbstock import __main__ as cli
from wbstock import client, notify

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("flags", [[], ["--dry-run"]])
def test_fixture_cli_is_offline_and_exports_same_result(monkeypatch, tmp_path, capsys, flags):
    def network_forbidden():
        pytest.fail("Фикстуры попытались открыть сетевой транспорт")

    monkeypatch.setattr(client, "https_transport", network_forbidden)
    monkeypatch.setattr(notify, "https_transport", network_forbidden)
    monkeypatch.setenv("WB_TOKEN", "synthetic-marker")
    monkeypatch.setenv("TG_BOT_TOKEN", "0:synthetic-marker")
    monkeypatch.setenv("TG_CHAT_ID", "-1000000")
    monkeypatch.setenv("WB_WINDOW_DAYS", "wrong")
    output = tmp_path / "out" / "stock.csv"
    assert cli.main(["run", "--fixtures", str(ROOT / "fixtures"), "--csv", str(output), *flags]) == 0
    captured = capsys.readouterr()
    assert not captured.err
    assert captured.out == (ROOT / "out" / "sample_report.txt").read_text(encoding="utf-8")
    with output.open(encoding="utf-8-sig", newline="") as stream:
        rows = {row["article"]: row for row in csv.DictReader(stream, delimiter=";")}
    assert len(rows) == 20
    assert rows["WB-DEMO-02"]["stock"] == "1"
    assert float(rows["WB-DEMO-02"]["days"]) == pytest.approx(2.8)
    assert rows["WB-DEMO-02"]["status"] == "красный"
    assert json.loads(rows["WB-DEMO-02"]["warehouses"]) == {
        "Minsk": 0, "Warehouse WB Rus": 1, "Warehouse WB SGT Rus": 0,
    }
    assert rows["WB-DEMO-05"]["days"] == ""
    assert rows["WB-DEMO-06"]["stock"] == "0"
    assert rows["WB-DEMO-06"]["status"] == "нет продаж"
    assert rows["WB-DEMO-07"]["stock"] == ""
    assert rows["WB-DEMO-07"]["status"] == "нет данных об остатках"
    assert rows["WB-DEMO-10"]["orders"] == "1"
    assert list(output.parent.iterdir()) == [output]


def test_cli_live_dry_run_uses_dotenv_and_priorities_but_skips_telegram(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.os, "environ", {"WB_WINDOW_DAYS": "8"})
    (tmp_path / ".env").write_text(
        '# local settings\nWB_TOKEN="synthetic-marker"\nWB_WINDOW_DAYS=9\nWB_RED_DAYS=2\nWB_YELLOW_DAYS=4\n',
        encoding="utf-8",
    )
    (tmp_path / "articles.txt").write_text("# watched\nUSER-A\nUSER-B\n", encoding="utf-8")
    ranges = []

    class FakeWB:
        def __init__(self):
            assert cli.os.environ["WB_TOKEN"] == "synthetic-marker"

        def inventory(self):
            return [client.InventoryRow("USER-A", {"Minsk": 1})]

        def sales(self, date_from):
            ranges.append(date_from)
            return [client.Sale("USER-A", date_from, f"S{i}") for i in range(3)]

        def orders(self, date_from):
            ranges.append(date_from)
            return []

    def sending_forbidden():
        pytest.fail("В dry-run создан Telegram-клиент")

    monkeypatch.setattr(cli, "WBClient", FakeWB)
    monkeypatch.setattr(cli, "TelegramNotifier", sending_forbidden)
    assert cli.main(["run", "--dry-run"]) == 0
    captured = capsys.readouterr()
    assert "Жёлтые (1)" in captured.out
    assert "USER-A · остаток 1 шт. · дней 2,7" in captured.out
    assert "USER-B · остаток —" in captured.out
    assert len(ranges) == 2 and ranges[0] == ranges[1]


def test_live_cli_dispatches_one_summary_to_telegram(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.os, "environ", {})
    (tmp_path / "articles.txt").write_text("USER-A\n", encoding="utf-8")
    sent = []

    class FakeWB:
        def inventory(self):
            return [client.InventoryRow("USER-A", {"Minsk": 0})]

        def sales(self, date_from):
            return [client.Sale("USER-A", date_from, "S1")]

        def orders(self, date_from):
            return []

    class FakeNotifier:
        def send(self, message):
            sent.append(message)

    monkeypatch.setattr(cli, "WBClient", FakeWB)
    monkeypatch.setattr(cli, "TelegramNotifier", FakeNotifier)
    assert cli.main(["run"]) == 0
    assert capsys.readouterr().out == ""
    assert len(sent) == 1
    assert "Красные (1)\nUSER-A · остаток 0 шт." in sent[0]


def test_cli_rejects_malformed_env_without_echoing_secret(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text('WB_TOKEN="synthetic-marker\n', encoding="utf-8")
    assert cli.main(["run", "--dry-run"]) == 1
    error = capsys.readouterr().err
    assert "строке 1" in error
    assert "synthetic-marker" not in error


def test_fixture_send_goes_to_telegram_only_with_flag(monkeypatch):
    sent = []

    def fake_transport(method, url, headers, body):
        sent.append(json.loads(body))

        class Reply:
            status = 200
            headers = {}
            body = b'{"ok": true, "result": {}}'
        return Reply()

    monkeypatch.setattr(notify, "https_transport", lambda: fake_transport)
    monkeypatch.setenv("TG_BOT_TOKEN", "0:synthetic-marker")
    monkeypatch.setenv("TG_CHAT_ID", "-1000000")
    assert cli.main(["run", "--fixtures", str(ROOT / "fixtures"), "--send"]) == 0
    assert sent and sent[0]["chat_id"] == "-1000000"
    assert "WB-DEMO-02" in "".join(part["text"] for part in sent)
