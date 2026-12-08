"""Проверки CLI через общую точку входа без обращения к сети."""
import csv
import io
import os
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from stalcraft.catalog import ItemCatalog
from stalcraft.cli import main
from stalcraft.models import Item
from stalcraft.queries import parse_lots_query


class CliWorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.item = Item("test", "Осколок")
        self.catalog = ItemCatalog([self.item])
        self.output = io.StringIO()
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(redirect_stdout(self.output))
        stack.enter_context(patch.dict(os.environ, {"STALCRAFT_ID": "test", "STALCRAFT_SECRET": "test"}))
        stack.enter_context(patch.object(ItemCatalog, "load", return_value=self.catalog))
        self.api = stack.enter_context(patch("stalcraft.api.StalcraftClient._get_json"))
        self.sale = {"price": 800, "time": "2026-01-01T10:00:00Z", "additional": {"qlt": 3}}
        self.lot = {"buyoutPrice": 950, "startTime": self.sale["time"],
                    "endTime": self.sale["time"], "additional": {"qlt": 3}}

    def rows(self, path):
        with path.open(encoding="utf-8-sig", newline="") as stream:
            return list(csv.DictReader(stream, delimiter=";"))

    def test_history_then_lots_exports_last_result(self):
        history = self.folder / "history file.csv"
        lots = self.folder / "lots file.csv"
        self.api.side_effect = [{"prices": [self.sale]}, {"lots": [self.lot]}]
        commands = [f'1 Осколок --csv "{history}"', "lots Осколок", f'csv "{lots}"', "exit"]
        with patch("builtins.input", side_effect=commands):
            self.assertEqual(main([], base_dir=self.folder), 0)
        self.assertEqual(self.rows(history)[0]["Цена за шт"], "800")
        self.assertEqual(self.rows(lots)[0]["Выкуп за шт"], "950")

    def test_empty_query_result_replaces_last_export(self):
        target = self.folder / "empty.csv"
        self.api.side_effect = [{"prices": [self.sale]}, {"lots": []}]
        commands = ["1 Осколок", "lots Осколок", f'export "{target}"', "0"]
        with patch("builtins.input", side_effect=commands):
            self.assertEqual(main([], base_dir=self.folder), 0)
        self.assertFalse(target.exists())
        self.assertIn("Нет данных", self.output.getvalue())

    def test_one_shot_flags_override_inline_filters(self):
        target = self.folder / "report.csv"
        self.api.return_value = {"lots": [self.lot]}
        args = ["--lots", "Осколок", "1", "+5", "-q", "редкий", "-p", "0", "--csv", str(target)]
        self.assertEqual(main(args, base_dir=self.folder), 0)
        self.assertEqual(self.rows(target)[0]["Выкуп"], "950")

    @unittest.skipUnless(os.name == "nt", "Пути Windows")
    def test_unquoted_windows_export_path(self):
        path = r"C:\Temp\lots.csv"
        self.assertEqual(parse_lots_query("Осколок --csv " + path).csv_path, Path(path))
