"""Форматирование таблиц, статистики и цветного вывода в консоль."""
from __future__ import annotations

import os
import sys
from typing import Sequence

from .models import QUALITIES, AuctionLot, HistoryResult, Item, quality_name

RESET = "\033[0m"


def enable_ansi_colors() -> bool:
    """Включает поддержку ANSI-цветов в Windows-терминале, если вывод идёт в TTY."""
    if not sys.stdout.isatty():
        return False
    if os.name == "nt":
        os.system("")
    return True


def format_price(value: int) -> str:
    """Форматирует цену с пробелами между разрядами: 1250000 -> '1 250 000'."""
    return f"{value:_}".replace("_", " ")


def format_quality_cell(code: int, width: int = 16, use_color: bool = True) -> str:
    info = QUALITIES.get(code)
    name = info.name if info else str(code)
    color = info.color if (info and use_color) else ""
    if color:
        return f"{color}{name:<{width}}{RESET}"
    return f"{name:<{width}}"


def _filter_label(quality: int | None, upgrade_level: int | None) -> str:
    parts: list[str] = []
    if quality is not None:
        parts.append(f"качество: {quality_name(quality)}")
    if upgrade_level is not None:
        parts.append(f"заточка: +{upgrade_level}")
    return f" ({', '.join(parts)})" if parts else ""


def print_history(
    result: HistoryResult,
    show_table: bool = True,
    use_color: bool = True,
) -> None:
    label = _filter_label(result.quality, result.upgrade_level)
    if not result.records:
        suffix = (
            f" (просмотрено записей: {result.scanned_records})"
            if result.scanned_records
            else ""
        )
        print(f"\nПродаж «{result.item.name}»{label} не найдено{suffix}.\n")
        return

    print(
        f"\n{result.item.name}{label} — найдено продаж: "
        f"{len(result.records)} (запрошено {result.requested_count})"
    )
    if result.hit_page_limit:
        print(
            f"Примечание: достигнут лимит сканирования "
            f"(просмотрено {result.scanned_records} записей истории)."
        )

    if show_table:
        print()
        print(f"{'#':>3}  {'Качество':<16} {'Заточка':<8} {'Цена':>14}  Время")
        print("-" * 64)
        for idx, rec in enumerate(result.records, 1):
            q_cell = format_quality_cell(rec.quality, use_color=use_color)
            price_str = format_price(rec.unit_price)
            print(
                f"{idx:>3}  {q_cell} +{rec.upgrade_level:<7} "
                f"{price_str:>14}  {rec.time:%d.%m.%Y %H:%M}"
            )

    stats = result.stats
    if stats:
        print(
            f"\nСтатистика ({stats.count} шт.): "
            f"медиана {format_price(stats.median_price)} | "
            f"средняя {format_price(stats.avg_price)} | "
            f"мин {format_price(stats.min_price)} | "
            f"макс {format_price(stats.max_price)}\n"
        )


def print_lots(
    item: Item,
    lots: Sequence[AuctionLot],
    quality: int | None = None,
    upgrade_level: int | None = None,
    use_color: bool = True,
) -> None:
    label = _filter_label(quality, upgrade_level)
    if not lots:
        print(f"\nАктивных лотов «{item.name}»{label} сейчас нет.\n")
        return

    print(f"\nАктивные лоты — {item.name}{label}: найдено {len(lots)}\n")
    print(f"{'#':>3}  {'Качество':<16} {'Заточка':<8} {'Выкуп':>14} {'Ставка':>14}  Окончание")
    print("-" * 79)
    for idx, lot in enumerate(lots, 1):
        q_cell = format_quality_cell(lot.quality, use_color=use_color)
        buyout_str = format_price(lot.unit_buyout) if lot.unit_buyout > 0 else "—"
        bid_val = lot.current_price if lot.current_price is not None else lot.start_price
        bid_str = format_price(bid_val) if bid_val > 0 else "—"
        print(
            f"{idx:>3}  {q_cell} +{lot.upgrade_level:<7} "
            f"{buyout_str:>14} {bid_str:>14}  {lot.end_time:%d.%m.%Y %H:%M}"
        )

    buyouts = [lot.unit_buyout for lot in lots if lot.unit_buyout > 0]
    if buyouts:
        print(
            f"\nВыкуп: мин {format_price(min(buyouts))} | "
            f"макс {format_price(max(buyouts))} (лотов с выкупом: {len(buyouts)})\n"
        )
    else:
        print()
