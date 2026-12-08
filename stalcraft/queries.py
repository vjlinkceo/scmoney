"""Разбор пользовательских запросов истории и активных лотов."""
from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path

from .models import HistoryQuery, parse_quality_token


DEFAULT_COUNT = 50
_UPGRADE_RE = re.compile(r"^\+(\d{1,2})$")


@dataclass(frozen=True)
class LotsQuery:
    item_query: str
    quality: int | None = None
    upgrade_level: int | None = None
    export_csv: bool = False
    csv_path: Path | None = None


def split_tokens(text: str) -> list[str]:
    try:
        lexer = shlex.shlex(text, posix=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        if os.name == "nt":
            lexer.escape = ""
        return list(lexer)
    except ValueError:
        return text.split()


def _extract_flags(tokens: list[str]) -> tuple[list[str], int | None, bool, Path | None]:
    """Выделяет +заточку и --csv [путь] из списка токенов."""
    remaining: list[str] = []
    upgrade_level: int | None = None
    export_csv = False
    csv_path: Path | None = None

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        if low in ("--csv", "-c"):
            export_csv = True
            if i + 1 < len(tokens) and not tokens[i + 1].startswith("-"):
                csv_path = Path(tokens[i + 1])
                i += 2
                continue
            i += 1
            continue

        if low.startswith("--csv="):
            export_csv = True
            raw_path = tok.split("=", 1)[1].strip()
            if raw_path:
                csv_path = Path(raw_path)
            i += 1
            continue

        m = _UPGRADE_RE.match(tok)
        if m:
            lvl = int(m.group(1))
            if not 0 <= lvl <= 15:
                raise ValueError("Заточка должна быть в диапазоне от +0 до +15.")
            upgrade_level = lvl
            i += 1
            continue

        remaining.append(tok)
        i += 1

    return remaining, upgrade_level, export_csv, csv_path


def _split_name_and_quality(tokens: list[str]) -> tuple[str, int | None]:
    if not tokens:
        raise ValueError("Укажите название предмета.")

    quality: int | None = None
    name_tokens = list(tokens)

    if len(name_tokens) >= 2:
        last = name_tokens[-1]
        quality = parse_quality_token(last)
        if quality is not None:
            name_tokens.pop()
        elif last.isdigit():
            raise ValueError("Качество должно быть цифрой от 0 до 5 (или словом, напр. 'редкий').")

    item_query = " ".join(name_tokens).strip()
    if not item_query:
        raise ValueError("Укажите название предмета.")
    return item_query, quality


def parse_interactive_query(text: str | list[str], max_count: int = 1000) -> HistoryQuery:
    """Разбирает строку вида '50 Осколок 3 +15 --csv' или 'Осколок редкий'."""
    tokens = split_tokens(text) if isinstance(text, str) else text
    if not tokens:
        raise ValueError("Пустой запрос.")

    tokens, upgrade_level, export_csv, csv_path = _extract_flags(tokens)
    if not tokens:
        raise ValueError("Формат: [количество] <название> [качество] [+заточка] [--csv [файл]]")

    if tokens[0].isdigit():
        count = int(tokens[0])
        if not 1 <= count <= max_count:
            raise ValueError(f"Количество должно быть от 1 до {max_count}.")
        rest = tokens[1:]
    else:
        count = DEFAULT_COUNT
        rest = tokens

    item_query, quality = _split_name_and_quality(rest)
    return HistoryQuery(
        count=count,
        item_query=item_query,
        quality=quality,
        upgrade_level=upgrade_level,
        export_csv=export_csv,
        csv_path=csv_path,
    )


def parse_lots_query(text: str | list[str]) -> LotsQuery:
    """Разбирает аргументы команды 'lots <название> [качество] [+заточка] [--csv [файл]]'."""
    tokens = split_tokens(text) if isinstance(text, str) else text
    tokens, upgrade_level, export_csv, csv_path = _extract_flags(tokens)
    item_query, quality = _split_name_and_quality(tokens)
    return LotsQuery(
        item_query=item_query,
        quality=quality,
        upgrade_level=upgrade_level,
        export_csv=export_csv,
        csv_path=csv_path,
    )
