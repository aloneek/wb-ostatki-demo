import csv
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from .cover import Coverage


def export_csv(path: Path, rows: list[Coverage]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8-sig", newline="", dir=path.parent, delete=False
        ) as output:
            temporary = Path(output.name)
            writer = csv.writer(output, delimiter=";")
            writer.writerow(
                ["article", "stock", "warehouses", "average_sales", "days", "status", "orders", "top_warehouse"]
            )
            for row in rows:
                top = row.top_warehouse
                writer.writerow(
                    [
                        row.article,
                        row.stock,
                        json.dumps(row.warehouses, ensure_ascii=False, sort_keys=True),
                        row.average_sales,
                        row.days,
                        row.status,
                        row.orders,
                        top[0] if top else "",
                    ]
                )
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
