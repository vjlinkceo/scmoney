"""Фоновый мониторинг аукциона STALCRAFT: сканирование лотов, суточные цены, техработы и патчи."""
from __future__ import annotations

import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from statistics import median
from typing import Any, Callable

import requests

from .api import ServerUnavailableError, StalcraftAPIError, StalcraftClient
from .catalog import ItemCatalog
from .config import AppConfig, BotConfig
from .history_store import AlertHistoryStore, AlertLogEntry
from .models import AuctionLot, Item, PriceStats, SaleRecord, upgrade_tier
from .watchlist import (
    BaselineRecord,
    MonitorPersistedState,
    MonitorStateStore,
    WatchlistStore,
    WatchRule,
)

logger = logging.getLogger(__name__)


class MonitorState(str, Enum):
    RUNNING = "running"
    MAINTENANCE = "maintenance"
    AWAITING_MANUAL_RESUME = "awaiting_manual_resume"
    PAUSED_MANUAL = "paused_manual"


@dataclass(frozen=True)
class DealAlert:
    rule: WatchRule
    item: Item
    lot: AuctionLot
    baseline_price: int | None
    trigger_price: int
    savings: int
    discount_pct: float
    alert_type: str = "buyout"  # "buyout" | "bid"
    remaining_seconds: int | None = None
    alert_id: str = ""
    effective_tier: int | None = None

    @property
    def lot_savings(self) -> int:
        reference = self.baseline_price or self.trigger_price
        return self.lot.lot_savings(reference, self.alert_type)


DealCallback = Callable[[DealAlert], None]
StatusCallback = Callable[[MonitorState, str, dict[str, Any]], None]
CatalogReloadFn = Callable[[], ItemCatalog]


class MarketMonitor:
    """Постоянно сканирует выбранные предметы, обновляет медиану раз в сутки и отслеживает техработы."""

    def __init__(
        self,
        app_config: AppConfig,
        bot_config: BotConfig,
        client: StalcraftClient,
        catalog: ItemCatalog,
        on_deal: DealCallback | None = None,
        on_status_change: StatusCallback | None = None,
        reload_catalog_fn: CatalogReloadFn | None = None,
        time_fn: Callable[[], float] = time.time,
    ) -> None:
        self.app_config = app_config
        self.bot_config = bot_config
        self.client = client
        self.catalog = catalog
        self.on_deal = on_deal
        self.on_status_change = on_status_change
        self._reload_catalog_fn = reload_catalog_fn or self._default_reload_catalog
        self._time = time_fn

        self.watchlist_store = WatchlistStore(bot_config.watchlist_path)
        self.state_store = MonitorStateStore(bot_config.state_path)
        self.history_store = AlertHistoryStore(bot_config.alerts_history_path)

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._rules: list[WatchRule] = []
        self._baselines: dict[str, BaselineRecord] = {}
        self._state: MonitorState = MonitorState.RUNNING
        self._pause_reason: str = ""
        self._last_listing_etag: str | None = None

        self._seen_lots: dict[tuple[Any, ...], datetime] = {}
        self._last_rule_scan: dict[str, float] = {}
        self._last_baseline_attempt: dict[str, float] = {}
        self._last_patch_check_at: float = 0.0
        self._last_scan_at: float | None = None
        self._last_cycle_sec: float = 0.0
        self._last_cycle_items: int = 0
        self._alerts_sent: int = 0
        self._started: bool = False

    def _default_reload_catalog(self) -> ItemCatalog:
        return ItemCatalog.load(
            self.app_config,
            session=self.client.session,
            categories=None,
            force_refresh=True,
        )

    def load_initial_state(self) -> None:
        """Загружает watchlist.json и monitor_state.json без запуска фонового потока."""
        with self._lock:
            self._rules = self.watchlist_store.load()
            persisted = self.state_store.load()
            self._baselines = dict(persisted.baselines)
            self._pause_reason = persisted.pause_reason
            self._last_listing_etag = persisted.last_listing_etag

            try:
                self._state = MonitorState(persisted.state)
            except ValueError:
                self._state = MonitorState.RUNNING

            if self._last_listing_etag is None:
                etag = self.client.check_listing_etag(self.app_config.lang)
                if etag:
                    self._last_listing_etag = etag

            self._persist_state_locked()
            self._started = True

    def start(self) -> None:
        """Инициализирует состояние и запускает фоновый поток мониторинга."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._wake_event.clear()
            self.load_initial_state()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="market-monitor",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        self._wake_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        with self._lock:
            self._persist_state_locked()

    def _persist_state_locked(self) -> None:
        persisted = MonitorPersistedState(
            state=self._state.value,
            pause_reason=self._pause_reason,
            last_listing_etag=self._last_listing_etag,
            baselines=dict(self._baselines),
        )
        self.state_store.save(persisted)

    def _resolve_rule_item(self, rule: WatchRule) -> Item | None:
        with self._lock:
            catalog = self.catalog
        if rule.item_id:
            by_id = catalog.get_by_id(rule.item_id)
            if by_id is not None:
                return by_id
            return Item(item_id=rule.item_id, name=rule.item_name, category="other")
        item, _ = catalog.find(rule.item_name)
        return item

    def _rule_baselines_locked(self, rule: WatchRule) -> dict[str, BaselineRecord]:
        prefix = f"{rule.rule_id}|"
        return {
            k: v
            for k, v in self._baselines.items()
            if k == rule.rule_id or k.startswith(prefix)
        }

    def _clear_rule_baselines_locked(self, rule_id: str) -> None:
        prefix = f"{rule_id}|"
        to_delete = [k for k in self._baselines if k == rule_id or k.startswith(prefix)]
        for k in to_delete:
            self._baselines.pop(k, None)

    def rule_bucket_baselines(self, rule: WatchRule) -> list[tuple[int, int, BaselineRecord]]:
        """Возвращает отсортированный список (quality, tier, BaselineRecord) для правила."""
        prefix = f"{rule.rule_id}|"
        buckets: list[tuple[int, int, BaselineRecord]] = []
        with self._lock:
            for key, rec in self._baselines.items():
                if not key.startswith(prefix):
                    continue
                parts = key[len(prefix) :].split("|")
                if len(parts) != 2:
                    continue
                try:
                    buckets.append((int(parts[0]), int(parts[1]), rec))
                except ValueError:
                    continue
            if not buckets and rule.rule_id in self._baselines:
                q = rule.quality if rule.quality is not None else 0
                t = rule.effective_upgrade(rule.upgrade_level or 0)
                buckets.append((q, t, self._baselines[rule.rule_id]))
        buckets.sort(key=lambda row: (row[0], row[1]))
        return buckets

    def _refresh_multi_bucket_baseline(self, item: Item, rule: WatchRule) -> BaselineRecord | None:
        target_pairs = {
            (q, t)
            for q in rule.target_qualities()
            for t in rule.target_upgrades()
        }
        grouped: dict[tuple[int, int], list[int]] = {}
        page_size = self.app_config.page_size
        offset = 0

        for _ in range(self.app_config.max_pages):
            raw_page = self.client.fetch_history_page(item.item_id, offset, page_size)
            for raw in raw_page:
                rec = SaleRecord.from_api(raw)
                if not rule.matches_quality(rec.quality) or not rule.matches_upgrade(rec.upgrade_level):
                    continue
                pair = (rec.quality, rule.effective_upgrade(rec.upgrade_level))
                bucket = grouped.setdefault(pair, [])
                if len(bucket) < rule.history_sample_size:
                    bucket.append(rec.unit_price)

            offset += len(raw_page)
            if len(raw_page) < page_size:
                break
            if target_pairs and all(
                len(grouped.get(pair, ())) >= rule.history_sample_size for pair in target_pairs
            ):
                break

        if not grouped:
            return None

        now_ts = self._time()
        all_prices: list[int] = []
        with self._lock:
            self._clear_rule_baselines_locked(rule.rule_id)
            for (q, tier), prices in grouped.items():
                all_prices.extend(prices)
                self._baselines[rule.bucket_key(q, tier)] = BaselineRecord(
                    price=round(median(prices)),
                    sample_count=len(prices),
                    updated_at=now_ts,
                )
            self._persist_state_locked()

        return BaselineRecord(
            price=round(median(all_prices)),
            sample_count=len(all_prices),
            updated_at=now_ts,
        )

    def _refresh_rule_baseline(self, rule: WatchRule) -> BaselineRecord | None:
        self._last_baseline_attempt[rule.rule_id] = self._time()
        item = self._resolve_rule_item(rule)
        if item is None:
            logger.warning("Предмет «%s» (правило %s) не найден в базе.", rule.item_name, rule.rule_id)
            return None

        try:
            if rule.is_multi_bucket:
                res = self._refresh_multi_bucket_baseline(item, rule)
                if res is None:
                    logger.info("Нет истории продаж для %s (правило %s).", item.name, rule.rule_id)
                return res

            api_upgrade = None if rule.use_upgrade_tiers else rule.upgrade_level
            history = self.client.fetch_history(
                item=item,
                count=rule.history_sample_size,
                quality=rule.quality,
                upgrade_level=api_upgrade,
            )
        except (StalcraftAPIError, requests.RequestException) as exc:
            logger.warning("Не удалось обновить опорную цену для %s: %s", item.name, exc)
            return None

        records = [r for r in history.records if rule.matches_upgrade(r.upgrade_level)]
        stats = PriceStats.from_records(records)
        if stats is None:
            logger.info("Нет истории продаж для %s (правило %s).", item.name, rule.rule_id)
            return None

        record = BaselineRecord(
            price=stats.median_price,
            sample_count=stats.count,
            updated_at=self._time(),
        )
        with self._lock:
            self._clear_rule_baselines_locked(rule.rule_id)
            self._baselines[rule.rule_id] = record
            self._persist_state_locked()
        return record

    def _ensure_fresh_baselines(self) -> None:
        ttl = self.bot_config.baseline_refresh_hours * 3600.0
        now = self._time()
        with self._lock:
            rules = [r for r in self._rules if r.enabled and r.discount_percent > 0]
            stale: list[WatchRule] = []
            for r in rules:
                recs = self._rule_baselines_locked(r)
                if not recs:
                    if now - self._last_baseline_attempt.get(r.rule_id, 0.0) >= 300.0:
                        stale.append(r)
                elif any(rec.is_stale(ttl, now) for rec in recs.values()):
                    stale.append(r)

        for rule in stale:
            if self._stop_event.is_set():
                break
            self._refresh_rule_baseline(rule)

    def refresh_all_baselines(self) -> tuple[int, int]:
        """Принудительно пересчитывает опорные цены по истории для всех активных правил."""
        with self._lock:
            rules = [r for r in self._rules if r.enabled]

        updated = 0
        for rule in rules:
            if self._stop_event.is_set():
                break
            if self._refresh_rule_baseline(rule) is not None:
                updated += 1
        return updated, len(rules)

    def reload_watchlist(self) -> int:
        with self._lock:
            self._rules = self.watchlist_store.load()
            count = len(self._rules)
        if self._state == MonitorState.RUNNING:
            self._ensure_fresh_baselines()
        return count

    def add_rule(self, rule: WatchRule) -> tuple[WatchRule, BaselineRecord | None]:
        item = self._resolve_rule_item(rule)
        if item is not None and not rule.item_id:
            rule = replace(rule, item_name=item.name, item_id=item.item_id)

        with self._lock:
            self._rules.append(rule)
            self.watchlist_store.save(self._rules)

        baseline = self._refresh_rule_baseline(rule) if rule.enabled and rule.discount_percent > 0 else None
        return rule, baseline

    def remove_rule(self, identifier: str) -> WatchRule | None:
        ident = identifier.strip()
        with self._lock:
            target_idx: int | None = None
            if ident.isdigit():
                idx = int(ident) - 1
                if 0 <= idx < len(self._rules):
                    target_idx = idx
            if target_idx is None:
                for i, rule in enumerate(self._rules):
                    if rule.rule_id == ident:
                        target_idx = i
                        break
            if target_idx is None:
                return None

            removed = self._rules.pop(target_idx)
            self._clear_rule_baselines_locked(removed.rule_id)
            self._last_baseline_attempt.pop(removed.rule_id, None)
            self.watchlist_store.save(self._rules)
            self._persist_state_locked()
            return removed

    def list_rules(self) -> list[tuple[WatchRule, BaselineRecord | None]]:
        with self._lock:
            return [(r, self._baselines.get(r.rule_id)) for r in self._rules]

    def _enter_maintenance(self, reason: str, details: dict[str, Any] | None = None) -> None:
        with self._lock:
            if self._state == MonitorState.MAINTENANCE:
                return
            self._state = MonitorState.MAINTENANCE
            self._pause_reason = reason
            self._persist_state_locked()
            state = self._state

        if self.on_status_change:
            self.on_status_change(state, reason, details or {})

    def _check_patch_etag(self, now: float) -> bool:
        """Возвращает True, если обнаружен патч и мониторинг переведён в MAINTENANCE."""
        if now - self._last_patch_check_at < self.bot_config.patch_check_sec:
            return False
        self._last_patch_check_at = now
        new_etag = self.client.check_listing_etag(self.app_config.lang)
        if not new_etag:
            return False

        with self._lock:
            prev_etag = self._last_listing_etag
            if prev_etag is None:
                self._last_listing_etag = new_etag
                self._persist_state_locked()
                return False
            if new_etag == prev_etag:
                return False
            self._last_listing_etag = new_etag

        self._enter_maintenance(
            "Обнаружено обновление игры (патч). Мониторинг приостановлен до проверки серверов.",
            {"old_etag": prev_etag, "new_etag": new_etag},
        )
        return True

    def _probe_item_id(self) -> str:
        with self._lock:
            for rule in self._rules:
                item = self._resolve_rule_item(rule)
                if item:
                    return item.item_id
        return "5rwq"

    def _fetch_lots_for_item(self, item: Item) -> tuple[Item, list[AuctionLot]]:
        lots = self.client.fetch_lots(item=item, limit=200, sort="buyout_price", order="asc")
        return item, lots

    @staticmethod
    def _lot_key(
        alert_type: str,
        rule_id: str,
        item_id: str,
        lot: AuctionLot,
        effective_price: int,
    ) -> tuple[Any, ...]:
        return (
            alert_type,
            rule_id,
            item_id,
            lot.start_time.isoformat(),
            lot.end_time.isoformat(),
            effective_price,
            lot.start_price,
            lot.quality,
            lot.upgrade_level,
            lot.amount,
        )

    def _prune_seen_lots_locked(self, now_dt: datetime) -> None:
        expired = [k for k, end_dt in self._seen_lots.items() if end_dt < now_dt]
        for key in expired:
            self._seen_lots.pop(key, None)

    def scan_once(self) -> list[DealAlert]:
        """Выполняет один проход сканирования активных лотов (дедуплицируя запросы по item_id)."""
        if not self._started:
            self.load_initial_state()

        with self._lock:
            if self._state != MonitorState.RUNNING:
                return []

        now = self._time()
        if self._check_patch_etag(now):
            return []

        self._ensure_fresh_baselines()

        with self._lock:
            if self._state != MonitorState.RUNNING:
                return []
            due_rules: list[WatchRule] = []
            for rule in self._rules:
                if not rule.enabled:
                    continue
                last_at = self._last_rule_scan.get(rule.rule_id, 0.0)
                if rule.interval_sec <= 0 or (now - last_at) >= rule.interval_sec:
                    due_rules.append(rule)

        item_groups: dict[str, tuple[Item, list[WatchRule]]] = {}
        for rule in due_rules:
            item = self._resolve_rule_item(rule)
            if item is None:
                continue
            bucket = item_groups.get(item.item_id)
            if bucket is None:
                item_groups[item.item_id] = (item, [rule])
            else:
                bucket[1].append(rule)

        if not item_groups:
            return []

        t0 = time.perf_counter()
        fetched: dict[str, list[AuctionLot]] = {}
        unavailable_count = 0

        items_list = [item for item, _ in item_groups.values()]
        workers = max(1, min(self.bot_config.scan_workers, len(items_list)))

        if workers == 1:
            for item in items_list:
                try:
                    _, lots = self._fetch_lots_for_item(item)
                    fetched[item.item_id] = lots
                except ServerUnavailableError:
                    unavailable_count += 1
                except (StalcraftAPIError, requests.RequestException) as exc:
                    logger.warning("Ошибка при опросе лотов %s: %s", item.name, exc)
                    unavailable_count += 1
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                future_map = {
                    pool.submit(self._fetch_lots_for_item, item): item for item in items_list
                }
                for fut in as_completed(future_map):
                    item = future_map[fut]
                    try:
                        _, lots = fut.result()
                        fetched[item.item_id] = lots
                    except ServerUnavailableError:
                        unavailable_count += 1
                    except (StalcraftAPIError, requests.RequestException) as exc:
                        logger.warning("Ошибка при опросе лотов %s: %s", item.name, exc)
                        unavailable_count += 1

        if unavailable_count >= 3 or (
            unavailable_count == len(items_list)
            and not self.client.check_server_health(self._probe_item_id())
        ):
            self._enter_maintenance(
                "Серверы STALCRAFT API недоступны (техработы / 503). Мониторинг приостановлен.",
                {"failed_items": unavailable_count, "total_items": len(items_list)},
            )
            return []

        now_after = self._time()
        now_dt = datetime.now(timezone.utc)
        new_alerts: list[DealAlert] = []

        bid_snipe_enabled = self.bot_config.bid_snipe_enabled
        bid_snipe_max_sec = self.bot_config.bid_snipe_minutes * 60.0

        with self._lock:
            self._prune_seen_lots_locked(now_dt)
            for item_id, (item, rules_for_item) in item_groups.items():
                lots = fetched.get(item_id)
                if lots is None:
                    continue
                for rule in rules_for_item:
                    self._last_rule_scan[rule.rule_id] = now_after

                    for lot in lots:
                        if not rule.matches_quality(lot.quality):
                            continue
                        if not rule.matches_upgrade(lot.upgrade_level):
                            continue

                        baseline_rec = self._baselines.get(rule.bucket_key(lot.quality, lot.upgrade_level))
                        if baseline_rec is None and not rule.is_multi_bucket:
                            baseline_rec = self._baselines.get(rule.rule_id)

                        baseline_price = baseline_rec.price if baseline_rec else None
                        trigger_price = rule.compute_trigger_price(baseline_price)
                        if trigger_price is None or trigger_price <= 0:
                            continue

                        alert_type: str | None = None
                        effective_price = 0
                        remaining_sec: int | None = None

                        if lot.unit_buyout > 0:
                            alert_type = "buyout"
                            effective_price = lot.unit_buyout
                        elif bid_snipe_enabled and lot.buyout_price == 0 and lot.unit_bid > 0:
                            rem = (lot.end_time.astimezone(timezone.utc) - now_dt).total_seconds()
                            if 0 < rem <= bid_snipe_max_sec:
                                alert_type = "bid"
                                effective_price = lot.unit_bid
                                remaining_sec = max(1, int(rem))

                        if alert_type is None or effective_price <= 0 or effective_price > trigger_price:
                            continue

                        if baseline_price and baseline_price > 0:
                            savings = baseline_price - effective_price
                            discount_pct = ((baseline_price - effective_price) / baseline_price) * 100.0
                        else:
                            savings = trigger_price - effective_price
                            discount_pct = 0.0

                        if savings < rule.min_profit:
                            continue

                        lot_key = self._lot_key(alert_type, rule.rule_id, item_id, lot, effective_price)
                        if lot_key in self._seen_lots:
                            continue
                        self._seen_lots[lot_key] = lot.end_time

                        effective_tier = upgrade_tier(lot.upgrade_level) if rule.use_upgrade_tiers else None
                        alert_id = uuid.uuid4().hex[:10]
                        lot_savings = lot.lot_savings(baseline_price or trigger_price, alert_type)
                        self.history_store.add(
                            AlertLogEntry(
                                alert_id=alert_id,
                                created_at=now_after,
                                alert_type=alert_type,
                                rule_id=rule.rule_id,
                                item_id=item.item_id,
                                item_name=item.name,
                                quality=lot.quality,
                                upgrade_level=lot.upgrade_level,
                                amount=lot.amount,
                                price=effective_price,
                                baseline_price=baseline_price,
                                trigger_price=trigger_price,
                                savings=savings,
                                lot_savings=lot_savings,
                                discount_pct=discount_pct,
                                end_time_iso=lot.end_time.isoformat(),
                                remaining_seconds=remaining_sec,
                            )
                        )
                        new_alerts.append(
                            DealAlert(
                                rule=rule,
                                item=item,
                                lot=lot,
                                baseline_price=baseline_price,
                                trigger_price=trigger_price,
                                savings=savings,
                                discount_pct=discount_pct,
                                alert_type=alert_type,
                                remaining_seconds=remaining_sec,
                                alert_id=alert_id,
                                effective_tier=effective_tier,
                            )
                        )

            self._last_cycle_sec = round(time.perf_counter() - t0, 3)
            self._last_cycle_items = len(fetched)
            self._last_scan_at = now_after
            self._alerts_sent += len(new_alerts)

        if self.on_deal:
            for alert in new_alerts:
                try:
                    self.on_deal(alert)
                except Exception as exc:
                    logger.warning("Ошибка в обработчике сделки: %s", exc)

        return new_alerts

    def check_maintenance_once(self) -> bool:
        """Проверяет восстановление серверов в режиме MAINTENANCE.

        При включении: обновляет каталог и опорные цены, переводит статус в
        AWAITING_MANUAL_RESUME и уведомляет пользователя (без автозапуска сканера).
        """
        with self._lock:
            if self._state != MonitorState.MAINTENANCE:
                return False

        if not self.client.check_server_health(self._probe_item_id()):
            return False

        try:
            new_catalog = self._reload_catalog_fn()
            with self._lock:
                self.catalog = new_catalog
        except Exception as exc:
            logger.warning("Не удалось обновить каталог после техработ: %s", exc)

        etag = self.client.check_listing_etag(self.app_config.lang)
        updated, total = self.refresh_all_baselines()

        reason = (
            "Серверы STALCRAFT снова онлайн! База предметов и суточные опорные цены обновлены. "
            "Запустите мониторинг вручную командой /monitor_resume."
        )
        with self._lock:
            if etag:
                self._last_listing_etag = etag
            self._state = MonitorState.AWAITING_MANUAL_RESUME
            self._pause_reason = reason
            self._persist_state_locked()
            state = self._state

        if self.on_status_change:
            self.on_status_change(
                state,
                reason,
                {"updated_baselines": updated, "total_rules": total},
            )
        return True

    def resume(self) -> tuple[bool, str]:
        """Вручную запускает/возобновляет мониторинг после проверки состояния серверов."""
        with self._lock:
            cur_state = self._state

        if cur_state == MonitorState.RUNNING:
            return True, "Мониторинг уже работает."

        if cur_state == MonitorState.MAINTENANCE:
            if not self.client.check_server_health(self._probe_item_id()):
                return False, "Серверы STALCRAFT всё ещё на техработах / недоступны."
            updated, total = self.refresh_all_baselines()
            msg = f"Серверы онлайн, цены обновлены ({updated}/{total}). Мониторинг запущен."
        else:
            msg = "Мониторинг запущен и сканирует рынок."

        with self._lock:
            self._state = MonitorState.RUNNING
            self._pause_reason = ""
            self._persist_state_locked()
        self._wake_event.set()
        return True, msg

    def pause(self) -> str:
        """Ставит мониторинг на ручную паузу."""
        with self._lock:
            self._state = MonitorState.PAUSED_MANUAL
            self._pause_reason = "Остановлен вручную пользователем."
            self._persist_state_locked()
        self._wake_event.set()
        return "Мониторинг поставлен на паузу. Для запуска используйте /monitor_resume."

    def status_snapshot(self) -> dict[str, Any]:
        with self._lock:
            enabled_rules = [r for r in self._rules if r.enabled]
            unique_items = {r.item_id or r.item_name for r in enabled_rules}
            now = self._time()
            ages: list[float] = []
            ready_count = 0
            for r in enabled_rules:
                recs = self._rule_baselines_locked(r)
                if recs:
                    ready_count += 1
                    ages.extend(now - rec.updated_at for rec in recs.values())
            return {
                "state": self._state.value,
                "pause_reason": self._pause_reason,
                "total_rules": len(self._rules),
                "enabled_rules": len(enabled_rules),
                "unique_items": len(unique_items),
                "baselines_ready": ready_count,
                "max_baseline_age_hours": round(max(ages) / 3600.0, 2) if ages else None,
                "last_cycle_sec": self._last_cycle_sec,
                "last_cycle_items": self._last_cycle_items,
                "last_scan_at": self._last_scan_at,
                "alerts_sent": self._alerts_sent,
                "rate_limit": self.client.rate_limit_snapshot(),
            }

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.clear()
            with self._lock:
                state = self._state

            if state == MonitorState.RUNNING:
                t0 = time.perf_counter()
                try:
                    self.scan_once()
                except Exception as exc:
                    logger.exception("Неожиданная ошибка цикла мониторинга: %s", exc)
                elapsed = time.perf_counter() - t0
                wait_for = max(0.5, self.bot_config.scan_interval_sec - elapsed)
            elif state == MonitorState.MAINTENANCE:
                try:
                    self.check_maintenance_once()
                except Exception as exc:
                    logger.exception("Ошибка проверки восстановления серверов: %s", exc)
                wait_for = self.bot_config.maintenance_check_sec
            else:
                wait_for = 30.0

            self._wake_event.wait(timeout=wait_for)
            if self._stop_event.is_set():
                break
