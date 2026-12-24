#!/usr/bin/env python3
"""Daily online SQLite backup for swarmboard (safe with WAL mode)."""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import datetime, timezone


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Back up the swarmboard SQLite database")
    parser.add_argument("--db", default="/var/lib/swarmboard/swarmboard.db")
    parser.add_argument("--backup-dir", default="/var/backups/swarmboard")
    parser.add_argument("--keep", type=int, default=14)
    args = parser.parse_args(argv)

    if not os.path.isfile(args.db):
        print(f"error: database not found: {args.db}", file=sys.stderr)
        return 1
    os.makedirs(args.backup_dir, exist_ok=True)
    os.chmod(args.backup_dir, 0o700)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    dest = os.path.join(args.backup_dir, f"swarmboard-{stamp}.db")
    tmp = dest + ".tmp"
    src = sqlite3.connect(args.db, timeout=30)
    dst = sqlite3.connect(tmp)
    try:
        src.backup(dst)
        dst.execute("PRAGMA journal_mode=DELETE")
        dst.commit()
    finally:
        dst.close()
        src.close()
    os.chmod(tmp, 0o600)
    os.replace(tmp, dest)
    print(f"backup written: {dest} ({os.path.getsize(dest)} bytes)")

    backups = sorted(
        f for f in os.listdir(args.backup_dir) if f.startswith("swarmboard-") and f.endswith(".db")
    )
    for old in backups[: max(0, len(backups) - args.keep)]:
        path = os.path.join(args.backup_dir, old)
        try:
            os.remove(path)
            print(f"pruned old backup: {path}")
        except OSError as exc:
            print(f"warning: could not prune {path}: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
