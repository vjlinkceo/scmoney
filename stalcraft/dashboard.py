"""Локальный веб-дашборд мониторинга и дневной статистики профита (stdlib http.server)."""
from __future__ import annotations

import json
import logging
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from .models import quality_name
from .monitor import MarketMonitor

logger = logging.getLogger(__name__)

_DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>STALCRAFT Monitor Dashboard</title>
<style>
  :root {
    --bg: #0f1218; --card: #171c26; --border: #262e3d;
    --text: #e6ebf5; --muted: #8b96ab; --green: #38c172;
    --yellow: #f6c343; --red: #ef5350; --blue: #4dabf7; --purple: #b197fc;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: "Segoe UI", system-ui, sans-serif; background: var(--bg); color: var(--text); }
  .wrap { max-width: 1180px; margin: 0 auto; padding: 20px 16px 40px; }
  header { display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between; margin-bottom: 20px; }
  h1 { margin: 0; font-size: 22px; font-weight: 600; }
  .meta { color: var(--muted); font-size: 13px; margin-top: 4px; }
  .controls { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
  .pill { padding: 5px 12px; border-radius: 999px; font-size: 13px; font-weight: 600; border: 1px solid var(--border); }
  .pill.running { background: rgba(56,193,114,.15); color: var(--green); border-color: rgba(56,193,114,.4); }
  .pill.maintenance { background: rgba(246,195,67,.15); color: var(--yellow); border-color: rgba(246,195,67,.4); }
  .pill.awaiting_manual_resume { background: rgba(255,152,0,.15); color: #ffb74d; border-color: rgba(255,152,0,.4); }
  .pill.paused_manual { background: rgba(139,150,171,.15); color: var(--muted); }
  button {
    background: #232b3a; color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 7px 14px; font-size: 13px; cursor: pointer; font-weight: 500;
  }
  button:hover { background: #2d374a; }
  button.primary { background: #1f6feb; border-color: #388bfd; }
  button.primary:hover { background: #2b7bf0; }
  button.bought { background: rgba(56,193,114,.2); border-color: var(--green); color: var(--green); }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 12px; margin-bottom: 20px; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px; }
  .kpi-label { color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .04em; }
  .kpi-val { font-size: 24px; font-weight: 700; margin-top: 6px; }
  .kpi-sub { color: var(--muted); font-size: 12px; margin-top: 4px; }
  .section-title { font-size: 16px; font-weight: 600; margin: 0 0 12px; }
  .table-wrap { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { padding: 9px 10px; border-bottom: 1px solid var(--border); text-align: left; white-space: nowrap; }
  th { color: var(--muted); font-weight: 600; font-size: 12px; }
  .num { text-align: right; font-variant-numeric: tabular-nums; }
  .badge { display: inline-block; padding: 2px 8px; border-radius: 6px; font-size: 11px; font-weight: 600; }
  .badge.buyout { background: rgba(77,171,247,.18); color: var(--blue); }
  .badge.bid { background: rgba(246,195,67,.18); color: var(--yellow); }
  .green { color: var(--green); font-weight: 600; }
  .muted { color: var(--muted); }
  .stack { display: flex; flex-direction: column; gap: 18px; }
  #toast { position: fixed; right: 16px; bottom: 16px; background: #232b3a; border: 1px solid var(--border); padding: 10px 14px; border-radius: 8px; font-size: 13px; display: none; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>STALCRAFT Auction Monitor</h1>
      <div class="meta" id="meta-line">Загрузка данных...</div>
    </div>
    <div class="controls">
      <span class="pill" id="state-pill">—</span>
      <button id="toggle-btn" class="primary" onclick="toggleMonitor()">Пауза</button>
      <button onclick="refreshPrices()">Обновить цены</button>
    </div>
  </header>

  <div class="grid">
    <div class="card">
      <div class="kpi-label">Сделок сегодня</div>
      <div class="kpi-val" id="kpi-count">0</div>
      <div class="kpi-sub" id="kpi-split">Выкуп: 0 | Ставки &lt;10м: 0</div>
    </div>
    <div class="card">
      <div class="kpi-label">Потенц. профит (день)</div>
      <div class="kpi-val green" id="kpi-pot">0 ₽</div>
      <div class="kpi-sub" id="kpi-disc">Средняя скидка: 0%</div>
    </div>
    <div class="card">
      <div class="kpi-label">Реальный профит (день)</div>
      <div class="kpi-val green" id="kpi-real">0 ₽</div>
      <div class="kpi-sub" id="kpi-bought">Отмечено купленными: 0</div>
    </div>
    <div class="card">
      <div class="kpi-label">Лучшая находка дня</div>
      <div class="kpi-val" id="kpi-best">—</div>
      <div class="kpi-sub" id="kpi-best-sub">Нет сделок за сегодня</div>
    </div>
  </div>

  <div class="stack">
    <div class="card">
      <div class="section-title">Последние найденные сделки</div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Время</th><th>Тип</th><th>Предмет</th><th>Кач. / Зат.</th>
              <th class="num">Цена/шт.</th><th class="num">Медиана/шт.</th><th class="num">Выгода за лот</th><th>Статус</th>
            </tr>
          </thead>
          <tbody id="alerts-body"></tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <div class="section-title">Watchlist (отслеживаемые правила)</div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Вкл</th><th>Предмет</th><th>Фильтр</th>
              <th class="num">Медиана (24ч)</th><th class="num">Скидка</th><th class="num">Порог</th>
            </tr>
          </thead>
          <tbody id="rules-body"></tbody>
        </table>
      </div>
    </div>
  </div>
</div>
<div id="toast"></div>
<script>
const STATE_TEXT = {
  running: "Работает",
  maintenance: "Техработы / патч",
  awaiting_manual_resume: "Ждёт ручного запуска",
  paused_manual: "На паузе"
};
let currentState = "running";

function fmt(n) {
  if (n === null || n === undefined) return "—";
  return Math.round(n).toString().replace(/\\B(?=(\\d{3})+(?!\\d))/g, " ");
}
function fmtTime(ts) {
  if (!ts) return "—";
  const d = new Date(ts * 1000);
  return d.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}
function showToast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.style.display = "block";
  clearTimeout(window._t);
  window._t = setTimeout(() => { el.style.display = "none"; }, 3000);
}
function td(text, cls) {
  const cell = document.createElement("td");
  if (cls) cell.className = cls;
  cell.textContent = text;
  return cell;
}

async function postAction(url) {
  const r = await fetch(url, { method: "POST" });
  const data = await r.json();
  showToast(data.message || "Готово");
  await loadDashboard();
}
function toggleMonitor() {
  return postAction(currentState === "running" ? "/api/monitor/pause" : "/api/monitor/resume");
}
function refreshPrices() {
  showToast("Обновляю опорные цены...");
  return postAction("/api/monitor/refresh");
}
function toggleBought(id) {
  return postAction("/api/alerts/" + encodeURIComponent(id) + "/toggle-bought");
}

async function loadDashboard() {
  try {
    const r = await fetch("/api/dashboard");
    const d = await r.json();
    const st = d.status;
    const ds = d.daily_stats;
    currentState = st.state;

    const pill = document.getElementById("state-pill");
    pill.textContent = STATE_TEXT[st.state] || st.state;
    pill.className = "pill " + st.state;

    const tbtn = document.getElementById("toggle-btn");
    tbtn.textContent = st.state === "running" ? "Пауза" : "Запустить";

    const rl = st.rate_limit || {};
    const rlStr = (rl.remaining != null && rl.limit != null) ? `${rl.remaining}/${rl.limit}` : "—";
    document.getElementById("meta-line").textContent =
      `Регион: ${d.region.toUpperCase()} | Правил: ${st.enabled_rules}/${st.total_rules} ` +
      `(уникальных: ${st.unique_items}) | Проход: ${st.last_cycle_sec}с | Лимит API: ${rlStr}` +
      (st.pause_reason ? ` | ${st.pause_reason}` : "");

    document.getElementById("kpi-count").textContent = fmt(ds.today_total);
    document.getElementById("kpi-split").textContent = `Выкуп: ${ds.today_buyout} | Ставки <10м: ${ds.today_bid}`;
    document.getElementById("kpi-pot").textContent = fmt(ds.today_potential_profit) + " ₽";
    document.getElementById("kpi-disc").textContent = `Средняя скидка: ${ds.today_avg_discount_pct}%`;
    document.getElementById("kpi-real").textContent = fmt(ds.today_realized_profit) + " ₽";
    document.getElementById("kpi-bought").textContent = `Отмечено купленными: ${ds.today_bought_count}`;

    if (ds.today_best_deal) {
      document.getElementById("kpi-best").textContent = "+" + fmt(ds.today_best_deal.lot_savings) + " ₽";
      document.getElementById("kpi-best-sub").textContent =
        `${ds.today_best_deal.item_name} (${ds.today_best_deal.quality_name} +${ds.today_best_deal.upgrade_level})`;
    } else {
      document.getElementById("kpi-best").textContent = "—";
      document.getElementById("kpi-best-sub").textContent = "Нет сделок за сегодня";
    }

    const ab = document.getElementById("alerts-body");
    ab.innerHTML = "";
    if (!d.recent_alerts.length) {
      const tr = document.createElement("tr");
      const cell = td("Сделок пока не найдено", "muted");
      cell.colSpan = 8;
      tr.appendChild(cell);
      ab.appendChild(tr);
    } else {
      for (const a of d.recent_alerts) {
        const tr = document.createElement("tr");
        tr.appendChild(td(fmtTime(a.created_at), "muted"));
        const typeCell = document.createElement("td");
        const badge = document.createElement("span");
        badge.className = "badge " + (a.alert_type === "bid" ? "bid" : "buyout");
        badge.textContent = a.alert_type === "bid"
          ? `Ставка (${Math.max(1, Math.ceil((a.remaining_seconds || 60) / 60))}м)`
          : "Выкуп";
        typeCell.appendChild(badge);
        tr.appendChild(typeCell);
        tr.appendChild(td(a.amount > 1 ? a.item_name + " ×" + a.amount : a.item_name));
        tr.appendChild(td(`${a.quality_name} +${a.upgrade_level}`));
        tr.appendChild(td(fmt(a.price), "num"));
        tr.appendChild(td(fmt(a.baseline_price), "num muted"));
        const sav = a.discount_pct > 0 ? `+${fmt(a.lot_savings)} (-${a.discount_pct}%)` : `+${fmt(a.lot_savings)}`;
        tr.appendChild(td(sav, "num green"));
        const act = document.createElement("td");
        const btn = document.createElement("button");
        btn.textContent = a.bought ? "✓ Купил" : "Отметить";
        if (a.bought) btn.className = "bought";
        btn.onclick = () => toggleBought(a.alert_id);
        act.appendChild(btn);
        tr.appendChild(act);
        ab.appendChild(tr);
      }
    }

    const rb = document.getElementById("rules-body");
    rb.innerHTML = "";
    if (!d.rules.length) {
      const tr = document.createElement("tr");
      const cell = td("Watchlist пуст — добавьте правила через /watch_add в Telegram", "muted");
      cell.colSpan = 6;
      tr.appendChild(cell);
      rb.appendChild(tr);
    } else {
      for (const rule of d.rules) {
        const tr = document.createElement("tr");
        tr.appendChild(td(rule.enabled ? "Да" : "Нет", rule.enabled ? "green" : "muted"));
        tr.appendChild(td(rule.item_name));
        tr.appendChild(td(rule.filter_label || "Любые", "muted"));
        tr.appendChild(td(rule.baseline_display || fmt(rule.baseline_price), "num"));
        tr.appendChild(td(rule.discount_percent ? rule.discount_percent + "%" : "—", "num"));
        tr.appendChild(td(rule.trigger_display || fmt(rule.trigger_price), "num"));
        rb.appendChild(tr);
      }
    }
  } catch (e) {
    document.getElementById("meta-line").textContent = "Ошибка связи с сервером дашборда";
  }
}
loadDashboard();
setInterval(loadDashboard, 5000);
</script>
</body>
</html>
"""


class DashboardServer:
    """Локальный HTTP-сервер веб-дашборда, работающий в фоновом потоке."""

    def __init__(self, monitor: MarketMonitor, host: str = "127.0.0.1", port: int = 8787) -> None:
        self.monitor = monitor
        self.host = host
        self.port = port
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        port = self._server.server_port if self._server else self.port
        return f"http://{self.host}:{port}"

    @staticmethod
    def _fmt_num(val: int) -> str:
        return f"{val:_}".replace("_", " ")

    def build_payload(self) -> dict[str, Any]:
        rules_data: list[dict[str, Any]] = []
        for rule, baseline in self.monitor.list_rules():
            if rule.is_multi_bucket:
                buckets = self.monitor.rule_bucket_baselines(rule)
                base_prices = [rec.price for _, _, rec in buckets]
                trig_prices = [
                    t
                    for _, _, rec in buckets
                    if (t := rule.compute_trigger_price(rec.price)) is not None
                ]
                base_price = min(base_prices) if base_prices else None
                trigger_price = min(trig_prices) if trig_prices else None
                base_display = f"{len(buckets)} тиров" if buckets else "—"
                if trig_prices:
                    trig_display = (
                        self._fmt_num(trig_prices[0])
                        if min(trig_prices) == max(trig_prices)
                        else f"{self._fmt_num(min(trig_prices))} – {self._fmt_num(max(trig_prices))}"
                    )
                else:
                    trig_display = "—"
            else:
                base_price = baseline.price if baseline else None
                trigger_price = rule.compute_trigger_price(base_price)
                base_display = None
                trig_display = None

            rules_data.append({
                "id": rule.rule_id,
                "item_name": rule.item_name,
                "enabled": rule.enabled,
                "filter_label": rule.filter_description(),
                "baseline_price": base_price,
                "baseline_display": base_display,
                "discount_percent": rule.discount_percent,
                "trigger_price": trigger_price,
                "trigger_display": trig_display,
            })

        return {
            "region": self.monitor.app_config.region,
            "status": self.monitor.status_snapshot(),
            "daily_stats": self.monitor.history_store.daily_stats(),
            "recent_alerts": [e.to_dict() for e in self.monitor.history_store.recent(limit=50)],
            "rules": rules_data,
        }

    def start(self) -> str:
        dashboard = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                logger.debug("Dashboard HTTP: " + format, *args)

            def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _send_json(self, status: int, data: dict[str, Any]) -> None:
                raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self._send_bytes(status, "application/json; charset=utf-8", raw)

            def do_GET(self) -> None:
                path = urlparse(self.path).path
                if path in ("/", "/index.html"):
                    self._send_bytes(
                        HTTPStatus.OK,
                        "text/html; charset=utf-8",
                        _DASHBOARD_HTML.encode("utf-8"),
                    )
                    return
                if path == "/api/dashboard":
                    self._send_json(HTTPStatus.OK, dashboard.build_payload())
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

            def do_POST(self) -> None:
                path = urlparse(self.path).path
                if path == "/api/monitor/pause":
                    msg = dashboard.monitor.pause()
                    self._send_json(HTTPStatus.OK, {"ok": True, "message": msg})
                    return
                if path == "/api/monitor/resume":
                    ok, msg = dashboard.monitor.resume()
                    self._send_json(HTTPStatus.OK, {"ok": ok, "message": msg})
                    return
                if path == "/api/monitor/refresh":
                    upd, tot = dashboard.monitor.refresh_all_baselines()
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "message": f"Опорные цены обновлены: {upd}/{tot}"},
                    )
                    return
                if path.startswith("/api/alerts/") and path.endswith("/toggle-bought"):
                    parts = path.strip("/").split("/")
                    if len(parts) == 4:
                        alert_id = parts[2]
                        updated = dashboard.monitor.history_store.toggle_bought(alert_id)
                        if updated is not None:
                            status_txt = "Отмечено как купленное" if updated.bought else "Отметка снята"
                            self._send_json(
                                HTTPStatus.OK,
                                {"ok": True, "bought": updated.bought, "message": status_txt},
                            )
                            return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        self._server = ThreadingHTTPServer((self.host, self.port), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="web-dashboard",
            daemon=True,
        )
        self._thread.start()
        logger.info("Веб-дашборд доступен по адресу: %s", self.url)
        return self.url

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)
            self._thread = None
