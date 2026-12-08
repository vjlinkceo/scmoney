"""Хранилище найденных сделок и дневной статистики профита (alerts_history.json)."""
from __future__ import annotations

import json
import os
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .models import quality_name


@dataclass
class AlertLogEntry:
    alert_id: str
    created_at: float
    alert_type: str  # "buyout" | "bid"
    rule_id: str
    item_id: str
    item_name: str
    quality: int
    upgrade_level: int
    amount: int
    price: int
    baseline_price: int | None
    trigger_price: int
    savings: int
    discount_pct: float
    end_time_iso: str
    remaining_seconds: int | None = None
    bought: bool = False
    lot_savings: int | None = None

    @property
    def total_savings(self) -> int:
        # Older files contain rounded unit savings only.
        return self.savings * self.amount if self.lot_savings is None else self.lot_savings

    def to_dict(self) -> dict[str, Any]:
        return {
            "alert_id": self.alert_id,
            "created_at": self.created_at,
            "alert_type": self.alert_type,
            "rule_id": self.rule_id,
            "item_id": self.item_id,
            "item_name": self.item_name,
            "quality": self.quality,
            "quality_name": quality_name(self.quality),
            "upgrade_level": self.upgrade_level,
            "amount": self.amount,
            "price": self.price,
            "baseline_price": self.baseline_price,
            "trigger_price": self.trigger_price,
            "savings": self.savings,
            "lot_savings": self.total_savings,
            "discount_pct": round(self.discount_pct, 1),
            "end_time_iso": self.end_time_iso,
            "remaining_seconds": self.remaining_seconds,
            "bought": self.bought,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> AlertLogEntry:
        return cls(
            alert_id=str(raw.get("alert_id") or uuid.uuid4().hex[:10]),
            created_at=float(raw.get("created_at", 0.0)),
            alert_type=str(raw.get("alert_type") or "buyout"),
            rule_id=str(raw.get("rule_id") or ""),
            item_id=str(raw.get("item_id") or ""),
            item_name=str(raw.get("item_name") or ""),
            quality=int(raw.get("quality", 0)),
            upgrade_level=int(raw.get("upgrade_level", 0)),
            amount=max(1, int(raw.get("amount", 1) or 1)),
            price=int(raw.get("price", 0)),
            baseline_price=(
                int(raw["baseline_price"])
                if raw.get("baseline_price") is not None
                else None
            ),
            trigger_price=int(raw.get("trigger_price", 0)),
            savings=int(raw.get("savings", 0)),
            lot_savings=int(raw["lot_savings"]) if raw.get("lot_savings") is not None else None,
            discount_pct=float(raw.get("discount_pct", 0.0)),
            end_time_iso=str(raw.get("end_time_iso") or ""),
            remaining_seconds=(
                int(raw["remaining_seconds"])
                if raw.get("remaining_seconds") is not None
                else None
            ),
            bought=bool(raw.get("bought", False)),
        )


class AlertHistoryStore:
    """Потокобезопасный журнал найденных сделок для дашборда и статистики за день."""

    def __init__(self, path: Path, max_entries: int = 1000) -> None:
        self.path = path
        self.max_entries = max_entries
        self._lock = threading.RLock()
        self._entries: list[AlertLogEntry] = self._load_from_disk()

    def _load_from_disk(self) -> list[AlertLogEntry]:
        if not self.path.exists():
            return []
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        if not isinstance(payload, list):
            return []
        result: list[AlertLogEntry] = []
        for raw in payload:
            if isinstance(raw, dict):
                try:
                    result.append(AlertLogEntry.from_dict(raw))
                except (TypeError, ValueError):
                    continue
        return result[-self.max_entries :]

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(".json.tmp")
        tmp_path.write_text(
            json.dumps([e.to_dict() for e in self._entries], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp_path, self.path)

    def add(self, entry: AlertLogEntry) -> AlertLogEntry:
        with self._lock:
            self._entries.append(entry)
            if len(self._entries) > self.max_entries:
                self._entries = self._entries[-self.max_entries :]
            self._save_locked()
            return entry

    def toggle_bought(self, alert_id: str) -> AlertLogEntry | None:
        with self._lock:
            for entry in self._entries:
                if entry.alert_id == alert_id:
                    entry.bought = not entry.bought
                    self._save_locked()
                    return entry
            return None

    def recent(self, limit: int = 50) -> list[AlertLogEntry]:
        with self._lock:
            return list(reversed(self._entries[-limit:]))

    def daily_stats(self, now: datetime | None = None) -> dict[str, Any]:
        ref = now or datetime.now().astimezone()
        today_date = ref.date()

        with self._lock:
            today_entries = [
                e
                for e in self._entries
                if datetime.fromtimestamp(e.created_at).astimezone().date() == today_date
            ]
            all_total = len(self._entries)
            all_potential = sum(max(0, e.total_savings) for e in self._entries)
            all_realized = sum(max(0, e.total_savings) for e in self._entries if e.bought)

        buyout_cnt = sum(1 for e in today_entries if e.alert_type == "buyout")
        bid_cnt = sum(1 for e in today_entries if e.alert_type == "bid")
        potential_profit = sum(max(0, e.total_savings) for e in today_entries)
        bought_entries = [e for e in today_entries if e.bought]
        realized_profit = sum(max(0, e.total_savings) for e in bought_entries)
        discounts = [e.discount_pct for e in today_entries if e.discount_pct > 0]
        avg_discount = round(sum(discounts) / len(discounts), 1) if discounts else 0.0
        best = max(today_entries, key=lambda e: e.total_savings) if today_entries else None

        return {
            "date": today_date.isoformat(),
            "today_total": len(today_entries),
            "today_buyout": buyout_cnt,
            "today_bid": bid_cnt,
            "today_bought_count": len(bought_entries),
            "today_potential_profit": potential_profit,
            "today_realized_profit": realized_profit,
            "today_avg_discount_pct": avg_discount,
            "today_best_deal": best.to_dict() if best else None,
            "all_time_total": all_total,
            "all_time_potential_profit": all_potential,
            "all_time_realized_profit": all_realized,
        }
