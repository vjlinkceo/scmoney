"""Экспорт истории продаж и активных лотов в CSV (совместимо с Excel на Windows)."""
from __future__ import annotations

import csv
import re
from datetime import datetime
from pathlib import Path
from typing import Sequence

from .models import AuctionLot, HistoryResult, Item, quality_name

_INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


def _sanitize_filename(part: str) -> str:
    cleaned = _INVALID_FILENAME_CHARS.sub("_", part).strip(" .")
    return re.sub(r"\s+", "_", cleaned) or "export"


def _resolve_export_path(
    prefix: str,
    item_name: str,
    quality: int | None,
    upgrade_level: int | None,
    path: Path | None,
    export_dir: Path | None,
) -> Path:
    if path is not None:
        target = path if path.suffix.lower() == ".csv" else path.with_suffix(".csv")
    else:
        parts = [prefix, _sanitize_filename(item_name)]
        if quality is not None:
            parts.append(_sanitize_filename(quality_name(quality)))
        if upgrade_level is not None:
            parts.append(f"plus{upgrade_level}")
        parts.append(datetime.now().strftime("%Y%m%d_%H%M%S"))
        directory = export_dir or Path("exports")
        target = directory / f"{'_'.join(parts)}.csv"

    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def export_history_csv(
    result: HistoryResult,
    path: Path | None = None,
    export_dir: Path | None = None,
    delimiter: str = ";",
) -> Path:
    """Сохраняет результаты истории продаж в UTF-8 with BOM CSV."""
    target = _resolve_export_path(
        prefix="history",
        item_name=result.item.name,
        quality=result.quality,
        upgrade_level=result.upgrade_level,
        path=path,
        export_dir=export_dir,
    )

    with target.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh, delimiter=delimiter)
        writer.writerow([
            "#",
            "Предмет",
            "ID",
            "Качество",
            "Код качества",
            "Заточка",
            "Цена за шт",
            "Общая цена",
            "Количество",
            "Время",
        ])
        for idx, rec in enumerate(result.records, 1):
            writer.writerow([
                idx,
                result.item.name,
                result.item.item_id,
                quality_name(rec.quality),
                rec.quality,
                rec.upgrade_level,
                rec.unit_price,
                rec.price_total,
                rec.amount,
                rec.time.strftime("%Y-%m-%d %H:%M:%S"),
            ])

    return target


def export_lots_csv(
    item: Item,
    lots: Sequence[AuctionLot],
    quality: int | None = None,
    upgrade_level: int | None = None,
    path: Path | None = None,
    export_dir: Path | None = None,
    delimiter: str = ";",
) -> Path:
    """Сохраняет активные лоты аукциона в UTF-8 with BOM CSV."""
    target = _resolve_export_path(
        prefix="lots",
        item_name=item.name,
        quality=quality,
        upgrade_level=upgrade_level,
        path=path,
        export_dir=export_dir,
    )

    with target.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh, delimiter=delimiter)
        writer.writerow([
            "#",
            "Предмет",
            "ID",
            "Качество",
            "Код качества",
            "Заточка",
            "Выкуп за шт",
            "Выкуп",
            "Текущая ставка",
            "Начальная ставка",
            "Количество",
            "Окончание",
        ])
        for idx, lot in enumerate(lots, 1):
            writer.writerow([
                idx,
                item.name,
                item.item_id,
                quality_name(lot.quality),
                lot.quality,
                lot.upgrade_level,
                lot.unit_buyout,
                lot.buyout_price,
                lot.current_price if lot.current_price is not None else "",
                lot.start_price,
                lot.amount,
                lot.end_time.strftime("%Y-%m-%d %H:%M:%S"),
            ])

    return target
