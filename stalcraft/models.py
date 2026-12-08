"""Модели данных и справочник качеств STALCRAFT."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from statistics import median
from typing import Any, Sequence


def normalize_text(text: str) -> str:
    """Нормализует текст для поиска: нижний регистр, ё -> е, схлопывание пробелов."""
    return " ".join(text.strip().lower().replace("ё", "е").split())


def parse_iso_datetime(value: str) -> datetime:
    """Парсит ISO-дату из API (с 'Z') и переводит в локальный часовой пояс."""
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone()


@dataclass(frozen=True)
class QualityInfo:
    code: int
    name: str
    color: str
    aliases: tuple[str, ...]


QUALITIES: dict[int, QualityInfo] = {
    0: QualityInfo(0, "Обычный", "", ("об", "обыч", "обычный", "сер", "серый", "common")),
    1: QualityInfo(1, "Необычный", "\033[92m", ("необ", "необычный", "зел", "зеленый", "uncommon")),
    2: QualityInfo(2, "Особый", "\033[94m", ("ос", "особ", "особый", "син", "синий", "special")),
    3: QualityInfo(3, "Редкий", "\033[95m", ("ред", "редкий", "роз", "розовый", "фиол", "rare")),
    4: QualityInfo(4, "Исключительный", "\033[91m", ("искл", "исключительный", "красн", "красный", "exceptional")),
    5: QualityInfo(5, "Легендарный", "\033[93m", ("лег", "легендарный", "желт", "желтый", "голд", "legendary")),
}

_QUALITY_ALIAS_MAP: dict[str, int] = {
    alias: info.code
    for info in QUALITIES.values()
    for alias in info.aliases
}


def parse_quality_token(token: str) -> int | None:
    """Распознаёт качество по цифре 0-5 или словесному алиасу ('редкий', 'искл', 'красный')."""
    norm = normalize_text(token)
    if norm.isdigit():
        val = int(norm)
        return val if val in QUALITIES else None
    return _QUALITY_ALIAS_MAP.get(norm)


def quality_name(code: int) -> str:
    info = QUALITIES.get(code)
    return info.name if info else str(code)


def upgrade_tier(level: int) -> int:
    """Приводит заточку к рыночному тиру: +0..+4 -> 0, +5..+9 -> 5, +10..+14 -> 10, +15 -> 15."""
    clamped = max(0, min(15, int(level)))
    return (clamped // 5) * 5


def parse_quality_range_token(token: str) -> tuple[int, int] | None:
    """Распознаёт диапазон качеств: '2+' -> (2, 5), 'особый+' -> (2, 5), '2-4' -> (2, 4)."""
    norm = normalize_text(token)
    if not norm:
        return None
    if norm.endswith("+") and len(norm) >= 2:
        start = parse_quality_token(norm[:-1])
        if start is not None:
            return start, 5
        return None
    if "-" in norm and not norm.startswith("-"):
        left, _, right = norm.partition("-")
        start = parse_quality_token(left)
        end = parse_quality_token(right)
        if start is not None and end is not None and start <= end:
            return start, end
    return None


@dataclass(frozen=True)
class Item:
    item_id: str
    name: str
    category: str = "artefact"
    russian_name: str = ""


@dataclass(frozen=True)
class SaleRecord:
    price_total: int
    amount: int
    unit_price: int
    time: datetime
    quality: int
    upgrade_level: int
    stats_random: float | None = None

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> SaleRecord:
        additional = raw.get("additional") or {}
        amount = max(int(raw.get("amount", 1) or 1), 1)
        price_total = int(raw.get("price", 0))
        unit_price = round(price_total / amount)
        stats_raw = additional.get("stats_random")
        stats_random = float(stats_raw) if stats_raw is not None else None
        return cls(
            price_total=price_total,
            amount=amount,
            unit_price=unit_price,
            time=parse_iso_datetime(raw["time"]),
            quality=int(additional.get("qlt", 0)),
            upgrade_level=int(additional.get("ptn", 0)),
            stats_random=stats_random,
        )


@dataclass(frozen=True)
class AuctionLot:
    item_id: str
    amount: int
    start_price: int
    current_price: int | None
    buyout_price: int
    start_time: datetime
    end_time: datetime
    quality: int
    upgrade_level: int
    stats_random: float | None = None

    @property
    def unit_buyout(self) -> int:
        return round(self.buyout_price / max(self.amount, 1)) if self.buyout_price > 0 else 0

    @property
    def bid_total(self) -> int:
        return (
            self.current_price
            if (self.current_price is not None and self.current_price > 0)
            else self.start_price
        )

    @property
    def unit_bid(self) -> int:
        return round(self.bid_total / max(self.amount, 1)) if self.bid_total > 0 else 0

    def lot_savings(self, reference_unit_price: int, alert_type: str) -> int:
        paid = self.bid_total if alert_type == "bid" else self.buyout_price
        return reference_unit_price * self.amount - paid

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> AuctionLot:
        additional = raw.get("additional") or {}
        stats_raw = additional.get("stats_random")
        stats_random = float(stats_raw) if stats_raw is not None else None
        current_raw = raw.get("currentPrice")
        return cls(
            item_id=str(raw.get("itemId", "")),
            amount=max(int(raw.get("amount", 1) or 1), 1),
            start_price=int(raw.get("startPrice", 0)),
            current_price=int(current_raw) if current_raw is not None else None,
            buyout_price=int(raw.get("buyoutPrice", 0)),
            start_time=parse_iso_datetime(raw["startTime"]),
            end_time=parse_iso_datetime(raw["endTime"]),
            quality=int(additional.get("qlt", 0)),
            upgrade_level=int(additional.get("ptn", 0)),
            stats_random=stats_random,
        )


@dataclass(frozen=True)
class PriceStats:
    count: int
    min_price: int
    max_price: int
    avg_price: int
    median_price: int

    @classmethod
    def from_records(cls, records: Sequence[SaleRecord]) -> PriceStats | None:
        if not records:
            return None
        prices = [r.unit_price for r in records]
        return cls(
            count=len(prices),
            min_price=min(prices),
            max_price=max(prices),
            avg_price=round(sum(prices) / len(prices)),
            median_price=round(median(prices)),
        )


@dataclass(frozen=True)
class HistoryResult:
    item: Item
    records: list[SaleRecord]
    requested_count: int
    quality: int | None
    upgrade_level: int | None
    scanned_records: int
    hit_page_limit: bool

    @property
    def stats(self) -> PriceStats | None:
        return PriceStats.from_records(self.records)


@dataclass(frozen=True)
class HistoryQuery:
    count: int
    item_query: str
    quality: int | None = None
    upgrade_level: int | None = None
    export_csv: bool = False
    csv_path: Path | None = None
