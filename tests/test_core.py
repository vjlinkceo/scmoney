"""Юнит-тесты для парсера, каталога, статистики, API-клиента и экспорта CSV."""
from __future__ import annotations

import csv
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

from stalcraft.api import StalcraftClient
from stalcraft.catalog import ItemCatalog
from stalcraft.cli import parse_interactive_query, parse_lots_query
from stalcraft.config import AppConfig, load_dotenv
from stalcraft.exporter import export_history_csv
from stalcraft.formatter import format_price
from stalcraft.models import HistoryResult, Item, PriceStats, SaleRecord


class TestParsingAndFormatting(unittest.TestCase):
    def test_classic_query(self) -> None:
        q = parse_interactive_query("50 Осколок 3")
        self.assertEqual(q.count, 50)
        self.assertEqual(q.item_query, "Осколок")
        self.assertEqual(q.quality, 3)
        self.assertIsNone(q.upgrade_level)
        self.assertFalse(q.export_csv)

    def test_word_quality_upgrade_and_csv(self) -> None:
        q = parse_interactive_query("25 Чёрная дыра искл +15 --csv report.csv")
        self.assertEqual(q.count, 25)
        self.assertEqual(q.item_query, "Чёрная дыра")
        self.assertEqual(q.quality, 4)
        self.assertEqual(q.upgrade_level, 15)
        self.assertTrue(q.export_csv)
        self.assertEqual(q.csv_path, Path("report.csv"))

    def test_default_count_omitted(self) -> None:
        q = parse_interactive_query("Ёжик редкий +10 --csv")
        self.assertEqual(q.count, 50)
        self.assertEqual(q.item_query, "Ёжик")
        self.assertEqual(q.quality, 3)
        self.assertEqual(q.upgrade_level, 10)
        self.assertTrue(q.export_csv)
        self.assertIsNone(q.csv_path)

    def test_invalid_quality_and_upgrade(self) -> None:
        with self.assertRaises(ValueError):
            parse_interactive_query("10 Осколок 9")
        with self.assertRaises(ValueError):
            parse_interactive_query("10 Осколок +20")

    def test_lots_query(self) -> None:
        q = parse_lots_query("Осколок 4 +15 --csv lots.csv")
        self.assertEqual(q.item_query, "Осколок")
        self.assertEqual(q.quality, 4)
        self.assertEqual(q.upgrade_level, 15)
        self.assertTrue(q.export_csv)
        self.assertEqual(q.csv_path, Path("lots.csv"))

    def test_format_price(self) -> None:
        self.assertEqual(format_price(1250000), "1 250 000")
        self.assertEqual(format_price(500), "500")


class TestCatalog(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog = ItemCatalog([
            Item("5rwq", "Осколок"),
            Item("zy7y", "Ежик"),
            Item("5r5g", "Ледяной ежик"),
            Item("w4jo", "Черная дыра"),
            Item("4lkp", "Лампочка Ильича"),
        ])

    def test_yo_normalization(self) -> None:
        item, hints = self.catalog.find("Ёжик")
        self.assertIsNotNone(item)
        assert item is not None
        self.assertEqual(item.item_id, "zy7y")
        self.assertEqual(hints, [])

        item2, _ = self.catalog.find("Чёрная дыра")
        self.assertIsNotNone(item2)
        assert item2 is not None
        self.assertEqual(item2.item_id, "w4jo")

    def test_unique_prefix_and_substring(self) -> None:
        item, _ = self.catalog.find("оскол")
        self.assertIsNotNone(item)
        assert item is not None
        self.assertEqual(item.name, "Осколок")

        item2, _ = self.catalog.find("ильич")
        self.assertIsNotNone(item2)
        assert item2 is not None
        self.assertEqual(item2.name, "Лампочка Ильича")

    def test_ambiguous_returns_suggestions(self) -> None:
        item, hints = self.catalog.find("еж")
        self.assertIsNone(item)
        self.assertEqual({h.name for h in hints}, {"Ежик", "Ледяной ежик"})

    def test_typo_fuzzy_suggestion(self) -> None:
        item, hints = self.catalog.find("асколок")
        self.assertIsNone(item)
        self.assertIn("Осколок", [h.name for h in hints])


class TestStatsAndCsvExport(unittest.TestCase):
    def test_stats_and_export(self) -> None:
        t = datetime(2026, 11, 23, 12, 0, tzinfo=timezone.utc)
        records = [
            SaleRecord(100_000, 1, 100_000, t, quality=3, upgrade_level=0),
            SaleRecord(120_000, 1, 120_000, t, quality=3, upgrade_level=5),
            SaleRecord(500_000, 1, 500_000, t, quality=3, upgrade_level=15),
        ]
        stats = PriceStats.from_records(records)
        self.assertIsNotNone(stats)
        assert stats is not None
        self.assertEqual(stats.min_price, 100_000)
        self.assertEqual(stats.max_price, 500_000)
        self.assertEqual(stats.median_price, 120_000)
        self.assertEqual(stats.avg_price, 240_000)

        result = HistoryResult(
            item=Item("5rwq", "Осколок"),
            records=records,
            requested_count=10,
            quality=3,
            upgrade_level=None,
            scanned_records=10,
            hit_page_limit=False,
        )

        with tempfile.TemporaryDirectory() as tmp:
            saved = export_history_csv(result, export_dir=Path(tmp))
            self.assertTrue(saved.is_file())
            with saved.open("r", encoding="utf-8-sig", newline="") as fh:
                rows = list(csv.reader(fh, delimiter=";"))
            self.assertEqual(len(rows), 4)  # header + 3 rows
            self.assertEqual(rows[1][1], "Осколок")
            self.assertEqual(rows[1][3], "Редкий")
            self.assertEqual(rows[1][6], "100000")


class TestApiClientRetries(unittest.TestCase):
    def test_401_refreshes_token_and_429_retries(self) -> None:
        session = MagicMock()

        token_resp_1 = MagicMock(status_code=200)
        token_resp_1.json.return_value = {"access_token": "tok1", "expires_in": 3600}
        token_resp_2 = MagicMock(status_code=200)
        token_resp_2.json.return_value = {"access_token": "tok2", "expires_in": 3600}
        session.post.side_effect = [token_resp_1, token_resp_2]

        resp_401 = MagicMock(status_code=401, headers={})
        resp_429 = MagicMock(status_code=429, headers={"Retry-After": "1"})
        resp_200 = MagicMock(status_code=200, headers={})
        resp_200.json.return_value = {
            "prices": [
                {
                    "price": 150000,
                    "amount": 1,
                    "time": "2026-11-23T10:00:00Z",
                    "additional": {"qlt": 3, "ptn": 5},
                }
            ]
        }
        session.get.side_effect = [resp_401, resp_429, resp_200]

        sleeps: list[float] = []
        cfg = AppConfig(
            region="ru",
            client_id="id",
            client_secret="sec",
            base_dir=Path("."),
            export_dir=Path("exports"),
        )
        client = StalcraftClient(cfg, session=session, sleep_fn=sleeps.append)
        res = client.fetch_history(Item("5rwq", "Осколок"), count=5, quality=3)

        self.assertEqual(len(res.records), 1)
        self.assertEqual(res.records[0].unit_price, 150000)
        self.assertEqual(session.post.call_count, 2)
        self.assertEqual(sleeps, [1.0])


class TestDotenv(unittest.TestCase):
    def test_load_dotenv_does_not_override_existing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text('TEST_SC_KEY="hello"\n# comment\n', encoding="utf-8")
            load_dotenv(env_file)
            import os
            self.assertEqual(os.environ.pop("TEST_SC_KEY", None), "hello")


if __name__ == "__main__":
    unittest.main()
