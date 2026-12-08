"""Telegram-бот для анализа аукциона STALCRAFT и управления фоновым мониторингом."""
from __future__ import annotations

import html
import logging
import re
import signal
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

from .api import StalcraftAPIError, StalcraftClient
from .catalog import ItemCatalog
from .config import AppConfig, BotConfig
from .dashboard import DashboardServer
from .exporter import export_history_csv, export_lots_csv
from .formatter import format_price
from .models import (
    AuctionLot,
    HistoryQuery,
    HistoryResult,
    Item,
    parse_quality_range_token,
    parse_quality_token,
    quality_name,
    upgrade_tier,
)
from .monitor import CatalogReloadFn, DealAlert, MarketMonitor, MonitorState
from .notifier import AlertDispatcher
from .queries import LotsQuery, parse_interactive_query, parse_lots_query, split_tokens
from .session import LotsResult
from .telegram_api import TelegramAPIError, TelegramClient
from .watchlist import WatchRule

logger = logging.getLogger(__name__)

_DISCOUNT_RE = re.compile(r"^-?(\d+(?:[.,]\d+)?)%$")
_UPGRADE_RE = re.compile(r"^\+(\d{1,2})$")

_STATE_LABELS: dict[str, str] = {
    MonitorState.RUNNING.value: "🟢 Работает",
    MonitorState.MAINTENANCE.value: "🟡 Техработы / обновление (на паузе)",
    MonitorState.AWAITING_MANUAL_RESUME.value: "🟠 Готов после обновления — ждёт /monitor_resume",
    MonitorState.PAUSED_MANUAL.value: "⏸ Остановлен вручную",
}

_BOT_COMMANDS: list[dict[str, str]] = [
    {"command": "start", "description": "Справка и примеры команд"},
    {"command": "history", "description": "История продаж: /history 50 Осколок 3 +15"},
    {"command": "lots", "description": "Активные лоты: /lots Осколок 3 +15"},
    {"command": "csv", "description": "Скачать последний результат в CSV"},
    {"command": "status", "description": "Статус мониторинга и лимиты API"},
    {"command": "profit", "description": "Статистика сделок и профита за день"},
    {"command": "watch_list", "description": "Список отслеживаемых предметов"},
    {"command": "watch_info", "description": "Пороги по качествам и тирам: /watch_info 1"},
    {"command": "watch_add", "description": "Добавить: /watch_add Осколок 2+"},
    {"command": "watch_del", "description": "Удалить правило по номеру или ID"},
    {"command": "watch_reload", "description": "Перечитать watchlist.json с диска"},
    {"command": "refresh_prices", "description": "Обновить опорные цены вручную"},
    {"command": "monitor_resume", "description": "Запустить/возобновить мониторинг"},
    {"command": "monitor_pause", "description": "Поставить мониторинг на паузу"},
    {"command": "reload", "description": "Обновить каталог предметов"},
]


def _filter_label(quality: int | None, upgrade_level: int | None) -> str:
    parts: list[str] = []
    if quality is not None:
        parts.append(quality_name(quality))
    if upgrade_level is not None:
        parts.append(f"+{upgrade_level}")
    return f" ({', '.join(parts)})" if parts else ""


def _parse_watch_add_args(
    raw_args: str,
) -> tuple[str, int | None, int | None, int | None, int | None, float, int | None, int]:
    """Разбирает: <название> [качество|2+] [+заточка] [скидка%] [max:<цена>] [min:<профит>]."""
    tokens = split_tokens(raw_args)
    if not tokens:
        raise ValueError(
            "Формат: /watch_add &lt;название&gt; [качество|2+] [+заточка] [скидка%] [max:цена] [min:профит]"
        )

    discount = 15.0
    max_price: int | None = None
    min_profit = 0
    upgrade_level: int | None = None
    has_discount_flag = False
    remaining: list[str] = []

    for tok in tokens:
        low = tok.lower()
        disc_match = _DISCOUNT_RE.match(tok)
        if disc_match:
            val = float(disc_match.group(1).replace(",", "."))
            if not 0 < val <= 95:
                raise ValueError("Скидка должна быть от 1% до 95%.")
            discount = val
            has_discount_flag = True
            continue

        if low.startswith(("max:", "max=")):
            raw_val = tok[4:].replace(" ", "").replace("_", "")
            if not raw_val.isdigit() or int(raw_val) <= 0:
                raise ValueError("Параметр max: должен быть положительным числом.")
            max_price = int(raw_val)
            continue

        if low.startswith(("min:", "min=")):
            raw_val = tok[4:].replace(" ", "").replace("_", "")
            if not raw_val.isdigit():
                raise ValueError("Параметр min: должен быть неотрицательным числом.")
            min_profit = int(raw_val)
            continue

        up_match = _UPGRADE_RE.match(tok)
        if up_match:
            lvl = int(up_match.group(1))
            if not 0 <= lvl <= 15:
                raise ValueError("Заточка должна быть от +0 до +15.")
            upgrade_level = lvl
            continue

        remaining.append(tok)

    if not remaining:
        raise ValueError("Укажите название предмета.")

    quality: int | None = None
    min_quality: int | None = None
    max_quality: int | None = None
    if len(remaining) >= 2:
        last = remaining[-1]
        q_range = parse_quality_range_token(last)
        if q_range is not None:
            min_quality, max_quality = q_range
            remaining.pop()
        else:
            parsed_q = parse_quality_token(last)
            if parsed_q is not None:
                quality = parsed_q
                remaining.pop()
            elif last.isdigit():
                raise ValueError("Качество должно быть от 0 до 5, диапазоном (напр. '2+') или словом ('редкий').")

    if max_price is not None and not has_discount_flag:
        discount = 0.0

    item_query = " ".join(remaining).strip()
    if not item_query:
        raise ValueError("Укажите название предмета.")
    return item_query, quality, min_quality, max_quality, upgrade_level, discount, max_price, min_profit


class StalcraftTelegramBot:
    """Telegram-бот с полным функционалом CLI + автоматическим мониторингом рынка."""

    def __init__(
        self,
        app_config: AppConfig,
        bot_config: BotConfig,
        client: StalcraftClient | None = None,
        telegram: TelegramClient | None = None,
        catalog: ItemCatalog | None = None,
        monitor: MarketMonitor | None = None,
    ) -> None:
        self.app_config = app_config
        self.bot_config = bot_config
        self._owns_client = client is None
        self.client = client or StalcraftClient(app_config, max_rpm=bot_config.max_rpm)
        self._owns_telegram = telegram is None
        self.telegram = telegram or TelegramClient(bot_config.telegram_token)

        self._catalog_lock = threading.Lock()
        self.catalog = catalog or ItemCatalog.load(
            app_config,
            session=self.client.session,
            categories=None,
        )

        self.dispatcher = AlertDispatcher(
            telegram=self.telegram,
            chat_id=bot_config.notify_chat_id,
            windows_enabled=bot_config.windows_notifications,
        )

        reload_fn: CatalogReloadFn = self._reload_full_catalog
        self.monitor = monitor or MarketMonitor(
            app_config=app_config,
            bot_config=bot_config,
            client=self.client,
            catalog=self.catalog,
            on_deal=self._on_deal_found,
            on_status_change=self._on_monitor_status_change,
            reload_catalog_fn=reload_fn,
        )

        self._last_results: dict[int, HistoryResult | LotsResult] = {}
        self._stop_event = threading.Event()
        self._update_offset: int | None = None
        self.dashboard: DashboardServer | None = None

    def _reload_full_catalog(self) -> ItemCatalog:
        fresh = ItemCatalog.load(
            self.app_config,
            session=self.client.session,
            categories=None,
            force_refresh=True,
        )
        with self._catalog_lock:
            self.catalog = fresh
        return fresh

    def _current_catalog(self) -> ItemCatalog:
        with self._catalog_lock:
            return self.catalog

    def _resolve_item(self, query: str) -> tuple[Item | None, str | None]:
        item, suggestions = self._current_catalog().find(query)
        if item is not None:
            return item, None
        escaped_q = html.escape(query)
        if suggestions:
            names = ", ".join(html.escape(s.name) for s in suggestions)
            return None, f"Предмет «<b>{escaped_q}</b>» не найден.\nВозможно: {names}"
        return None, f"Предмет «<b>{escaped_q}</b>» не найден."

    def _is_authorized(self, chat_id: int) -> bool:
        allowed = self.bot_config.allowed_chat_ids
        if not allowed:
            logger.warning(
                "Отклонён запрос от chat_id=%s (TELEGRAM_CHAT_ID / TELEGRAM_ALLOWED_CHAT_IDS не заданы).",
                chat_id,
            )
            return False
        if chat_id not in allowed:
            logger.warning("Отклонён запрос от неразрешённого chat_id=%s.", chat_id)
            return False
        return True

    def _on_deal_found(self, alert: DealAlert) -> None:
        item_name = html.escape(alert.item.name)
        q_str = quality_name(alert.lot.quality)
        if alert.effective_tier is not None and alert.effective_tier != alert.lot.upgrade_level:
            flt = f"{q_str} +{alert.lot.upgrade_level} → тир +{alert.effective_tier}"
        else:
            flt = f"{q_str} +{alert.lot.upgrade_level}"
        amt_part = f" ×{alert.lot.amount}" if alert.lot.amount > 1 else ""
        baseline_str = format_price(alert.baseline_price) if alert.baseline_price else "—"
        trigger_str = format_price(alert.trigger_price)
        savings_str = f"{format_price(alert.lot_savings)} за лот"
        if alert.lot.amount > 1:
            savings_str += f" ({format_price(alert.savings)} за шт.)"
        disc_part = f" (-{alert.discount_pct:.1f}%)" if alert.discount_pct > 0 else ""

        if alert.alert_type == "bid":
            price_str = format_price(alert.lot.unit_bid)
            rem_min = max(1, round((alert.remaining_seconds or 60) / 60))
            tg_html = (
                f"⏰ <b>Ставка перед концом торгов: {item_name}</b> [{html.escape(flt)}]{amt_part}\n"
                f"🏷 Текущая ставка (без выкупа): <b>{price_str}</b>{disc_part}\n"
                f"⏱ Осталось: <b>~{rem_min} мин</b> (до {alert.lot.end_time:%H:%M})\n"
                f"📊 Медиана (24ч): {baseline_str} | Порог: {trigger_str}\n"
                f"💸 Потенц. выгода: <b>{savings_str}</b>\n"
                f"🆔 Правило: <code>{html.escape(alert.rule.rule_id)}</code>"
            )
            toast_title = f"STALCRAFT Ставка (~{rem_min}м): {alert.item.name}"
            toast_body = f"Ставка {price_str}{disc_part} | Выгода {savings_str}"
        else:
            buyout_str = format_price(alert.lot.unit_buyout)
            tg_html = (
                f"🔥 <b>Выгодная сделка: {item_name}</b> [{html.escape(flt)}]{amt_part}\n"
                f"💰 Выкуп: <b>{buyout_str}</b>{disc_part}\n"
                f"📊 Медиана (24ч): {baseline_str} | Порог: {trigger_str}\n"
                f"💸 Выгода: <b>{savings_str}</b>\n"
                f"⏳ До: {alert.lot.end_time:%d.%m.%Y %H:%M}\n"
                f"🆔 Правило: <code>{html.escape(alert.rule.rule_id)}</code>"
            )
            toast_title = f"STALCRAFT: {alert.item.name} ({flt})"
            toast_body = f"Выкуп {buyout_str}{disc_part} | Выгода {savings_str}"

        self.dispatcher.notify(toast_title, tg_html, toast_body)

    def _on_monitor_status_change(
        self,
        state: MonitorState,
        reason: str,
        details: dict[str, Any],
    ) -> None:
        escaped_reason = html.escape(reason)
        if state == MonitorState.MAINTENANCE:
            tg_html = (
                "🛠 <b>Мониторинг приостановлен</b>\n"
                f"{escaped_reason}\n\n"
                "Бот автоматически проверит включение серверов, обновит опорные цены и сообщит."
            )
            self.dispatcher.notify("STALCRAFT: Мониторинг на паузе", tg_html, reason)
            return

        if state == MonitorState.AWAITING_MANUAL_RESUME:
            upd = details.get("updated_baselines", 0)
            tot = details.get("total_rules", 0)
            tg_html = (
                "✅ <b>Серверы STALCRAFT снова онлайн!</b>\n"
                f"База предметов и опорные цены обновлены (<b>{upd}/{tot}</b>).\n\n"
                "Нажмите кнопку ниже или отправьте /monitor_resume, чтобы запустить сканирование."
            )
            markup = {
                "inline_keyboard": [
                    [{"text": "▶️ Запустить мониторинг", "callback_data": "monitor:resume"}]
                ]
            }
            self.dispatcher.notify(
                "STALCRAFT: Серверы онлайн",
                tg_html,
                f"Цены обновлены ({upd}/{tot}). Нажмите /monitor_resume в Telegram.",
                reply_markup=markup,
            )

    def _format_history_html(self, result: HistoryResult) -> str:
        label = _filter_label(result.quality, result.upgrade_level)
        name = html.escape(result.item.name)
        if not result.records:
            suffix = (
                f" (просмотрено записей: {result.scanned_records})"
                if result.scanned_records
                else ""
            )
            return f"Продаж «<b>{name}</b>»{html.escape(label)} не найдено{suffix}."

        lines = [
            f"📈 <b>{name}</b>{html.escape(label)} — найдено: <b>{len(result.records)}</b> "
            f"(запрошено {result.requested_count})"
        ]
        if result.hit_page_limit:
            lines.append(
                f"<i>Примечание: достигнут лимит страниц (просмотрено {result.scanned_records}).</i>"
            )

        shown = result.records[:15]
        table_lines = [f"{'#':>2}  {'Кач.':<6} {'Зат.':<4} {'Цена':>12}  Время"]
        table_lines.append("-" * 42)
        for idx, rec in enumerate(shown, 1):
            q_short = quality_name(rec.quality)[:6]
            price_s = format_price(rec.unit_price)
            table_lines.append(
                f"{idx:>2}  {q_short:<6} +{rec.upgrade_level:<3} {price_s:>12}  {rec.time:%d.%m %H:%M}"
            )
        if len(result.records) > len(shown):
            table_lines.append(f"... и ещё {len(result.records) - len(shown)} (см. /csv)")

        lines.append("<pre>" + html.escape("\n".join(table_lines)) + "</pre>")

        stats = result.stats
        if stats:
            lines.append(
                f"📊 <b>Статистика ({stats.count} шт.):</b>\n"
                f"• Медиана: <b>{format_price(stats.median_price)}</b>\n"
                f"• Средняя: {format_price(stats.avg_price)}\n"
                f"• Мин / Макс: {format_price(stats.min_price)} / {format_price(stats.max_price)}"
            )
        return "\n".join(lines)

    def _format_lots_html(
        self,
        item: Item,
        lots: list[AuctionLot],
        quality: int | None,
        upgrade_level: int | None,
    ) -> str:
        label = _filter_label(quality, upgrade_level)
        name = html.escape(item.name)
        if not lots:
            return f"Активных лотов «<b>{name}</b>»{html.escape(label)} сейчас нет."

        lines = [f"🛒 <b>Активные лоты — {name}</b>{html.escape(label)}: <b>{len(lots)}</b>"]
        shown = lots[:20]
        table_lines = [f"{'#':>2}  {'Кач.':<6} {'Зат.':<4} {'Выкуп':>12}  До"]
        table_lines.append("-" * 40)
        for idx, lot in enumerate(shown, 1):
            q_short = quality_name(lot.quality)[:6]
            buyout_s = format_price(lot.unit_buyout) if lot.unit_buyout > 0 else "—"
            table_lines.append(
                f"{idx:>2}  {q_short:<6} +{lot.upgrade_level:<3} {buyout_s:>12}  {lot.end_time:%d.%m %H:%M}"
            )
        if len(lots) > len(shown):
            table_lines.append(f"... и ещё {len(lots) - len(shown)} (см. /csv)")

        lines.append("<pre>" + html.escape("\n".join(table_lines)) + "</pre>")

        buyouts = [lot.unit_buyout for lot in lots if lot.unit_buyout > 0]
        if buyouts:
            lines.append(
                f"Выкуп: мин <b>{format_price(min(buyouts))}</b> | "
                f"макс {format_price(max(buyouts))} (с выкупом: {len(buyouts)})"
            )
        return "\n".join(lines)

    def _send_csv_for_chat(self, chat_id: int, custom_path: Path | None = None) -> None:
        last = self._last_results.get(chat_id)
        if isinstance(last, HistoryResult) and last.records:
            saved = export_history_csv(last, path=custom_path, export_dir=self.app_config.export_dir)
            self.telegram.send_document(chat_id, saved, caption=f"История продаж: {last.item.name}")
            return
        if isinstance(last, LotsResult) and last.lots:
            saved = export_lots_csv(
                last.item,
                last.lots,
                last.query.quality,
                last.query.upgrade_level,
                path=custom_path,
                export_dir=self.app_config.export_dir,
            )
            self.telegram.send_document(chat_id, saved, caption=f"Активные лоты: {last.item.name}")
            return
        self.telegram.send_message(chat_id, "Нет данных для экспорта — сначала выполните запрос.")

    def _handle_history_command(self, chat_id: int, query_text: str) -> None:
        try:
            query = parse_interactive_query(query_text, max_count=self.app_config.max_count)
        except ValueError as exc:
            self.telegram.send_message(chat_id, html.escape(str(exc)))
            return

        item, err = self._resolve_item(query.item_query)
        if err or item is None:
            self.telegram.send_message(chat_id, err or "Предмет не найден.")
            return

        result = self.client.fetch_history(
            item=item,
            count=query.count,
            quality=query.quality,
            upgrade_level=query.upgrade_level,
        )
        self._last_results[chat_id] = result
        markup = (
            {"inline_keyboard": [[{"text": "📥 Скачать CSV", "callback_data": "export:last"}]]}
            if result.records
            else None
        )
        self.telegram.send_message(chat_id, self._format_history_html(result), reply_markup=markup)
        if query.export_csv and result.records:
            self._send_csv_for_chat(chat_id, query.csv_path)

    def _handle_lots_command(self, chat_id: int, query_text: str) -> None:
        try:
            query = parse_lots_query(query_text)
        except ValueError as exc:
            self.telegram.send_message(chat_id, html.escape(str(exc)))
            return

        item, err = self._resolve_item(query.item_query)
        if err or item is None:
            self.telegram.send_message(chat_id, err or "Предмет не найден.")
            return

        lots = self.client.fetch_lots(
            item=item,
            quality=query.quality,
            upgrade_level=query.upgrade_level,
        )
        self._last_results[chat_id] = LotsResult(item, lots, query)
        markup = (
            {"inline_keyboard": [[{"text": "📥 Скачать CSV", "callback_data": "export:last"}]]}
            if lots
            else None
        )
        self.telegram.send_message(
            chat_id,
            self._format_lots_html(item, lots, query.quality, query.upgrade_level),
            reply_markup=markup,
        )
        if query.export_csv and lots:
            self._send_csv_for_chat(chat_id, query.csv_path)

    def _handle_status_command(self, chat_id: int) -> None:
        snap = self.monitor.status_snapshot()
        state_label = _STATE_LABELS.get(snap["state"], snap["state"])
        rl = snap["rate_limit"]
        rl_str = (
            f"{rl['remaining']}/{rl['limit']}"
            if rl.get("remaining") is not None and rl.get("limit") is not None
            else "—"
        )
        age_str = (
            f"{snap['max_baseline_age_hours']} ч"
            if snap["max_baseline_age_hours"] is not None
            else "—"
        )
        last_scan = (
            datetime.fromtimestamp(snap["last_scan_at"]).strftime("%H:%M:%S")
            if snap["last_scan_at"]
            else "—"
        )

        lines = [
            "📡 <b>Статус мониторинга</b>",
            f"• Состояние: {state_label}",
        ]
        if snap["pause_reason"]:
            lines.append(f"• Причина: {html.escape(snap['pause_reason'])}")
        lines.extend([
            f"• Правил: <b>{snap['enabled_rules']}</b> активных / {snap['total_rules']} всего "
            f"(уникальных предметов: {snap['unique_items']})",
            f"• Опорные цены: {snap['baselines_ready']}/{snap['enabled_rules']} (макс. возраст: {age_str})",
            f"• Последний проход: {last_scan} ({snap['last_cycle_sec']} сек., {snap['last_cycle_items']} предм.)",
            f"• Лимит API: {rl_str} (ограничение {rl.get('max_rpm') or '—'} req/min)",
            f"• Отправлено уведомлений: <b>{snap['alerts_sent']}</b>",
        ])

        if snap["state"] == MonitorState.RUNNING.value:
            btn = {"text": "⏸ Поставить на паузу", "callback_data": "monitor:pause"}
        else:
            btn = {"text": "▶️ Запустить мониторинг", "callback_data": "monitor:resume"}

        self.telegram.send_message(
            chat_id,
            "\n".join(lines),
            reply_markup={"inline_keyboard": [[btn]]},
        )

    def _handle_profit_command(self, chat_id: int) -> None:
        stats = self.monitor.history_store.daily_stats()
        lines = [
            f"💼 <b>Статистика за сегодня ({stats['date']}):</b>",
            f"• Найдено сделок: <b>{stats['today_total']}</b> "
            f"(выкуп: {stats['today_buyout']} | ставки &lt;10м: {stats['today_bid']})",
            f"• Потенц. профит: <b>{format_price(stats['today_potential_profit'])} ₽</b> "
            f"(ср. скидка: {stats['today_avg_discount_pct']}%)",
            f"• Реальный профит (отмечено в дашборде): "
            f"<b>{format_price(stats['today_realized_profit'])} ₽</b> ({stats['today_bought_count']} шт.)",
        ]
        best = stats.get("today_best_deal")
        if best:
            lines.append(
                f"• Лучшая находка: <b>{html.escape(best['item_name'])}</b> "
                f"({html.escape(best['quality_name'])} +{best['upgrade_level']}) — "
                f"+{format_price(best['lot_savings'])} ₽"
            )
        if self.dashboard is not None:
            lines.append(f"\n🌐 Веб-дашборд (на ПК): <code>{self.dashboard.url}</code>")
        self.telegram.send_message(chat_id, "\n".join(lines))

    def _format_buckets_table(self, rule: WatchRule, buckets: list[tuple[int, int, Any]]) -> str:
        table_lines = [f"{'Качество':<10} {'Тир':<4} {'Медиана':>11} {'Порог':>11} {'Шт':>3}"]
        table_lines.append("-" * 44)
        for q_code, tier, rec in buckets:
            q_short = quality_name(q_code)[:10]
            trig = rule.compute_trigger_price(rec.price)
            trig_s = format_price(trig) if trig else "—"
            med_s = format_price(rec.price)
            table_lines.append(
                f"{q_short:<10} +{tier:<3} {med_s:>11} {trig_s:>11} {rec.sample_count:>3}"
            )
        return "<pre>" + html.escape("\n".join(table_lines)) + "</pre>"

    def _find_rule_by_identifier(self, identifier: str) -> tuple[WatchRule | None, Any]:
        ident = identifier.strip()
        pairs = self.monitor.list_rules()
        if ident.isdigit():
            idx = int(ident) - 1
            if 0 <= idx < len(pairs):
                return pairs[idx]
        for rule, baseline in pairs:
            if rule.rule_id == ident:
                return rule, baseline
        return None, None

    def _handle_watch_list(self, chat_id: int) -> None:
        pairs = self.monitor.list_rules()
        if not pairs:
            self.telegram.send_message(
                chat_id,
                "Список отслеживания пуст.\nДобавьте предмет: <code>/watch_add Осколок 2+</code>",
            )
            return

        lines = [f"📋 <b>Отслеживаемые предметы ({len(pairs)}):</b>\n"]
        for idx, (rule, baseline) in enumerate(pairs, 1):
            icon = "✅" if rule.enabled else "⏸"
            flt = rule.filter_description()
            flt_str = f" ({flt})" if flt else ""
            if rule.is_multi_bucket:
                buckets = self.monitor.rule_bucket_baselines(rule)
                triggers = [
                    trig
                    for _, _, rec in buckets
                    if (trig := rule.compute_trigger_price(rec.price)) is not None
                ]
                if triggers:
                    trig_s = (
                        format_price(triggers[0])
                        if min(triggers) == max(triggers)
                        else f"{format_price(min(triggers))} – {format_price(max(triggers))}"
                    )
                else:
                    trig_s = "—"
                lines.append(
                    f"{idx}. {icon} <b>{html.escape(rule.item_name)}</b>{html.escape(flt_str)} "
                    f"[<code>{html.escape(rule.rule_id)}</code>]\n"
                    f"   Тиров: {len(buckets)} | Скидка: {rule.discount_percent:g}% | "
                    f"Пороги: <b>{trig_s}</b> (детали: /watch_info {idx})"
                )
            else:
                base_price = baseline.price if baseline else None
                trigger = rule.compute_trigger_price(base_price)
                base_s = format_price(base_price) if base_price else "—"
                trig_s = format_price(trigger) if trigger else "—"
                lines.append(
                    f"{idx}. {icon} <b>{html.escape(rule.item_name)}</b>{html.escape(flt_str)} "
                    f"[<code>{html.escape(rule.rule_id)}</code>]\n"
                    f"   Медиана: {base_s} | Скидка: {rule.discount_percent:g}% | Порог: <b>{trig_s}</b>"
                )
        self.telegram.send_message(chat_id, "\n".join(lines))

    def _handle_watch_info(self, chat_id: int, raw_args: str) -> None:
        ident = raw_args.strip()
        if not ident:
            self.telegram.send_message(chat_id, "Укажите номер правила из /watch_list или ID.")
            return
        rule, baseline = self._find_rule_by_identifier(ident)
        if rule is None:
            self.telegram.send_message(chat_id, f"Правило «{html.escape(ident)}» не найдено.")
            return

        flt = rule.filter_description() or "Без фильтров"
        header = (
            f"🔎 <b>{html.escape(rule.item_name)}</b> ({html.escape(flt)})\n"
            f"🆔 <code>{html.escape(rule.rule_id)}</code> | Скидка: {rule.discount_percent:g}%"
        )
        buckets = self.monitor.rule_bucket_baselines(rule)
        if buckets:
            self.telegram.send_message(chat_id, header + "\n" + self._format_buckets_table(rule, buckets))
            return
        base_price = baseline.price if baseline else None
        trig = rule.compute_trigger_price(base_price)
        self.telegram.send_message(
            chat_id,
            header + f"\n• Медиана: {format_price(base_price) if base_price else '—'}\n"
            f"• Порог: <b>{format_price(trig) if trig else '—'}</b>",
        )

    def _handle_watch_add(self, chat_id: int, raw_args: str) -> None:
        try:
            item_query, quality, min_q, max_q, upgrade_level, discount, max_price, min_profit = (
                _parse_watch_add_args(raw_args)
            )
        except ValueError as exc:
            self.telegram.send_message(chat_id, str(exc))
            return

        item, err = self._resolve_item(item_query)
        if err or item is None:
            self.telegram.send_message(chat_id, err or "Предмет не найден.")
            return

        use_tiers = min_q is not None or max_q is not None or item.category == "artefact"
        if use_tiers and upgrade_level is not None:
            upgrade_level = upgrade_tier(upgrade_level)

        rule = WatchRule(
            rule_id=WatchRule.generate_id(item.name),
            item_name=item.name,
            item_id=item.item_id,
            quality=quality,
            upgrade_level=upgrade_level,
            discount_percent=discount,
            max_price=max_price,
            min_profit=min_profit,
            min_quality=min_q,
            max_quality=max_q,
            use_upgrade_tiers=use_tiers,
        )
        saved_rule, baseline = self.monitor.add_rule(rule)

        flt = saved_rule.filter_description()
        flt_str = f" ({flt})" if flt else ""
        if saved_rule.is_multi_bucket:
            buckets = self.monitor.rule_bucket_baselines(saved_rule)
            msg = (
                f"✅ Правило добавлено: <b>{html.escape(saved_rule.item_name)}</b>{html.escape(flt_str)}\n"
                f"• ID: <code>{html.escape(saved_rule.rule_id)}</code>\n"
                f"• Скидка: {saved_rule.discount_percent:g}% | Рассчитано тиров: <b>{len(buckets)}</b>\n"
            )
            if buckets:
                msg += self._format_buckets_table(saved_rule, buckets)
            else:
                msg += "Пока нет истории продаж для расчёта медиан."
            self.telegram.send_message(chat_id, msg)
            return

        base_price = baseline.price if baseline else None
        trigger = saved_rule.compute_trigger_price(base_price)
        base_s = format_price(base_price) if base_price else "нет данных (нужна история)"
        trig_s = format_price(trigger) if trigger else "не рассчитан"
        self.telegram.send_message(
            chat_id,
            f"✅ Правило добавлено: <b>{html.escape(saved_rule.item_name)}</b>{html.escape(flt_str)}\n"
            f"• ID: <code>{html.escape(saved_rule.rule_id)}</code>\n"
            f"• Медиана: {base_s}\n"
            f"• Скидка: {saved_rule.discount_percent:g}% | Порог выкупа: <b>{trig_s}</b>",
        )

    def _handle_watch_del(self, chat_id: int, raw_args: str) -> None:
        ident = raw_args.strip()
        if not ident:
            self.telegram.send_message(chat_id, "Укажите номер из /watch_list или ID правила.")
            return
        removed = self.monitor.remove_rule(ident)
        if removed is None:
            self.telegram.send_message(chat_id, f"Правило «{html.escape(ident)}» не найдено.")
            return
        self.telegram.send_message(
            chat_id,
            f"🗑 Удалено правило: <b>{html.escape(removed.item_name)}</b> "
            f"[<code>{html.escape(removed.rule_id)}</code>]",
        )

    def _help_text(self) -> str:
        return (
            "🤖 <b>STALCRAFT Auction Bot &amp; Monitor</b>\n\n"
            "<b>Аукцион и экспорт:</b>\n"
            "• <code>/history 50 Осколок 3 +15</code> (или просто текст без команды) — история продаж и статистика\n"
            "• <code>/lots Осколок 3 +15</code> — текущие активные лоты\n"
            "• <code>/csv</code> — скачать последний результат в CSV (либо добавьте <code>--csv</code> в запрос)\n"
            "• <code>/reload</code> — обновить базу предметов (артефакты, оружие, броня и др.)\n\n"
            "<b>Мониторинг выгодных сделок:</b>\n"
            "Порог min задаёт минимальную выгоду за штуку. В статистике учитывается весь лот.\n"
            "• <code>/status</code> — состояние мониторинга, лимиты API и возраст опорных цен\n"
            "• <code>/profit</code> — дневная статистика сделок и профита (+ ссылка на веб-дашборд)\n"
            "• <code>/watch_list</code> — активные правила и текущие пороги\n"
            "• <code>/watch_info &lt;номер|id&gt;</code> — таблица цен и порогов по тирам (+0/+5/+10/+15)\n"
            "• <code>/watch_add Осколок 2+</code> — от Особого (2) до Легендарного (5) по тирам заточки (или <code>Осколок 3 +15 15%</code>, <code>max:цена</code>, <code>min:профит</code>)\n"
            "• <code>/watch_del &lt;номер|id&gt;</code> — удалить правило\n"
            "• <code>/watch_reload</code> — перечитать watchlist.json\n"
            "• <code>/refresh_prices</code> — обновить опорные цены (обычно обновляются раз в 24ч)\n"
            "• <code>/monitor_pause</code> / <code>/monitor_resume</code> — пауза и ручной запуск после техработ/патчей"
        )

    def handle_update(self, update: dict[str, Any]) -> None:
        if "callback_query" in update:
            self._handle_callback(update["callback_query"])
            return

        message = update.get("message")
        if not message:
            return
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        text = (message.get("text") or "").strip()
        if chat_id is None or not text:
            return

        if not self._is_authorized(int(chat_id)):
            self.telegram.send_message(
                int(chat_id),
                f"Доступ запрещён. Укажите <code>TELEGRAM_CHAT_ID={chat_id}</code> в .env и перезапустите бота.",
            )
            return

        self._dispatch_text(int(chat_id), text)

    def _dispatch_text(self, chat_id: int, text: str) -> None:
        try:
            if not text.startswith("/"):
                self._handle_history_command(chat_id, text)
                return

            parts = text.split(maxsplit=1)
            cmd = parts[0].split("@", 1)[0].lower()
            arg = parts[1].strip() if len(parts) > 1 else ""

            if cmd in ("/start", "/help"):
                self.telegram.send_message(chat_id, self._help_text())
            elif cmd in ("/history", "/h"):
                if not arg:
                    self.telegram.send_message(chat_id, "Пример: <code>/history 50 Осколок 3 +15</code>")
                else:
                    self._handle_history_command(chat_id, arg)
            elif cmd == "/lots":
                if not arg:
                    self.telegram.send_message(chat_id, "Пример: <code>/lots Осколок 3 +15</code>")
                else:
                    self._handle_lots_command(chat_id, arg)
            elif cmd == "/csv":
                self._send_csv_for_chat(chat_id, Path(arg) if arg else None)
            elif cmd == "/reload":
                cat = self._reload_full_catalog()
                self.monitor.catalog = cat
                self.telegram.send_message(chat_id, f"База предметов обновлена. Всего позиций: <b>{len(cat)}</b>.")
            elif cmd == "/status":
                self._handle_status_command(chat_id)
            elif cmd in ("/profit", "/stats"):
                self._handle_profit_command(chat_id)
            elif cmd == "/watch_list":
                self._handle_watch_list(chat_id)
            elif cmd == "/watch_info":
                self._handle_watch_info(chat_id, arg)
            elif cmd == "/watch_add":
                self._handle_watch_add(chat_id, arg)
            elif cmd == "/watch_del":
                self._handle_watch_del(chat_id, arg)
            elif cmd == "/watch_reload":
                count = self.monitor.reload_watchlist()
                self.telegram.send_message(chat_id, f"Конфиг перечитан. Правил в watchlist: <b>{count}</b>.")
            elif cmd == "/refresh_prices":
                updated, total = self.monitor.refresh_all_baselines()
                self.telegram.send_message(
                    chat_id,
                    f"Опорные цены (медиана) обновлены: <b>{updated}/{total}</b>.",
                )
            elif cmd == "/monitor_resume":
                _, msg = self.monitor.resume()
                self.telegram.send_message(chat_id, html.escape(msg))
            elif cmd == "/monitor_pause":
                msg = self.monitor.pause()
                self.telegram.send_message(chat_id, html.escape(msg))
            else:
                self.telegram.send_message(
                    chat_id,
                    f"Неизвестная команда: <code>{html.escape(cmd)}</code>. Отправьте /help.",
                )
        except requests.HTTPError as exc:
            self.telegram.send_message(chat_id, f"Ошибка STALCRAFT API: {html.escape(str(exc))}")
        except (StalcraftAPIError, OSError, TelegramAPIError) as exc:
            self.telegram.send_message(chat_id, f"Ошибка: {html.escape(str(exc))}")

    def _handle_callback(self, callback: dict[str, Any]) -> None:
        callback_id = str(callback.get("id", ""))
        data = str(callback.get("data", ""))
        message = callback.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        if chat_id is None:
            return

        cid = int(chat_id)
        if not self._is_authorized(cid):
            try:
                self.telegram.answer_callback_query(callback_id, "Нет доступа")
            except Exception:
                pass
            return

        try:
            if data == "monitor:resume":
                _, msg = self.monitor.resume()
                self.telegram.answer_callback_query(callback_id, msg)
                self.telegram.send_message(cid, html.escape(msg))
            elif data == "monitor:pause":
                msg = self.monitor.pause()
                self.telegram.answer_callback_query(callback_id, msg)
                self.telegram.send_message(cid, html.escape(msg))
            elif data == "export:last":
                self.telegram.answer_callback_query(callback_id, "Формирую CSV...")
                self._send_csv_for_chat(cid)
            else:
                self.telegram.answer_callback_query(callback_id)
        except Exception as exc:
            logger.warning("Ошибка callback %s: %s", data, exc)
            try:
                self.telegram.answer_callback_query(callback_id, "Ошибка выполнения")
            except Exception:
                pass

    def stop(self) -> None:
        self._stop_event.set()
        if self.dashboard is not None:
            self.dashboard.stop()
            self.dashboard = None
        self.monitor.stop()
        if self._owns_client:
            self.client.close()
        if self._owns_telegram:
            self.telegram.close()

    def run(self) -> int:
        def _signal_handler(*_: Any) -> None:
            self._stop_event.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _signal_handler)
            except (ValueError, OSError):
                pass

        try:
            self.telegram.set_my_commands(_BOT_COMMANDS)
        except Exception as exc:
            logger.warning("Не удалось зарегистрировать меню команд Telegram: %s", exc)

        self.monitor.start()
        if self.bot_config.dashboard_enabled:
            try:
                self.dashboard = DashboardServer(
                    monitor=self.monitor,
                    host=self.bot_config.dashboard_host,
                    port=self.bot_config.dashboard_port,
                )
                self.dashboard.start()
            except OSError as exc:
                logger.warning("Не удалось запустить веб-дашборд: %s", exc)
                self.dashboard = None
        logger.info(
            "Бот запущен (регион=%s, предметов в базе=%s, интервал=%s сек.).",
            self.app_config.region,
            len(self._current_catalog()),
            self.bot_config.scan_interval_sec,
        )

        try:
            while not self._stop_event.is_set():
                try:
                    updates = self.telegram.get_updates(offset=self._update_offset, timeout=30)
                    for upd in updates:
                        upd_id = upd.get("update_id")
                        if upd_id is not None:
                            self._update_offset = int(upd_id) + 1
                        self.handle_update(upd)
                except requests.Timeout:
                    continue
                except (requests.RequestException, TelegramAPIError) as exc:
                    logger.warning("Ошибка Telegram long-polling: %s", exc)
                    self._stop_event.wait(timeout=5.0)
                except Exception as exc:
                    logger.exception("Непредвиденная ошибка в цикле бота: %s", exc)
                    self._stop_event.wait(timeout=3.0)
        finally:
            self.stop()
        return 0
