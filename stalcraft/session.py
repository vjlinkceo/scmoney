"""Выполнение запросов аукциона и сохранение последнего результата."""
from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path

from .api import ProgressCallback, StalcraftClient
from .catalog import ItemCatalog
from .exporter import export_history_csv, export_lots_csv
from .formatter import print_history, print_lots
from .models import AuctionLot, HistoryQuery, HistoryResult, Item
from .queries import LotsQuery


def _progress_printer(page: int, max_pages: int, found: int, target: int) -> None:
    if sys.stderr.isatty() and page > 1:
        sys.stderr.write(
            f"\rСканирование истории: стр. {page}/{max_pages} (найдено {found}/{target})..."
        )
        sys.stderr.flush()


def _clear_progress() -> None:
    if sys.stderr.isatty():
        sys.stderr.write("\r" + " " * 72 + "\r")
        sys.stderr.flush()


def _resolve_item(catalog: ItemCatalog, query: str) -> Item | None:
    item, suggestions = catalog.find(query)
    if item:
        return item
    if suggestions:
        names = ", ".join(s.name for s in suggestions)
        print(f"Предмет «{query}» не найден. Возможно: {names}")
    else:
        print(f"Предмет «{query}» не найден.")
    return None


@dataclass
class LotsResult:
    item: Item
    lots: list[AuctionLot]
    query: LotsQuery


def fetch_result(client: StalcraftClient, item: Item, query: HistoryQuery | LotsQuery,
                 on_progress: ProgressCallback | None = None) -> HistoryResult | LotsResult:
    if isinstance(query, HistoryQuery):
        return client.fetch_history(item, query.count, query.quality, query.upgrade_level,
                                    on_progress=on_progress)
    lots = client.fetch_lots(item, quality=query.quality, upgrade_level=query.upgrade_level)
    return LotsResult(item, lots, query)


def save_result(result, path: Path | None, export_dir: Path, delimiter: str = ";") -> Path:
    if isinstance(result, HistoryResult) and result.records:
        return export_history_csv(result, path=path, export_dir=export_dir, delimiter=delimiter)
    if isinstance(result, LotsResult) and result.lots:
        return export_lots_csv(result.item, result.lots, result.query.quality, result.query.upgrade_level,
                               path=path, export_dir=export_dir, delimiter=delimiter)
    raise ValueError("Нет данных для экспорта.")


@dataclass
class AuctionSession:
    client: StalcraftClient
    catalog: ItemCatalog
    export_dir: Path
    delimiter: str
    show_table: bool
    use_color: bool
    last_result: HistoryResult | LotsResult | None = field(default=None, init=False)

    def run(self, query: HistoryQuery | LotsQuery) -> None:
        item = _resolve_item(self.catalog, query.item_query)
        if item is None:
            return

        try:
            result = fetch_result(self.client, item, query, on_progress=_progress_printer)
        finally:
            if isinstance(query, HistoryQuery):
                _clear_progress()
        self.last_result = result
        if isinstance(result, HistoryResult):
            print_history(result, show_table=self.show_table, use_color=self.use_color)
        else:
            print_lots(item, result.lots, query.quality, query.upgrade_level, use_color=self.use_color)

        if query.export_csv:
            self.export(query.csv_path)

    def export(self, path: Path | None = None) -> None:
        try:
            saved = save_result(self.last_result, path, self.export_dir, self.delimiter)
        except ValueError as exc:
            print(exc)
            return
        print(f"Сохранено в CSV: {saved}\n")
