from __future__ import annotations

import argparse
import sys

from .config import load_settings
from .token_pool import TokenPool


def main() -> int:
    parser = argparse.ArgumentParser(description="Import auth.json files into the codexapi SQLite pool")
    parser.add_argument("--tokens-dir", default=None, help="Directory containing auth.json files")
    parser.add_argument("--db-path", default=None, help="SQLite DB path")
    args = parser.parse_args()

    settings = load_settings()
    if args.tokens_dir:
        settings.tokens_dir = settings.tokens_dir.__class__(args.tokens_dir).expanduser()
    if args.db_path:
        settings.db_path = settings.db_path.__class__(args.db_path).expanduser()

    pool = TokenPool(settings.db_path)
    imported, skipped = pool.import_directory(settings.tokens_dir)
    print(f"imported={imported} skipped={skipped} db={settings.db_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
