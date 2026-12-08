"""Конфигурация приложения и бота, загрузка переменных из .env."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

TOKEN_URL = "https://exbo.net/oauth/token"
API_URL = "https://eapi.stalcraft.net"
def listing_url(lang: str) -> str:
    directory = "ru" if lang == "ru" else "global"
    return f"https://raw.githubusercontent.com/EXBO-Studio/stalzone-database/main/{directory}/listing.json"

_PLACEHOLDER_SECRETS = {
    "",
    "ВАШ_СЕКРЕТ",
    "your_client_secret",
    "your_client_id",
    "your_telegram_bot_token",
}


def load_dotenv(env_path: Path) -> None:
    """Читает пары KEY=VALUE из .env, не перезаписывая уже заданные переменные окружения."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on", "да")


def _env_float(name: str, default: float, minimum: float = 0.1) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(minimum, float(raw.strip()))
    except ValueError:
        return default


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(minimum, int(raw.strip()))
    except ValueError:
        return default


def _parse_chat_ids(raw: str | None) -> list[int]:
    if not raw:
        return []
    result: list[int] = []
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        try:
            chat_id = int(token)
        except ValueError:
            continue
        if chat_id not in result:
            result.append(chat_id)
    return result


@dataclass(frozen=True)
class AppConfig:
    region: str
    client_id: str
    client_secret: str
    base_dir: Path
    export_dir: Path
    cache_ttl_seconds: int = 7 * 86400
    page_size: int = 200
    max_pages: int = 25
    max_count: int = 1000
    timeout: float = 15.0

    @property
    def lang(self) -> str:
        return "ru" if self.region == "ru" else "en"

    @classmethod
    def from_env(cls, base_dir: Path, region_override: str | None = None) -> AppConfig:
        load_dotenv(base_dir / ".env")
        region = (region_override or os.environ.get("STALCRAFT_REGION") or "ru").strip().lower()
        client_id = (os.environ.get("STALCRAFT_ID") or "").strip()
        client_secret = (os.environ.get("STALCRAFT_SECRET") or "").strip()
        return cls(
            region=region,
            client_id=client_id,
            client_secret=client_secret,
            base_dir=base_dir,
            export_dir=base_dir / "exports",
        )

    def validate(self) -> None:
        if self.client_id in _PLACEHOLDER_SECRETS or self.client_secret in _PLACEHOLDER_SECRETS:
            raise ValueError(
                "Не указаны ключи API. Задайте STALCRAFT_ID и STALCRAFT_SECRET "
                "в переменных окружения или в файле .env (см. .env.example)."
            )


@dataclass(frozen=True)
class BotConfig:
    """Настройки Telegram-бота и фонового мониторинга рынка."""

    telegram_token: str
    allowed_chat_ids: tuple[int, ...]
    notify_chat_id: int | None
    windows_notifications: bool
    watchlist_path: Path
    state_path: Path
    alerts_history_path: Path = Path("alerts_history.json")
    scan_interval_sec: float = 10.0
    scan_workers: int = 6
    baseline_refresh_hours: float = 24.0
    maintenance_check_sec: float = 60.0
    patch_check_sec: float = 300.0
    max_rpm: int = 340
    bid_snipe_enabled: bool = True
    bid_snipe_minutes: float = 10.0
    dashboard_enabled: bool = True
    dashboard_host: str = "127.0.0.1"
    dashboard_port: int = 8787

    @classmethod
    def from_env(cls, base_dir: Path) -> BotConfig:
        load_dotenv(base_dir / ".env")
        token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()

        allowed = _parse_chat_ids(os.environ.get("TELEGRAM_ALLOWED_CHAT_IDS"))
        primary_list = _parse_chat_ids(os.environ.get("TELEGRAM_CHAT_ID"))
        primary_chat_id = primary_list[0] if primary_list else (allowed[0] if allowed else None)
        for cid in primary_list:
            if cid not in allowed:
                allowed.append(cid)

        watchlist_env = (os.environ.get("MONITOR_WATCHLIST_PATH") or "").strip()
        state_env = (os.environ.get("MONITOR_STATE_PATH") or "").strip()
        alerts_env = (os.environ.get("MONITOR_ALERTS_PATH") or "").strip()
        watchlist_path = Path(watchlist_env) if watchlist_env else base_dir / "watchlist.json"
        state_path = Path(state_env) if state_env else base_dir / "monitor_state.json"
        alerts_history_path = Path(alerts_env) if alerts_env else base_dir / "alerts_history.json"
        dashboard_host = (os.environ.get("DASHBOARD_HOST") or "127.0.0.1").strip() or "127.0.0.1"

        return cls(
            telegram_token=token,
            allowed_chat_ids=tuple(allowed),
            notify_chat_id=primary_chat_id,
            windows_notifications=_env_bool("WINDOWS_NOTIFICATIONS", True),
            watchlist_path=watchlist_path,
            state_path=state_path,
            alerts_history_path=alerts_history_path,
            scan_interval_sec=_env_float("MONITOR_SCAN_INTERVAL", 10.0, minimum=1.0),
            scan_workers=_env_int("MONITOR_WORKERS", 6, minimum=1),
            baseline_refresh_hours=_env_float("MONITOR_BASELINE_HOURS", 24.0, minimum=0.5),
            maintenance_check_sec=_env_float("MONITOR_MAINTENANCE_CHECK_SEC", 60.0, minimum=5.0),
            patch_check_sec=_env_float("MONITOR_PATCH_CHECK_SEC", 300.0, minimum=30.0),
            max_rpm=_env_int("MONITOR_MAX_RPM", 340, minimum=10),
            bid_snipe_enabled=_env_bool("MONITOR_BID_SNIPE_ENABLED", True),
            bid_snipe_minutes=_env_float("MONITOR_BID_SNIPE_MINUTES", 10.0, minimum=1.0),
            dashboard_enabled=_env_bool("DASHBOARD_ENABLED", True),
            dashboard_host=dashboard_host,
            dashboard_port=_env_int("DASHBOARD_PORT", 8787, minimum=1024),
        )

    def validate(self) -> None:
        if self.telegram_token in _PLACEHOLDER_SECRETS:
            raise ValueError(
                "Не указан токен бота. Задайте TELEGRAM_BOT_TOKEN "
                "в переменных окружения или в файле .env (см. .env.example)."
            )
