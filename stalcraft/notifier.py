"""Уведомления о сделках и статусе: Windows Toast и диспетчер в Telegram."""
from __future__ import annotations

import logging
import os
import subprocess
import threading
from typing import Any, Protocol

logger = logging.getLogger(__name__)

_TOAST_PS_SCRIPT = (
    "$title = [System.Security.SecurityElement]::Escape($env:SC_TOAST_TITLE); "
    "$body = [System.Security.SecurityElement]::Escape($env:SC_TOAST_BODY); "
    "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null; "
    "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null; "
    "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument; "
    "$xml.LoadXml(\"<toast><visual><binding template='ToastText02'><text id='1'>$title</text><text id='2'>$body</text></binding></visual></toast>\"); "
    "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml); "
    "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
    "'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe'"
    ").Show($toast)"
)


def _send_windows_toast_sync(title: str, message: str) -> bool:
    if os.name != "nt":
        return False

    env = os.environ.copy()
    env["SC_TOAST_TITLE"] = title[:120]
    env["SC_TOAST_BODY"] = message[:240]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    try:
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                _TOAST_PS_SCRIPT,
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=8,
            creationflags=creationflags,
        )
        if proc.returncode == 0:
            return True
        logger.debug("Windows Toast завершился с кодом %s: %s", proc.returncode, proc.stderr.strip())
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("Не удалось показать Windows Toast: %s", exc)

    try:
        import winsound

        winsound.MessageBeep()
        return True
    except Exception:
        return False


def send_windows_toast(title: str, message: str, background: bool = True) -> bool:
    """Показывает системное уведомление Windows 10/11 (с fallback на MessageBeep)."""
    if os.name != "nt":
        return False
    if background:
        thread = threading.Thread(
            target=_send_windows_toast_sync,
            args=(title, message),
            name="windows-toast",
            daemon=True,
        )
        thread.start()
        return True
    return _send_windows_toast_sync(title, message)


class TelegramSender(Protocol):
    def send_message(
        self,
        chat_id: int,
        text: str,
        parse_mode: str = "HTML",
        reply_markup: dict[str, Any] | None = None,
    ) -> Any: ...


class AlertDispatcher:
    """Отправляет уведомления одновременно в Telegram и Windows Toast."""

    def __init__(
        self,
        telegram: TelegramSender | None,
        chat_id: int | None,
        windows_enabled: bool = True,
    ) -> None:
        self.telegram = telegram
        self.chat_id = chat_id
        self.windows_enabled = windows_enabled

    def notify(
        self,
        title: str,
        tg_html: str,
        toast_body: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        if self.windows_enabled:
            send_windows_toast(title, toast_body, background=True)

        if self.telegram is not None and self.chat_id is not None:
            try:
                self.telegram.send_message(
                    self.chat_id,
                    tg_html,
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                )
            except Exception as exc:
                logger.warning("Не удалось отправить уведомление в Telegram: %s", exc)
