"""Разовый и интерактивный режимы командной строки."""
from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from pathlib import Path

import requests

from .api import StalcraftAPIError, StalcraftClient
from .catalog import ItemCatalog
from .config import AppConfig
from .formatter import enable_ansi_colors
from .models import HistoryQuery, normalize_text, parse_quality_token
from .queries import LotsQuery, parse_interactive_query, parse_lots_query, split_tokens
from .session import AuctionSession


def _print_help() -> None:
    print(
        "\nКоманды и примеры ввода:\n"
        "  50 Осколок 3            — 50 продаж «Осколок» редкого качества\n"
        "  оскол редкий +15        — короткое имя, словесное качество, заточка +15 (по умолч. 50 шт.)\n"
        "  30 Ёжик 4 --csv         — история + мгновенный экспорт в CSV\n"
        "  csv [имя_файла.csv]     — экспортировать последний результат в CSV\n"
        "  lots Осколок 3 +15      — показать активные лоты на аукционе прямо сейчас\n"
        "  reload                  — принудительно обновить базу предметов\n"
        "  help / ?                — эта справка\n"
        "  0 / exit                — выход\n"
        "\nКачество: 0 обычный, 1 необычный (зел), 2 особый (син), "
        "3 редкий (роз), 4 исключительный (красн), 5 легендарный (желт).\n"
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="stalcraft_cli.py",
        description="CLI для анализа истории продаж и активных лотов аукциона STALCRAFT.",
    )
    parser.add_argument(
        "query",
        nargs="*",
        help="Разовый запрос, напр.: 50 Осколок 3 +15 (если не указан — запустится интерактивный режим).",
    )
    parser.add_argument(
        "--lots",
        action="store_true",
        help="Показать текущие активные лоты на аукционе вместо истории продаж.",
    )
    parser.add_argument(
        "-q", "--quality",
        type=str,
        default=None,
        help="Фильтр по качеству: 0-5 или название (напр. 'редкий', 'искл').",
    )
    parser.add_argument(
        "-p", "--ptn",
        type=int,
        default=None,
        help="Фильтр по заточке (0-15).",
    )
    parser.add_argument(
        "--csv",
        nargs="?",
        const="",
        default=None,
        metavar="FILE",
        help="Экспортировать результат в CSV (без пути — автоимя в папке exports/).",
    )
    parser.add_argument(
        "--delimiter",
        choices=[";", ","],
        default=";",
        help="Разделитель CSV (по умолчанию ';' — удобно для Excel в РФ).",
    )
    parser.add_argument(
        "--region",
        type=str,
        default=None,
        help="Регион API (ru, eu, na, sea). Переопределяет STALCRAFT_REGION.",
    )
    parser.add_argument(
        "--no-table",
        action="store_true",
        help="Не выводить полную таблицу продаж, показать только статистику.",
    )
    parser.add_argument(
        "--reload-cache",
        action="store_true",
        help="Принудительно перескачать кэш базы предметов.",
    )
    return parser


def _interactive_loop(session: AuctionSession, config: AppConfig) -> int:
    print(f"Регион: {config.region.upper()}. Предметов в базе: {len(session.catalog)}")
    print("Формат: [кол-во] <название> [качество] [+заточка] [--csv [файл]]")
    print("Пример: 50 Осколок 3 +15  |  lots Осколок 3  |  csv  |  help  |  0 - выход\n")

    while True:
        try:
            raw = input("> ").strip()
        except (KeyboardInterrupt, EOFError):
            print("\nВыход.")
            return 0

        if not raw:
            continue
        command = normalize_text(raw)
        if command in ("0", "exit", "quit", "q"):
            return 0
        if command in ("help", "?", "h"):
            _print_help()
            continue

        try:
            if command == "reload":
                session.catalog = ItemCatalog.load(config, session=session.client.session, categories=None, force_refresh=True)
                print(f"База обновлена. Предметов: {len(session.catalog)}\n")
                continue

            tokens = split_tokens(raw)
            command = normalize_text(tokens[0])
            if command in ("csv", "export"):
                session.export(Path(tokens[1]) if len(tokens) > 1 else None)
            elif command in ("lots", "лоты"):
                session.run(parse_lots_query(tokens[1:]))
            else:
                session.run(parse_interactive_query(tokens, max_count=config.max_count))
        except ValueError as exc:
            print(exc)
        except requests.HTTPError as exc:
            print(f"Ошибка API: {exc}")
        except (StalcraftAPIError, OSError) as exc:
            print(f"Ошибка: {exc}")


def _one_shot_query(args: argparse.Namespace, max_count: int) -> HistoryQuery | LotsQuery:
    text = " ".join(args.query)
    if args.lots:
        query = parse_lots_query(text)
    else:
        query = parse_interactive_query(text, max_count=max_count)

    quality = query.quality
    if args.quality is not None:
        quality = parse_quality_token(args.quality)
        if quality is None:
            raise ValueError(f"Неизвестное качество: {args.quality}")
    if args.ptn is not None and not 0 <= args.ptn <= 15:
        raise ValueError("Заточка (--ptn) должна быть от 0 до 15.")

    return replace(
        query,
        quality=quality,
        upgrade_level=args.ptn if args.ptn is not None else query.upgrade_level,
        export_csv=args.csv is not None or query.export_csv,
        csv_path=Path(args.csv) if args.csv else query.csv_path,
    )


def main(argv: list[str] | None = None, base_dir: Path | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    project_dir = base_dir or Path(__file__).resolve().parent.parent
    config = AppConfig.from_env(project_dir, region_override=args.region)

    try:
        config.validate()
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1

    try:
        query = _one_shot_query(args, config.max_count) if args.query else None
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2

    with StalcraftClient(config) as client:
        try:
            catalog = ItemCatalog.load(config, session=client.session, categories=None, force_refresh=args.reload_cache)
            session = AuctionSession(
                client, catalog, config.export_dir, args.delimiter,
                show_table=not args.no_table, use_color=enable_ansi_colors(),
            )
            if query is None:
                return _interactive_loop(session, config)
            session.run(query)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 2
        except requests.HTTPError as exc:
            print(f"Ошибка API: {exc}", file=sys.stderr)
            return 1
        except (StalcraftAPIError, OSError) as exc:
            print(f"Ошибка: {exc}", file=sys.stderr)
            return 1
    return 0
