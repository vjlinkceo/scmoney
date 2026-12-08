"""Юнит-тесты для мониторинга рынка, хранилищ правил, health-проверок и Telegram-бота."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

from stalcraft.api import ServerUnavailableError, StalcraftClient
from stalcraft.bot import StalcraftTelegramBot
from stalcraft.catalog import ItemCatalog
from stalcraft.config import AppConfig, BotConfig
from stalcraft.models import Item
from stalcraft.monitor import DealAlert, MarketMonitor, MonitorState
from stalcraft.watchlist import (
    BaselineRecord,
    MonitorPersistedState,
    MonitorStateStore,
    WatchlistStore,
    WatchRule,
)


def _make_configs(tmp_dir: Path, chat_id: int = 123456) -> tuple[AppConfig, BotConfig]:
    app_cfg = AppConfig(
        region="ru",
        client_id="id",
        client_secret="sec",
        base_dir=tmp_dir,
        export_dir=tmp_dir / "exports",
    )
    bot_cfg = BotConfig(
        telegram_token="123:ABC",
        allowed_chat_ids=(chat_id,),
        notify_chat_id=chat_id,
        windows_notifications=False,
        watchlist_path=tmp_dir / "watchlist.json",
        state_path=tmp_dir / "monitor_state.json",
        alerts_history_path=tmp_dir / "alerts_history.json",
        scan_interval_sec=5.0,
        scan_workers=2,
        baseline_refresh_hours=24.0,
        maintenance_check_sec=60.0,
        patch_check_sec=300.0,
        max_rpm=0,
        bid_snipe_enabled=True,
        bid_snipe_minutes=10.0,
        dashboard_enabled=False,
    )
    return app_cfg, bot_cfg


class TestApiHealthAndMultiCategoryCatalog(unittest.TestCase):
    def test_503_raises_server_unavailable_and_captures_rate_headers(self) -> None:
        session = MagicMock()
        tok = MagicMock(status_code=200)
        tok.json.return_value = {"access_token": "t", "expires_in": 3600}
        session.post.return_value = tok

        resp_503 = MagicMock(
            status_code=503,
            headers={"X-RateLimit-Limit": "400", "X-RateLimit-Remaining": "390", "X-RateLimit-Reset": "9999999999"},
        )
        session.get.return_value = resp_503

        cfg = AppConfig("ru", "id", "sec", Path("."), Path("exports"))
        client = StalcraftClient(cfg, session=session, sleep_fn=lambda _: None)

        with self.assertRaises(ServerUnavailableError):
            client.fetch_history_page("5rwq", 0, 10)

        snap = client.rate_limit_snapshot()
        self.assertEqual(snap["limit"], 400)
        self.assertEqual(snap["remaining"], 390)

    def test_check_server_health(self) -> None:
        session = MagicMock()
        tok = MagicMock(status_code=200)
        tok.json.return_value = {"access_token": "t", "expires_in": 3600}
        session.post.return_value = tok

        reg_ok = MagicMock(status_code=200, headers={})
        reg_ok.json.return_value = [{"id": "RU", "name": "RUSSIA"}]
        lots_ok = MagicMock(status_code=200, headers={})

        reg_503 = MagicMock(status_code=503, headers={})
        reg_missing = MagicMock(status_code=200, headers={})
        reg_missing.json.return_value = [{"id": "EU", "name": "EUROPE"}]

        session.get.side_effect = [reg_ok, lots_ok, reg_503, reg_missing]

        cfg = AppConfig("ru", "id", "sec", Path("."), Path("exports"))
        client = StalcraftClient(cfg, session=session, sleep_fn=lambda _: None)

        self.assertTrue(client.check_server_health(probe_item_id="5rwq"))
        self.assertFalse(client.check_server_health(probe_item_id="5rwq"))
        self.assertFalse(client.check_server_health())

    def test_catalog_loads_all_categories_and_prioritizes_equipment(self) -> None:
        raw = [
            {"data": "/items/misc/19on2.json", "name": {"lines": {"ru": "Трансформатор"}}},
            {"data": "/items/artefact/electrophysical/qo06.json", "name": {"lines": {"ru": "Трансформатор"}}},
            {"data": "/items/weapon/assault_rifle/ak15.json", "name": {"lines": {"ru": "АК-15"}}},
        ]
        items = ItemCatalog._parse_listing(raw, "ru", categories=None)
        cat = ItemCatalog(items)
        self.assertEqual(len(cat), 3)

        found_art, _ = cat.find("Трансформатор")
        self.assertIsNotNone(found_art)
        assert found_art is not None
        self.assertEqual(found_art.item_id, "qo06")
        self.assertEqual(found_art.category, "artefact")

        found_wpn, _ = cat.find("АК-15")
        self.assertIsNotNone(found_wpn)
        assert found_wpn is not None
        self.assertEqual(found_wpn.category, "weapon")
        self.assertIsNotNone(cat.get_by_id("ak15"))


class TestWatchlistAndStateStores(unittest.TestCase):
    def test_trigger_price_and_persistence(self) -> None:
        rule_pct = WatchRule("r1", "Осколок", "5rwq", quality=3, upgrade_level=15, discount_percent=20.0)
        self.assertEqual(rule_pct.compute_trigger_price(1_000_000), 800_000)

        rule_both = WatchRule("r2", "Осколок", "5rwq", discount_percent=10.0, max_price=850_000)
        self.assertEqual(rule_both.compute_trigger_price(1_000_000), 850_000)
        self.assertEqual(rule_both.compute_trigger_price(900_000), 810_000)

        rule_fixed = WatchRule("r3", "АК-15", "ak15", discount_percent=0.0, max_price=15_000_000)
        self.assertEqual(rule_fixed.compute_trigger_price(None), 15_000_000)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            w_store = WatchlistStore(tmp_dir / "watchlist.json")
            w_store.save([rule_pct, rule_fixed])
            loaded = w_store.load()
            self.assertEqual(len(loaded), 2)
            self.assertEqual(loaded[0].rule_id, "r1")
            self.assertEqual(loaded[1].max_price, 15_000_000)

            s_store = MonitorStateStore(tmp_dir / "state.json")
            s_store.save(
                MonitorPersistedState(
                    state="awaiting_manual_resume",
                    pause_reason="patch",
                    last_listing_etag='"abc"',
                    baselines={"r1": BaselineRecord(1_000_000, 50, 1000.0)},
                )
            )
            st = s_store.load()
            self.assertEqual(st.state, "awaiting_manual_resume")
            self.assertEqual(st.last_listing_etag, '"abc"')
            self.assertEqual(st.baselines["r1"].price, 1_000_000)


class TestMarketMonitor(unittest.TestCase):
    def _build_monitor(
        self,
        tmp_dir: Path,
        rules: list[WatchRule],
        now_box: list[float] | None = None,
    ) -> tuple[MarketMonitor, MagicMock, list[DealAlert], list[tuple[MonitorState, str, dict]]]:
        app_cfg, bot_cfg = _make_configs(tmp_dir)
        WatchlistStore(bot_cfg.watchlist_path).save(rules)

        catalog = ItemCatalog([
            Item("5rwq", "Осколок", "artefact"),
            Item("ak15", "АК-15", "weapon"),
        ])
        client = MagicMock(spec=StalcraftClient)
        client.session = MagicMock()
        client.check_listing_etag.return_value = '"etag-v1"'
        client.check_server_health.return_value = True
        client.rate_limit_snapshot.return_value = {"limit": 400, "remaining": 395, "reset": None, "max_rpm": 340}

        deals: list[DealAlert] = []
        statuses: list[tuple[MonitorState, str, dict]] = []
        clock = now_box if now_box is not None else [1_000_000.0]

        monitor = MarketMonitor(
            app_config=app_cfg,
            bot_config=bot_cfg,
            client=client,
            catalog=catalog,
            on_deal=deals.append,
            on_status_change=lambda st, reason, det: statuses.append((st, reason, det)),
            reload_catalog_fn=lambda: catalog,
            time_fn=lambda: clock[0],
        )
        return monitor, client, deals, statuses

    def test_deduplicates_lots_requests_and_alerts_once_per_lot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            rules = [
                WatchRule("oskol_3_15", "Осколок", "5rwq", quality=3, upgrade_level=15, discount_percent=15.0),
                WatchRule("oskol_3_0", "Осколок", "5rwq", quality=3, upgrade_level=0, discount_percent=15.0),
            ]
            now_box = [1_000_000.0]
            monitor, client, deals, _ = self._build_monitor(tmp_dir, rules, now_box)

            # Подготавливаем свежие суточные базовые цены
            MonitorStateStore(monitor.bot_config.state_path).save(
                MonitorPersistedState(
                    state="running",
                    last_listing_etag='"etag-v1"',
                    baselines={
                        "oskol_3_15": BaselineRecord(3_000_000, 50, now_box[0]),
                        "oskol_3_0": BaselineRecord(1_500_000, 50, now_box[0]),
                    },
                )
            )
            monitor.load_initial_state()

            from stalcraft.models import AuctionLot
            t_start = datetime(2026, 11, 23, 12, 0, tzinfo=timezone.utc)
            t_end = datetime.now(timezone.utc) + timedelta(hours=12)
            client.fetch_lots.return_value = [
                AuctionLot("5rwq", 1, 2_000_000, None, 2_400_000, t_start, t_end, quality=3, upgrade_level=15),
                AuctionLot("5rwq", 1, 1_400_000, None, 1_450_000, t_start, t_end, quality=3, upgrade_level=0),
            ]

            first = monitor.scan_once()
            self.assertEqual(len(first), 1)
            self.assertEqual(first[0].rule.rule_id, "oskol_3_15")
            self.assertEqual(first[0].savings, 600_000)
            self.assertEqual(len(deals), 1)
            # Два правила на один item_id -> ровно один запрос fetch_lots!
            self.assertEqual(client.fetch_lots.call_count, 1)

            # Повторный скан того же лота не должен дублировать уведомление
            second = monitor.scan_once()
            self.assertEqual(second, [])
            self.assertEqual(len(deals), 1)

    def test_stack_savings_and_old_alert_history(self):
        from stalcraft.history_store import AlertHistoryStore, AlertLogEntry
        from stalcraft.models import AuctionLot
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rules = [WatchRule("r", "Осколок", "5rwq", discount_percent=0, max_price=20_000)]
            monitor, client, _, _ = self._build_monitor(root, rules)
            now = datetime.now(timezone.utc)
            client.fetch_lots.return_value = [
                AuctionLot("5rwq", 20, 1000, None, 200_001, now, now + timedelta(hours=1), 0, 0)
            ]
            alert, = monitor.scan_once()
            self.assertEqual(alert.savings, 10_000)
            self.assertEqual(alert.lot_savings, 199_999)
            store = AlertHistoryStore(monitor.bot_config.alerts_history_path)
            entry, = store.recent()
            self.assertEqual(store.daily_stats()["all_time_potential_profit"], 199_999)
            old = entry.to_dict()
            del old["lot_savings"]
            self.assertEqual(AlertLogEntry.from_dict(old).total_savings, 200_000)

    def test_daily_baseline_refresh_triggers_only_after_24h(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            rules = [WatchRule("oskol_3_15", "Осколок", "5rwq", quality=3, upgrade_level=15, discount_percent=15.0)]
            now_box = [1_000_000.0]
            monitor, client, _, _ = self._build_monitor(tmp_dir, rules, now_box)

            MonitorStateStore(monitor.bot_config.state_path).save(
                MonitorPersistedState(
                    state="running",
                    last_listing_etag='"etag-v1"',
                    baselines={"oskol_3_15": BaselineRecord(3_000_000, 50, now_box[0])},
                )
            )
            monitor.load_initial_state()
            client.fetch_lots.return_value = []

            # Через 23 часа — история не запрашивается
            now_box[0] += 23 * 3600
            monitor.scan_once()
            self.assertEqual(client.fetch_history.call_count, 0)

            # Через 24+ часов — опорная цена обновляется
            from stalcraft.models import HistoryResult, SaleRecord
            t_sale = datetime(2026, 11, 23, 12, 0, tzinfo=timezone.utc)
            client.fetch_history.return_value = HistoryResult(
                item=Item("5rwq", "Осколок"),
                records=[SaleRecord(3_200_000, 1, 3_200_000, t_sale, quality=3, upgrade_level=15)],
                requested_count=50,
                quality=3,
                upgrade_level=15,
                scanned_records=1,
                hit_page_limit=False,
            )
            now_box[0] += 2 * 3600
            monitor.scan_once()
            self.assertEqual(client.fetch_history.call_count, 1)
            snap_rules = monitor.list_rules()
            self.assertEqual(snap_rules[0][1].price, 3_200_000)  # type: ignore[union-attr]

    def test_maintenance_and_patch_require_manual_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            rules = [WatchRule("oskol", "Осколок", "5rwq", quality=3, upgrade_level=15, discount_percent=15.0)]
            now_box = [1_000_000.0]
            monitor, client, _, statuses = self._build_monitor(tmp_dir, rules, now_box)

            from stalcraft.models import HistoryResult, SaleRecord
            t_sale = datetime(2026, 11, 23, 12, 0, tzinfo=timezone.utc)
            client.fetch_history.return_value = HistoryResult(
                item=Item("5rwq", "Осколок"),
                records=[SaleRecord(3_000_000, 1, 3_000_000, t_sale, quality=3, upgrade_level=15)],
                requested_count=50,
                quality=3,
                upgrade_level=15,
                scanned_records=1,
                hit_page_limit=False,
            )
            monitor.load_initial_state()

            # 1) Имитация 503 техработ
            client.fetch_lots.side_effect = ServerUnavailableError("503")
            client.check_server_health.return_value = False
            monitor.scan_once()
            self.assertEqual(monitor.status_snapshot()["state"], MonitorState.MAINTENANCE.value)
            self.assertEqual(statuses[-1][0], MonitorState.MAINTENANCE)

            # 2) Серверы включились -> обновление цен -> AWAITING_MANUAL_RESUME (не автозапуск!)
            client.check_server_health.return_value = True
            client.check_listing_etag.return_value = '"etag-v2"'
            client.fetch_history.return_value = HistoryResult(
                item=Item("5rwq", "Осколок"),
                records=[SaleRecord(3_100_000, 1, 3_100_000, t_sale, quality=3, upgrade_level=15)],
                requested_count=50,
                quality=3,
                upgrade_level=15,
                scanned_records=1,
                hit_page_limit=False,
            )
            recovered = monitor.check_maintenance_once()
            self.assertTrue(recovered)
            self.assertEqual(monitor.status_snapshot()["state"], MonitorState.AWAITING_MANUAL_RESUME.value)
            self.assertEqual(statuses[-1][0], MonitorState.AWAITING_MANUAL_RESUME)

            # В этом состоянии scan_once НЕ должен вызывать fetch_lots до ручного resume()
            client.fetch_lots.side_effect = None
            client.fetch_lots.return_value = []
            client.fetch_lots.reset_mock()
            monitor.scan_once()
            self.assertEqual(client.fetch_lots.call_count, 0)

            # Ручной запуск переводит в RUNNING
            ok, _ = monitor.resume()
            self.assertTrue(ok)
            self.assertEqual(monitor.status_snapshot()["state"], MonitorState.RUNNING.value)
            monitor.scan_once()
            self.assertEqual(client.fetch_lots.call_count, 1)

            # 3) Обнаружение патча по изменению ETag listing.json
            now_box[0] += 400.0
            client.check_listing_etag.return_value = '"etag-v3"'
            monitor.scan_once()
            self.assertEqual(monitor.status_snapshot()["state"], MonitorState.MAINTENANCE.value)


class TestTelegramBot(unittest.TestCase):
    def test_bot_commands_authorization_and_csv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            app_cfg, bot_cfg = _make_configs(tmp_dir, chat_id=777)

            catalog = ItemCatalog([
                Item("5rwq", "Осколок", "artefact"),
                Item("ak15", "АК-15", "weapon"),
            ])
            client = MagicMock(spec=StalcraftClient)
            client.session = MagicMock()
            client.check_listing_etag.return_value = '"etag-v1"'
            client.check_server_health.return_value = True
            client.rate_limit_snapshot.return_value = {"limit": 400, "remaining": 399, "reset": None, "max_rpm": 340}

            from stalcraft.models import AuctionLot, HistoryResult, SaleRecord
            t_sale = datetime(2026, 11, 23, 12, 0, tzinfo=timezone.utc)
            client.fetch_history.return_value = HistoryResult(
                item=Item("5rwq", "Осколок"),
                records=[SaleRecord(2_900_000, 1, 2_900_000, t_sale, quality=3, upgrade_level=15)],
                requested_count=50,
                quality=3,
                upgrade_level=15,
                scanned_records=1,
                hit_page_limit=False,
            )
            client.fetch_lots.return_value = [
                AuctionLot("5rwq", 1, 2_000_000, None, 2_800_000, t_sale, t_sale, quality=3, upgrade_level=15)
            ]

            tg = MagicMock()
            bot = StalcraftTelegramBot(app_cfg, bot_cfg, client=client, telegram=tg, catalog=catalog)
            bot.monitor.load_initial_state()

            # Чужой chat_id блокируется
            bot.handle_update({"message": {"chat": {"id": 999}, "text": "/status"}})
            self.assertIn("Доступ запрещён", tg.send_message.call_args[0][1])

            # /watch_add и /watch_list
            bot.handle_update({"message": {"chat": {"id": 777}, "text": "/watch_add Осколок 3 +15 15%"}})
            self.assertIn("Правило добавлено", tg.send_message.call_args[0][1])

            bot.handle_update({"message": {"chat": {"id": 777}, "text": "/watch_list"}})
            self.assertIn("Осколок", tg.send_message.call_args[0][1])

            # /status, /monitor_pause, /monitor_resume и callback monitor:resume
            bot.handle_update({"message": {"chat": {"id": 777}, "text": "/monitor_pause"}})
            self.assertEqual(bot.monitor.status_snapshot()["state"], MonitorState.PAUSED_MANUAL.value)

            bot.handle_update({"callback_query": {"id": "cb1", "data": "monitor:resume", "message": {"chat": {"id": 777}}}})
            self.assertEqual(bot.monitor.status_snapshot()["state"], MonitorState.RUNNING.value)

            # /history, /lots и /csv
            bot.handle_update({"message": {"chat": {"id": 777}, "text": "/history 10 Осколок 3 +15"}})
            self.assertIn("Медиана", tg.send_message.call_args[0][1])

            bot.handle_update({"message": {"chat": {"id": 777}, "text": "/csv"}})
            tg.send_document.assert_called_once()
            sent_csv_path = tg.send_document.call_args[0][1]
            self.assertTrue(Path(sent_csv_path).is_file())

            bot.handle_update({"message": {"chat": {"id": 777}, "text": "/lots Осколок 3 +15"}})
            self.assertIn("Активные лоты", tg.send_message.call_args[0][1])

            bot.handle_update({"message": {"chat": {"id": 777}, "text": "/profit"}})
            self.assertIn("Статистика за сегодня", tg.send_message.call_args[0][1])

            bot.handle_update({"message": {"chat": {"id": 777}, "text": "/watch_del 1"}})
            self.assertEqual(len(bot.monitor.list_rules()), 0)


class TestBidSnipeAndDashboard(unittest.TestCase):
    def test_bid_snipe_alert_under_10_min_and_dashboard_http(self) -> None:
        import urllib.request
        from stalcraft.dashboard import DashboardServer
        from stalcraft.models import AuctionLot

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            app_cfg, bot_cfg = _make_configs(tmp_dir)
            rules = [WatchRule("oskol_bid", "Осколок", "5rwq", quality=3, upgrade_level=15, discount_percent=15.0)]
            WatchlistStore(bot_cfg.watchlist_path).save(rules)

            now_ts = time.time()
            MonitorStateStore(bot_cfg.state_path).save(
                MonitorPersistedState(
                    state="running",
                    last_listing_etag='"etag-v1"',
                    baselines={"oskol_bid": BaselineRecord(3_000_000, 50, now_ts)},
                )
            )

            catalog = ItemCatalog([Item("5rwq", "Осколок", "artefact")])
            client = MagicMock(spec=StalcraftClient)
            client.session = MagicMock()
            client.check_listing_etag.return_value = '"etag-v1"'
            client.check_server_health.return_value = True
            client.rate_limit_snapshot.return_value = {"limit": 400, "remaining": 390, "reset": None, "max_rpm": 340}

            t_start = datetime.now(timezone.utc) - timedelta(hours=2)
            t_soon = datetime.now(timezone.utc) + timedelta(minutes=6)
            t_far = datetime.now(timezone.utc) + timedelta(minutes=30)

            client.fetch_lots.return_value = [
                # Без выкупа, низкая ставка, < 10 минут -> ДОЛЖЕН сработать bid-snipe!
                AuctionLot("5rwq", 1, 1_500_000, 2_100_000, 0, t_start, t_soon, quality=3, upgrade_level=15),
                # Без выкупа, низкая ставка, но осталось 30 минут -> НЕ должен сработать
                AuctionLot("5rwq", 1, 1_500_000, 2_000_000, 0, t_start, t_far, quality=3, upgrade_level=15),
            ]

            monitor = MarketMonitor(
                app_config=app_cfg,
                bot_config=bot_cfg,
                client=client,
                catalog=catalog,
                reload_catalog_fn=lambda: catalog,
            )
            monitor.load_initial_state()
            alerts = monitor.scan_once()

            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0].alert_type, "bid")
            self.assertEqual(alerts[0].savings, 900_000)
            self.assertIsNotNone(alerts[0].remaining_seconds)
            self.assertLessEqual(alerts[0].remaining_seconds or 9999, 600)

            # Проверяем дневную статистику и веб-дашборд на случайном локальном порту
            dash = DashboardServer(monitor=monitor, host="127.0.0.1", port=0)
            url = dash.start()
            try:
                with urllib.request.urlopen(f"{url}/", timeout=5) as resp:
                    html_body = resp.read().decode("utf-8")
                    self.assertEqual(resp.status, 200)
                    self.assertIn("STALCRAFT Auction Monitor", html_body)

                with urllib.request.urlopen(f"{url}/api/dashboard", timeout=5) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(data["daily_stats"]["today_bid"], 1)
                    self.assertEqual(data["daily_stats"]["today_potential_profit"], 900_000)
                    self.assertEqual(data["daily_stats"]["today_realized_profit"], 0)
                    alert_id = data["recent_alerts"][0]["alert_id"]

                # Отмечаем сделку как купленную через POST API
                req = urllib.request.Request(f"{url}/api/alerts/{alert_id}/toggle-bought", method="POST")
                with urllib.request.urlopen(req, timeout=5) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(res["bought"])

                self.assertEqual(monitor.history_store.daily_stats()["today_realized_profit"], 900_000)

                # Проверяем кнопку паузы через POST API
                req_pause = urllib.request.Request(f"{url}/api/monitor/pause", method="POST")
                with urllib.request.urlopen(req_pause, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                self.assertEqual(monitor.status_snapshot()["state"], MonitorState.PAUSED_MANUAL.value)
            finally:
                dash.stop()


class TestQualityRangeAndUpgradeTiers(unittest.TestCase):
    def test_upgrade_tier_and_quality_range_parsing(self) -> None:
        from stalcraft.models import parse_quality_range_token, upgrade_tier

        for lvl, expected in ((0, 0), (1, 0), (4, 0), (5, 5), (8, 5), (9, 5), (10, 10), (11, 10), (14, 10), (15, 15)):
            self.assertEqual(upgrade_tier(lvl), expected)

        self.assertEqual(parse_quality_range_token("2+"), (2, 5))
        self.assertEqual(parse_quality_range_token("особый+"), (2, 5))
        self.assertEqual(parse_quality_range_token("2-4"), (2, 4))
        self.assertIsNone(parse_quality_range_token("+15"))

    def test_watch_add_range_2_plus_single_pass_and_tier_matching(self) -> None:
        from stalcraft.models import AuctionLot

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            app_cfg, bot_cfg = _make_configs(tmp_dir, chat_id=777)
            catalog = ItemCatalog([Item("5rwq", "Осколок", "artefact")])

            client = MagicMock(spec=StalcraftClient)
            client.session = MagicMock()
            client.check_listing_etag.return_value = '"etag-v1"'
            client.check_server_health.return_value = True
            client.rate_limit_snapshot.return_value = {"limit": 400, "remaining": 399, "reset": None, "max_rpm": 340}

            # Одна пачка истории продаж разных качеств и заточек (меньше page_size=200 -> 1 запрос)
            client.fetch_history_page.return_value = [
                {"price": 500_000, "amount": 1, "time": "2026-11-23T10:00:00Z", "additional": {"qlt": 2, "ptn": 3}},
                {"price": 1_500_000, "amount": 1, "time": "2026-11-23T10:01:00Z", "additional": {"qlt": 3, "ptn": 4}},
                {"price": 2_000_000, "amount": 1, "time": "2026-11-23T10:02:00Z", "additional": {"qlt": 3, "ptn": 7}},
                {"price": 2_600_000, "amount": 1, "time": "2026-11-23T10:03:00Z", "additional": {"qlt": 3, "ptn": 11}},
                {"price": 3_400_000, "amount": 1, "time": "2026-11-23T10:04:00Z", "additional": {"qlt": 3, "ptn": 15}},
                {"price": 8_000_000, "amount": 1, "time": "2026-11-23T10:05:00Z", "additional": {"qlt": 5, "ptn": 15}},
            ]

            tg = MagicMock()
            bot = StalcraftTelegramBot(app_cfg, bot_cfg, client=client, telegram=tg, catalog=catalog)
            bot.monitor.load_initial_state()

            # 1) Добавляем правило одной командой: Осколок 2+
            bot.handle_update({"message": {"chat": {"id": 777}, "text": "/watch_add Осколок 2+"}})
            reply_html = tg.send_message.call_args[0][1]
            self.assertIn("Особый–Легендарный", reply_html)
            self.assertIn("<pre>", reply_html)
            self.assertEqual(client.fetch_history_page.call_count, 1)

            rules = bot.monitor.list_rules()
            self.assertEqual(len(rules), 1)
            rule = rules[0][0]
            self.assertEqual(rule.min_quality, 2)
            self.assertEqual(rule.max_quality, 5)
            self.assertTrue(rule.use_upgrade_tiers)

            # /watch_info 1 отображает таблицу тиров
            bot.handle_update({"message": {"chat": {"id": 777}, "text": "/watch_info 1"}})
            info_html = tg.send_message.call_args[0][1]
            self.assertIn("Легендарный"[:10], info_html)

            # 2) Проверяем сопоставление лотов по качеству и тирам заточки:
            #    - Особый (2) +4 -> тир +0 (медиана 500k, порог 425k) -> выкуп 400k СРАБОТАЕТ
            #    - Редкий (3) +8 -> тир +5 (медиана 2000k, порог 1700k) -> выкуп 1600k СРАБОТАЕТ и покажет "→ тир +5"
            #    - Редкий (3) +11 -> тир +10 (медиана 2600k, порог 2210k) -> выкуп 2100k СРАБОТАЕТ
            #    - Редкий (3) +15 -> тир +15 (медиана 3400k, порог 2890k) -> выкуп 2800k СРАБОТАЕТ
            #    - Необычный (1) +15 -> качество < 2 -> ПРОПУСКАЕТСЯ
            t_start = datetime.now(timezone.utc) - timedelta(hours=1)
            t_end = datetime.now(timezone.utc) + timedelta(hours=10)
            client.fetch_lots.return_value = [
                AuctionLot("5rwq", 1, 300_000, None, 400_000, t_start, t_end, quality=2, upgrade_level=4),
                AuctionLot("5rwq", 1, 1_500_000, None, 1_600_000, t_start, t_end, quality=3, upgrade_level=8),
                AuctionLot("5rwq", 1, 1_900_000, None, 2_100_000, t_start, t_end, quality=3, upgrade_level=11),
                AuctionLot("5rwq", 1, 2_500_000, None, 2_800_000, t_start, t_end, quality=3, upgrade_level=15),
                AuctionLot("5rwq", 1, 100_000, None, 100_000, t_start, t_end, quality=1, upgrade_level=15),
            ]

            tg.send_message.reset_mock()
            alerts = bot.monitor.scan_once()
            self.assertEqual(len(alerts), 4)
            tiers_triggered = [(a.lot.quality, a.lot.upgrade_level, a.effective_tier) for a in alerts]
            self.assertEqual(
                tiers_triggered,
                [(2, 4, 0), (3, 8, 5), (3, 11, 10), (3, 15, 15)],
            )

            sent_texts = [call[0][1] for call in tg.send_message.call_args_list]
            self.assertTrue(any("Редкий +8 → тир +5" in msg for msg in sent_texts))


if __name__ == "__main__":
    unittest.main()
