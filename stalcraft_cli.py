#!/usr/bin/env python3
"""Точка входа CLI для анализа аукциона STALCRAFT."""
from __future__ import annotations

import sys
from pathlib import Path

from stalcraft.cli import main

if __name__ == "__main__":
    sys.exit(main(base_dir=Path(__file__).resolve().parent))
