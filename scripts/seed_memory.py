"""Install the built-in method library into the memory store.

    python scripts/seed_memory.py --verify   # validate the file, write nothing
    python scripts/seed_memory.py            # fill in entries that are missing
    python scripts/seed_memory.py --force    # ignore the IPC_MEMORY_SEED switch

Seeding is idempotent: an entry that already exists under the same id is never
rewritten, so this is safe to run on every deploy.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.memory.memory_seed import SEED_SOURCE, load_seed_entries, seed_builtin_memories  # noqa: E402


def _summary(entries: list[dict]) -> dict:
    counts: dict[str, int] = {}
    for entry in entries:
        counts[entry["category"]] = counts.get(entry["category"], 0) + 1
    return {"entries": len(entries), "by_category": counts}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="ignore the IPC_MEMORY_SEED switch")
    parser.add_argument("--verify", action="store_true", help="validate the seed file and exit")
    args = parser.parse_args(argv)

    entries = load_seed_entries()
    summary = _summary(entries)
    if args.verify:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    from backend.memory.memory_store import MemoryStore
    from backend.persistence.database import Database

    store = MemoryStore(Database().configure()).configure()
    inserted = seed_builtin_memories(store, force=args.force)
    print(
        json.dumps(
            {**summary, "inserted": inserted, "builtin_total": store.count(SEED_SOURCE), "total": store.count()},
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
