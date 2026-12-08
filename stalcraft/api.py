"""Клиент STALCRAFT API: OAuth2, пул соединений, rate-limit, проверки статуса, история и лоты."""
from __future__ import annotations

import threading
import time
from typing import Any, Callable

import requests
from requests.adapters import HTTPAdapter

from .config import API_URL, TOKEN_URL, AppConfig, listing_url
from .models import AuctionLot, HistoryResult, Item, SaleRecord

ProgressCallback = Callable[[int, int, int, int], None]


class StalcraftAPIError(RuntimeError):
    """Базовая ошибка взаимодействия с STALCRAFT API."""


class RateLimitError(StalcraftAPIError):
    """Превышен лимит запросов API (HTTP 429)."""


class ServerUnavailableError(StalcraftAPIError):
    """Серверы STALCRAFT API временно недоступны (502/503/504 или техработы)."""


class StalcraftClient:
    """Потокобезопасный HTTP-клиент STALCRAFT API с кэшированием токена и rate-limit контролем."""

    def __init__(
        self,
        config: AppConfig,
        session: requests.Session | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        max_rpm: int | None = None,
        request_timeout: Callable[[], float] | None = None,
    ) -> None:
        self.config = config
        self._request_timeout = request_timeout or (lambda: config.timeout)
        self._owns_session = session is None
        if session is None:
            session = requests.Session()
            adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
            session.mount("https://", adapter)
            session.mount("http://", adapter)
        self.session = session
        self._sleep = sleep_fn
        self.max_rpm = max_rpm

        self._auth_lock = threading.Lock()
        self._rate_lock = threading.Lock()
        self._token_value: str | None = None
        self._token_expires: float = 0.0
        self._next_request_at: float = 0.0
        self._rate_pause_until: float = 0.0

        self.rate_limit_limit: int | None = None
        self.rate_limit_remaining: int | None = None
        self.rate_limit_reset: float | None = None

    def __enter__(self) -> StalcraftClient:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_session:
            self.session.close()

    def _invalidate_token(self) -> None:
        with self._auth_lock:
            self._token_value = None
            self._token_expires = 0.0

    def get_token(self, force_refresh: bool = False) -> str:
        with self._auth_lock:
            if not force_refresh and self._token_value and time.time() < self._token_expires - 60:
                return self._token_value

            resp = self.session.post(
                TOKEN_URL,
                data={
                    "client_id": self.config.client_id,
                    "client_secret": self.config.client_secret,
                    "grant_type": "client_credentials",
                    "scope": "",
                },
                timeout=self._request_timeout(),
            )
            resp.raise_for_status()
            data = resp.json()
            self._token_value = data["access_token"]
            self._token_expires = time.time() + float(data.get("expires_in", 3600))
            return self._token_value

    @staticmethod
    def _parse_reset_timestamp(raw_value: str | None) -> float | None:
        if not raw_value:
            return None
        try:
            reset_ts = float(raw_value)
        except (ValueError, TypeError):
            return None
        if reset_ts > 1e12:
            reset_ts /= 1000.0
        return reset_ts

    def _record_rate_limit_headers(self, headers: Any) -> None:
        if not headers:
            return
        limit_raw = headers.get("X-RateLimit-Limit") or headers.get("X-Ratelimit-Limit")
        rem_raw = headers.get("X-RateLimit-Remaining") or headers.get("X-Ratelimit-Remaining")
        reset_raw = headers.get("X-RateLimit-Reset") or headers.get("X-Ratelimit-Reset")

        reset_ts = self._parse_reset_timestamp(reset_raw)
        with self._rate_lock:
            if limit_raw is not None:
                try:
                    self.rate_limit_limit = int(limit_raw)
                except (ValueError, TypeError):
                    pass
            if rem_raw is not None:
                try:
                    self.rate_limit_remaining = int(rem_raw)
                except (ValueError, TypeError):
                    pass
            if reset_ts is not None:
                self.rate_limit_reset = reset_ts

            if (
                self.rate_limit_remaining is not None
                and self.rate_limit_remaining <= 5
                and reset_ts is not None
            ):
                now = time.time()
                delta = reset_ts - now
                if delta > 0:
                    pause_for = min(delta + 0.5, 30.0)
                    self._rate_pause_until = max(self._rate_pause_until, now + pause_for)

    def rate_limit_snapshot(self) -> dict[str, Any]:
        with self._rate_lock:
            return {
                "limit": self.rate_limit_limit,
                "remaining": self.rate_limit_remaining,
                "reset": self.rate_limit_reset,
                "max_rpm": self.max_rpm,
            }

    def _acquire_rate_slot(self) -> None:
        if not self.max_rpm and self._rate_pause_until <= 0:
            return
        wait_for = 0.0
        with self._rate_lock:
            now = time.time()
            target = max(now, self._rate_pause_until)
            if self.max_rpm and self.max_rpm > 0:
                min_interval = 60.0 / self.max_rpm
                target = max(target, self._next_request_at)
                self._next_request_at = target + min_interval
            wait_for = target - now
        if wait_for > 0:
            self._sleep(wait_for)

    def _compute_retry_delay(self, resp: requests.Response, attempt: int) -> float:
        headers = resp.headers or {}
        retry_after = headers.get("Retry-After")
        if retry_after:
            try:
                return max(1.0, min(float(retry_after), 30.0))
            except (ValueError, TypeError):
                pass

        reset_ts = self._parse_reset_timestamp(
            headers.get("X-RateLimit-Reset") or headers.get("X-Ratelimit-Reset")
        )
        if reset_ts is not None:
            delta = reset_ts - time.time()
            if delta > 0:
                return max(1.0, min(delta + 0.5, 30.0))

        return float(2 * (attempt + 1))

    def _get_json(self, path: str, params: dict[str, Any], max_attempts: int = 4) -> Any:
        url = f"{API_URL}/{self.config.region}{path}"
        refreshed_auth = False

        for attempt in range(max_attempts):
            self._acquire_rate_slot()
            try:
                token = self.get_token()
                resp = self.session.get(
                    url,
                    headers={"Authorization": f"Bearer {token}"},
                    params=params,
                    timeout=self._request_timeout(),
                )
            except (requests.Timeout, requests.ConnectionError) as exc:
                if attempt + 1 < max_attempts:
                    self._sleep(float(attempt + 1))
                    continue
                raise StalcraftAPIError(f"Сетевая ошибка при запросе к API: {exc}") from exc

            self._record_rate_limit_headers(resp.headers)

            if resp.status_code == 401 and not refreshed_auth:
                self._invalidate_token()
                refreshed_auth = True
                continue

            if resp.status_code == 429:
                if attempt + 1 < max_attempts:
                    self._sleep(self._compute_retry_delay(resp, attempt))
                    continue
                raise RateLimitError("Превышен лимит запросов API (429), попробуйте позже.")

            if resp.status_code in (502, 503, 504):
                if attempt + 1 < max_attempts:
                    self._sleep(float(attempt + 1))
                    continue
                raise ServerUnavailableError(
                    f"Сервер STALCRAFT API недоступен (HTTP {resp.status_code})."
                )

            if 500 <= resp.status_code < 600 and attempt + 1 < max_attempts:
                self._sleep(float(attempt + 1))
                continue

            resp.raise_for_status()
            return resp.json()

        raise StalcraftAPIError("Не удалось получить ответ от STALCRAFT API.")

    def check_server_health(self, probe_item_id: str | None = None) -> bool:
        """Проверяет доступность региона и аукциона STALCRAFT (без долгих ретраев)."""
        try:
            token = self.get_token()
            resp = self.session.get(
                f"{API_URL}/regions",
                headers={"Authorization": f"Bearer {token}"},
                timeout=min(self.config.timeout, 10.0),
            )
            if resp.status_code == 401:
                token = self.get_token(force_refresh=True)
                resp = self.session.get(
                    f"{API_URL}/regions",
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=min(self.config.timeout, 10.0),
                )
            self._record_rate_limit_headers(resp.headers)
            if resp.status_code != 200:
                return False

            regions_data = resp.json()
            if isinstance(regions_data, list):
                region_ids = {
                    str(entry.get("id", "")).upper()
                    for entry in regions_data
                    if isinstance(entry, dict)
                }
                if self.config.region.upper() not in region_ids:
                    return False

            if probe_item_id:
                probe = self.session.get(
                    f"{API_URL}/{self.config.region}/auction/{probe_item_id}/lots",
                    headers={"Authorization": f"Bearer {token}"},
                    params={"limit": 1},
                    timeout=min(self.config.timeout, 10.0),
                )
                self._record_rate_limit_headers(probe.headers)
                if probe.status_code in (502, 503, 504) or probe.status_code >= 500:
                    return False
                if probe.status_code != 200:
                    return False
            return True
        except (requests.RequestException, ValueError):
            return False

    def check_listing_etag(self, lang: str | None = None) -> str | None:
        """Проверяет ETag/Last-Modified файла listing.json для отслеживания патчей игры."""
        target_lang = lang or self.config.lang
        try:
            resp = self.session.head(
                listing_url(target_lang),
                timeout=min(self.config.timeout, 15.0),
                allow_redirects=True,
            )
            if resp.status_code >= 400:
                return None
            return resp.headers.get("ETag") or resp.headers.get("Last-Modified")
        except requests.RequestException:
            return None

    def fetch_history_page(self, item_id: str, offset: int, limit: int) -> list[dict[str, Any]]:
        data = self._get_json(
            f"/auction/{item_id}/history",
            params={"limit": limit, "offset": offset, "additional": "true"},
        )
        return list(data.get("prices", []))

    def fetch_history(
        self,
        item: Item,
        count: int,
        quality: int | None = None,
        upgrade_level: int | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> HistoryResult:
        """Загружает последние `count` продаж предмета с опциональной фильтрацией."""
        matched: list[SaleRecord] = []
        offset = 0
        scanned = 0
        hit_page_limit = False
        unfiltered = quality is None and upgrade_level is None

        for page_num in range(1, self.config.max_pages + 1):
            limit = (
                min(self.config.page_size, count - len(matched))
                if unfiltered
                else self.config.page_size
            )
            raw_page = self.fetch_history_page(item.item_id, offset, limit)
            scanned += len(raw_page)

            for raw in raw_page:
                record = SaleRecord.from_api(raw)
                if quality is not None and record.quality != quality:
                    continue
                if upgrade_level is not None and record.upgrade_level != upgrade_level:
                    continue
                matched.append(record)

            if on_progress:
                on_progress(page_num, self.config.max_pages, len(matched), count)

            offset += len(raw_page)
            if len(matched) >= count or len(raw_page) < limit:
                break
        else:
            hit_page_limit = len(matched) < count

        matched.sort(key=lambda r: r.time, reverse=True)
        return HistoryResult(
            item=item,
            records=matched[:count],
            requested_count=count,
            quality=quality,
            upgrade_level=upgrade_level,
            scanned_records=scanned,
            hit_page_limit=hit_page_limit,
        )

    def fetch_lots(
        self,
        item: Item,
        limit: int = 200,
        offset: int = 0,
        quality: int | None = None,
        upgrade_level: int | None = None,
        sort: str = "buyout_price",
        order: str = "asc",
    ) -> list[AuctionLot]:
        """Возвращает текущие активные лоты предмета на аукционе."""
        data = self._get_json(
            f"/auction/{item.item_id}/lots",
            params={
                "limit": min(limit, self.config.page_size),
                "offset": offset,
                "additional": "true",
                "sort": sort,
                "order": order,
            },
        )
        lots: list[AuctionLot] = []
        for raw in data.get("lots", []):
            lot = AuctionLot.from_api(raw)
            if quality is not None and lot.quality != quality:
                continue
            if upgrade_level is not None and lot.upgrade_level != upgrade_level:
                continue
            lots.append(lot)
        return lots
