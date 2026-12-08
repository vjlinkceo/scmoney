"""Хранилище правил отслеживания (watchlist.json) и состояния мониторинга (monitor_state.json)."""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .models import quality_name, upgrade_tier


def _slugify(text: str) -> str:
    cleaned = re.sub(r"[^a-zA-Zа-яА-Я0-9_-]+", "_", text.strip().lower()).strip("_")
    return cleaned[:24] or "item"


@dataclass(frozen=True)
class WatchRule:
    """Правило отслеживания предмета (поддерживает диапазон качеств и тиры заточки)."""

    rule_id: str
    item_name: str
    item_id: str | None = None
    quality: int | None = None
    upgrade_level: int | None = None
    discount_percent: float = 15.0
    max_price: int | None = None
    min_profit: int = 0
    history_sample_size: int = 50
    interval_sec: float = 0.0
    enabled: bool = True
    min_quality: int | None = None
    max_quality: int | None = None
    use_upgrade_tiers: bool = False

    @property
    def is_multi_bucket(self) -> bool:
        """True, если правило хранит отдельные медианы по комбинациям (качество, тир)."""
        has_q_range = self.min_quality is not None or self.max_quality is not None
        return has_q_range or (self.use_upgrade_tiers and self.upgrade_level is None)

    def matches_quality(self, quality_code: int) -> bool:
        if self.quality is not None:
            return quality_code == self.quality
        if self.min_quality is not None and quality_code < self.min_quality:
            return False
        if self.max_quality is not None and quality_code > self.max_quality:
            return False
        return True

    def matches_upgrade(self, level: int) -> bool:
        if self.upgrade_level is None:
            return True
        if self.use_upgrade_tiers:
            return upgrade_tier(level) == upgrade_tier(self.upgrade_level)
        return level == self.upgrade_level

    def effective_upgrade(self, level: int) -> int:
        return upgrade_tier(level) if self.use_upgrade_tiers else level

    def bucket_key(self, quality_code: int, level: int) -> str:
        eff = self.effective_upgrade(level)
        return f"{self.rule_id}|{quality_code}|{eff}"

    def target_qualities(self) -> list[int]:
        if self.quality is not None:
            return [self.quality]
        lo = self.min_quality if self.min_quality is not None else 0
        hi = self.max_quality if self.max_quality is not None else 5
        return list(range(lo, hi + 1))

    def target_upgrades(self) -> list[int]:
        if self.upgrade_level is not None:
            return [self.effective_upgrade(self.upgrade_level)]
        return [0, 5, 10, 15] if self.use_upgrade_tiers else [0]

    def filter_description(self) -> str:
        parts: list[str] = []
        if self.quality is not None:
            parts.append(quality_name(self.quality))
        elif self.min_quality is not None or self.max_quality is not None:
            lo = self.min_quality if self.min_quality is not None else 0
            hi = self.max_quality if self.max_quality is not None else 5
            parts.append(f"{quality_name(lo)}–{quality_name(hi)}")

        if self.upgrade_level is not None:
            if self.use_upgrade_tiers:
                t = upgrade_tier(self.upgrade_level)
                parts.append(f"тир +{t}" if t < 15 else "+15")
            else:
                parts.append(f"+{self.upgrade_level}")
        elif self.use_upgrade_tiers:
            parts.append("тиры +0/+5/+10/+15")

        return ", ".join(parts)

    def compute_trigger_price(self, baseline_price: int | None) -> int | None:
        """Возвращает максимальную цену выкупа, при которой сделка считается выгодной."""
        pct_cap: int | None = None
        if baseline_price is not None and baseline_price > 0 and self.discount_percent > 0:
            pct_cap = round(baseline_price * max(0.0, 1.0 - self.discount_percent / 100.0))

        if self.max_price is not None and self.max_price > 0 and pct_cap is not None:
            return min(self.max_price, pct_cap)
        if self.max_price is not None and self.max_price > 0:
            return self.max_price
        return pct_cap

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.rule_id,
            "item_name": self.item_name,
            "item_id": self.item_id,
            "quality": self.quality,
            "min_quality": self.min_quality,
            "max_quality": self.max_quality,
            "upgrade_level": self.upgrade_level,
            "use_upgrade_tiers": self.use_upgrade_tiers,
            "discount_percent": self.discount_percent,
            "max_price": self.max_price,
            "min_profit": self.min_profit,
            "history_sample_size": self.history_sample_size,
            "interval_sec": self.interval_sec,
            "enabled": self.enabled,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any], index: int = 0) -> WatchRule:
        item_name = str(raw.get("item_name") or raw.get("name") or "").strip()
        item_id_raw = raw.get("item_id")
        item_id = str(item_id_raw).strip() if item_id_raw else None
        if not item_name and not item_id:
            raise ValueError(f"В правиле #{index + 1} не указаны item_name или item_id.")

        rule_id = str(raw.get("id") or raw.get("rule_id") or "").strip()
        if not rule_id:
            rule_id = f"{_slugify(item_name or item_id or 'rule')}_{index + 1}"

        qlt_raw = raw.get("quality")
        quality = int(qlt_raw) if qlt_raw is not None and str(qlt_raw) != "" else None

        min_q_raw = raw.get("min_quality")
        min_quality = int(min_q_raw) if min_q_raw is not None and str(min_q_raw) != "" else None
        max_q_raw = raw.get("max_quality")
        max_quality = int(max_q_raw) if max_q_raw is not None and str(max_q_raw) != "" else None

        ptn_raw = raw.get("upgrade_level")
        upgrade_level = int(ptn_raw) if ptn_raw is not None and str(ptn_raw) != "" else None

        use_tiers = bool(raw.get("use_upgrade_tiers", False))

        max_price_raw = raw.get("max_price")
        max_price = int(max_price_raw) if max_price_raw is not None and int(max_price_raw) > 0 else None

        discount_raw = raw.get("discount_percent", 15.0)
        discount_percent = float(discount_raw) if discount_raw is not None else 0.0

        return cls(
            rule_id=rule_id,
            item_name=item_name or str(item_id),
            item_id=item_id,
            quality=quality,
            upgrade_level=upgrade_level,
            discount_percent=max(0.0, min(95.0, discount_percent)),
            max_price=max_price,
            min_profit=max(0, int(raw.get("min_profit", 0) or 0)),
            history_sample_size=max(5, int(raw.get("history_sample_size", 50) or 50)),
            interval_sec=max(0.0, float(raw.get("interval_sec", 0.0) or 0.0)),
            enabled=bool(raw.get("enabled", True)),
            min_quality=min_quality,
            max_quality=max_quality,
            use_upgrade_tiers=use_tiers,
        )

    @classmethod
    def generate_id(cls, item_name: str) -> str:
        return f"{_slugify(item_name)}_{uuid.uuid4().hex[:6]}"


class WatchlistStore:
    """Чтение и сохранение правил отслеживания в JSON."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> list[WatchRule]:
        if not self.path.exists():
            self.save([])
            return []

        payload = json.loads(self.path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            raw_rules = payload.get("rules", [])
        elif isinstance(payload, list):
            raw_rules = payload
        else:
            raise ValueError("Файл watchlist.json должен содержать объект с полем 'rules' или список.")

        return [WatchRule.from_dict(entry, idx) for idx, entry in enumerate(raw_rules)]

    def save(self, rules: list[WatchRule]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"rules": [r.to_dict() for r in rules]}
        tmp_path = self.path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, self.path)


@dataclass(frozen=True)
class BaselineRecord:
    price: int
    sample_count: int
    updated_at: float

    def age_seconds(self, now: float | None = None) -> float:
        ref = time.time() if now is None else now
        return max(0.0, ref - self.updated_at)

    def is_stale(self, ttl_seconds: float, now: float | None = None) -> bool:
        return self.age_seconds(now) >= ttl_seconds

    def to_dict(self) -> dict[str, Any]:
        return {
            "price": self.price,
            "sample_count": self.sample_count,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> BaselineRecord:
        return cls(
            price=int(raw["price"]),
            sample_count=int(raw.get("sample_count", 0)),
            updated_at=float(raw.get("updated_at", 0.0)),
        )


@dataclass
class MonitorPersistedState:
    state: str = "running"
    pause_reason: str = ""
    last_listing_etag: str | None = None
    baselines: dict[str, BaselineRecord] = field(default_factory=dict)


class MonitorStateStore:
    """Сохраняет состояние мониторинга и суточные опорные цены между перезапусками."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> MonitorPersistedState:
        if not self.path.exists():
            return MonitorPersistedState()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return MonitorPersistedState()

        if not isinstance(raw, dict):
            return MonitorPersistedState()

        baselines: dict[str, BaselineRecord] = {}
        raw_baselines = raw.get("baselines") or {}
        if isinstance(raw_baselines, dict):
            for rule_id, entry in raw_baselines.items():
                if not isinstance(entry, dict):
                    continue
                try:
                    baselines[str(rule_id)] = BaselineRecord.from_dict(entry)
                except (KeyError, TypeError, ValueError):
                    continue

        etag = raw.get("last_listing_etag")
        return MonitorPersistedState(
            state=str(raw.get("state") or "running"),
            pause_reason=str(raw.get("pause_reason") or ""),
            last_listing_etag=str(etag) if etag else None,
            baselines=baselines,
        )

    def save(self, persisted: MonitorPersistedState) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "state": persisted.state,
            "pause_reason": persisted.pause_reason,
            "last_listing_etag": persisted.last_listing_etag,
            "baselines": {rid: rec.to_dict() for rid, rec in persisted.baselines.items()},
        }
        tmp_path = self.path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, self.path)
