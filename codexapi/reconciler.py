from __future__ import annotations

import argparse

from .config import load_settings
from .token_pool import TokenPool


def main() -> int:
    parser = argparse.ArgumentParser(description="Reconcile codexapi token states")
    parser.add_argument("--sync", action="store_true", help="Re-import token files before releasing cooldowns")
    args = parser.parse_args()

    settings = load_settings()
    pool = TokenPool(settings.db_path)

    imported = skipped = 0
    if args.sync:
        imported, skipped = pool.import_directory(settings.tokens_dir)

    released = pool.release_ready_tokens()
    summary = pool.summarize()

    print(
        f"imported={imported} skipped={skipped} released={released} "
        f"healthy={summary.get('healthy', 0)} cooldown_short={summary.get('cooldown_short', 0)} "
        f"cooldown_long={summary.get('cooldown_long', 0)} broken={summary.get('broken', 0)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
