#!/usr/bin/env python3
"""Точка входа Telegram-бота, веб-дашборда и автоматического мониторинга аукциона STALCRAFT."""
from __future__ import annotations

import argparse
import logging
import sys
from dataclasses import replace
from logging.handlers import RotatingFileHandler
from pathlib import Path

from stalcraft.bot import StalcraftTelegramBot
from stalcraft.config import AppConfig, BotConfig


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="stalcraft_bot.py",
        description="Telegram-бот STALCRAFT: история продаж, активные лоты, CSV, дашборд и автомониторинг.",
    )
    parser.add_argument(
        "--region",
        type=str,
        default=None,
        help="Регион API (ru, eu, na, sea). Переопределяет STALCRAFT_REGION.",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Уровень логирования (по умолчанию INFO).",
    )
    parser.add_argument(
        "--log-file",
        type=str,
        default=None,
        help="Путь к файлу логов с ротацией (используется при фоновом автозапуске).",
    )
    parser.add_argument(
        "--no-dashboard",
        action="store_true",
        help="Отключить встроенный локальный веб-дашборд.",
    )
    return parser


def _configure_logging(level_name: str, log_file: str | None) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_file:
        path = Path(log_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(
            RotatingFileHandler(
                path,
                maxBytes=5 * 1024 * 1024,
                backupCount=3,
                encoding="utf-8",
            )
        )
    logging.basicConfig(
        level=getattr(logging, level_name),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
    )


def main(argv: list[str] | None = None, base_dir: Path | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    _configure_logging(args.log_level, args.log_file)

    project_dir = base_dir or Path(__file__).resolve().parent
    app_config = AppConfig.from_env(project_dir, region_override=args.region)
    bot_config = BotConfig.from_env(project_dir)
    if args.no_dashboard:
        bot_config = replace(bot_config, dashboard_enabled=False)

    try:
        app_config.validate()
        bot_config.validate()
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1

    bot = StalcraftTelegramBot(app_config=app_config, bot_config=bot_config)
    return bot.run()


if __name__ == "__main__":
    sys.exit(main(base_dir=Path(__file__).resolve().parent))
