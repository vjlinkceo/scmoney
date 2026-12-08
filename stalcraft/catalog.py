"""Справочник предметов с кэшированием по языку/категориям и умным поиском."""
from __future__ import annotations

import difflib
import json
from tempfile import NamedTemporaryFile
import time
from pathlib import Path
from typing import Iterable

import requests

from .config import AppConfig, listing_url
from .models import Item, normalize_text

_CATEGORY_PRIORITY: dict[str, int] = {
    "artefact": 0,
    "weapon": 1,
    "armor": 2,
    "containers": 3,
    "backpacks": 4,
    "attachment": 5,
    "device": 6,
    "weapon_modules": 7,
    "medicine": 8,
    "supply": 9,
    "grenade": 10,
    "bullet": 11,
    "misc": 12,
    "other": 13,
}


class ItemCatalog:
    """Хранит и ищет предметы STALCRAFT (с нормализацией ё/е, префиксным и нечётким поиском)."""

    def __init__(self, items: Iterable[Item]) -> None:
        self._items: list[Item] = list(items)
        self._by_norm_name: dict[str, Item] = {}
        self._by_id: dict[str, Item] = {}
        for item in self._items:
            self._by_id.setdefault(item.item_id, item)
            for name in (item.name, item.russian_name):
                if not name:
                    continue
                key = normalize_text(name)
                existing = self._by_norm_name.get(key)
                if existing is None or _CATEGORY_PRIORITY.get(item.category, 99) < _CATEGORY_PRIORITY.get(existing.category, 99):
                    self._by_norm_name[key] = item

    def __len__(self) -> int:
        return len(self._items)

    @property
    def items(self) -> list[Item]:
        return list(self._items)

    def get_by_id(self, item_id: str) -> Item | None:
        return self._by_id.get(item_id)

    @classmethod
    def cache_path(
        cls,
        config: AppConfig,
        categories: tuple[str, ...] | None = ("artefact",),
    ) -> Path:
        cat_slug = "_".join(sorted(categories)) if categories else "all"
        return config.base_dir / f"catalog_cache_{config.lang}_{cat_slug}.json"

    @classmethod
    def load(
        cls,
        config: AppConfig,
        session: requests.Session | None = None,
        categories: tuple[str, ...] | None = ("artefact",),
        force_refresh: bool = False,
        timeout: float = 30,
    ) -> ItemCatalog:
        cache_file = cls.cache_path(config, categories)

        if not force_refresh and cache_file.exists():
            age = time.time() - cache_file.stat().st_mtime
            if age < config.cache_ttl_seconds:
                cached = cls._read_cache(cache_file)
                if cached is not None:
                    return cls(cached)

        http = session or requests.Session()
        own_http = session is None
        try:
            resp = http.get(listing_url(config.lang), timeout=timeout)
            resp.raise_for_status()
            raw_items = resp.json()
        finally:
            if own_http:
                http.close()

        items = cls._parse_listing(raw_items, config.lang, categories)
        cls._write_cache(cache_file, items)
        return cls(items)

    @staticmethod
    def _extract_category(data_path: str) -> str:
        parts = [p for p in data_path.strip("/").split("/") if p]
        if len(parts) >= 2 and parts[0] == "items":
            return parts[1]
        return parts[0] if parts else "other"

    @classmethod
    def _parse_listing(
        cls,
        raw_items: list[dict],
        lang: str,
        categories: tuple[str, ...] | None,
    ) -> list[Item]:
        result: list[Item] = []
        seen_ids: set[str] = set()
        for entry in raw_items:
            data_path = entry.get("data", "")
            if not data_path:
                continue
            if categories is None:
                matched_cat = cls._extract_category(data_path)
            else:
                matched_cat = next((c for c in categories if f"/{c}/" in data_path), None)
                if not matched_cat:
                    continue

            item_id = Path(data_path).stem
            if not item_id or item_id in seen_ids:
                continue
            lines = (entry.get("name") or {}).get("lines") or {}
            if not lines:
                continue
            name = lines.get(lang) or next(iter(lines.values()))
            seen_ids.add(item_id)
            russian_name = lines.get("ru", "")
            result.append(Item(item_id, name, matched_cat, russian_name if russian_name != name else ""))
        return result

    @staticmethod
    def _read_cache(cache_file: Path) -> list[Item] | None:
        try:
            payload = json.loads(cache_file.read_text(encoding="utf-8"))
            if not isinstance(payload, list):
                return None
            return [
                Item(
                    item_id=str(row["id"]),
                    name=str(row["name"]),
                    category=str(row.get("category", "artefact")),
                    russian_name=str(row.get("russian_name", "")),
                )
                for row in payload
            ]
        except (OSError, json.JSONDecodeError, KeyError, TypeError):
            return None

    @staticmethod
    def _write_cache(cache_file: Path, items: list[Item]) -> None:
        payload = [{"id": it.item_id, "name": it.name, "category": it.category,
                    **({"russian_name": it.russian_name} if it.russian_name else {})} for it in items]
        with NamedTemporaryFile(dir=cache_file.parent, delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp_path.replace(cache_file)
        finally:
            tmp_path.unlink(missing_ok=True)

    def find(self, query: str, max_suggestions: int = 6) -> tuple[Item | None, list[Item]]:
        """Ищет предмет: ID -> точное имя -> однозначный префикс/подстрока -> подсказки."""
        raw_stripped = query.strip()
        norm = normalize_text(query)
        if not norm:
            return None, []

        exact = self._by_norm_name.get(norm)
        if exact:
            return exact, []

        if raw_stripped in self._by_id:
            return self._by_id[raw_stripped], []

        prefix_matches: list[Item] = []
        substring_matches: list[Item] = []
        for key, item in self._by_norm_name.items():
            if key.startswith(norm):
                prefix_matches.append(item)
            elif norm in key:
                substring_matches.append(item)

        combined = list(dict.fromkeys(prefix_matches + substring_matches))
        if len(combined) == 1:
            return combined[0], []

        if combined:
            # Сортируем подсказки по приоритету категории, затем по длине имени
            combined.sort(key=lambda it: (_CATEGORY_PRIORITY.get(it.category, 99), len(it.name), it.name))
            return None, combined[:max_suggestions]

        # Нечёткий поиск при опечатках (например, "асколок" -> "Осколок")
        close_keys = difflib.get_close_matches(
            norm, self._by_norm_name.keys(), n=max_suggestions, cutoff=0.6
        )
        return None, list(dict.fromkeys(self._by_norm_name[k] for k in close_keys))
