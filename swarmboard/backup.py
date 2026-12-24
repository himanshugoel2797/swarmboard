"""Backup and restore for swarmboard: SQLite DB + artifact storage together."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tarfile
from datetime import datetime, timezone
from typing import Any


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _dir_size(path: str) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def backup(db_path: str, storage_dir: str, backup_dir: str, keep: int = 14) -> dict[str, Any]:
    """Create a timestamped backup directory with a consistent DB copy and storage tarball."""
    if not os.path.isfile(db_path):
        raise FileNotFoundError(f"database not found: {db_path}")
    os.makedirs(backup_dir, exist_ok=True)
    try:
        os.chmod(backup_dir, 0o700)
    except OSError:
        pass
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    dest = os.path.join(backup_dir, f"swarmboard-{stamp}")
    suffix = 2
    while os.path.exists(dest):
        dest = os.path.join(backup_dir, f"swarmboard-{stamp}-{suffix}")
        suffix += 1
    tmp = dest + ".tmp"
    os.makedirs(tmp, mode=0o700)

    db_dest = os.path.join(tmp, "swarmboard.db")
    src = sqlite3.connect(db_path, timeout=30)
    dst = sqlite3.connect(db_dest)
    try:
        src.backup(dst)
        dst.execute("PRAGMA journal_mode=DELETE")
        dst.commit()
        integrity = dst.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        dst.close()
        src.close()
    if integrity != "ok":
        shutil.rmtree(tmp, ignore_errors=True)
        raise RuntimeError(f"backup database failed integrity_check: {integrity}")
    try:
        os.chmod(db_dest, 0o600)
    except OSError:
        pass

    storage_tar = os.path.join(tmp, "storage.tar.gz")
    has_storage = bool(storage_dir and os.path.isdir(storage_dir) and os.listdir(storage_dir))
    if has_storage:
        with tarfile.open(storage_tar, "w:gz") as tf:
            tf.add(storage_dir, arcname=".")
        try:
            os.chmod(storage_tar, 0o600)
        except OSError:
            pass

    manifest = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "database": {
            "file": "swarmboard.db",
            "size_bytes": os.path.getsize(db_dest),
            "sha256": _sha256_file(db_dest),
        },
        "storage": {
            "included": has_storage,
            "file": "storage.tar.gz" if has_storage else None,
            "size_bytes": os.path.getsize(storage_tar) if has_storage else 0,
            "sha256": _sha256_file(storage_tar) if has_storage else None,
            "source_files_bytes": _dir_size(storage_dir) if has_storage else 0,
        },
        "integrity_check": integrity,
    }
    manifest_path = os.path.join(tmp, "manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2, sort_keys=True)
        fh.write("\n")
    try:
        os.chmod(manifest_path, 0o600)
    except OSError:
        pass
    os.replace(tmp, dest)

    # Retention: keep the newest `keep` backup directories.
    backups = sorted(
        name for name in os.listdir(backup_dir) if name.startswith("swarmboard-") and os.path.isdir(os.path.join(backup_dir, name))
    )
    pruned = []
    for old in backups[: max(0, len(backups) - int(keep))]:
        old_path = os.path.join(backup_dir, old)
        shutil.rmtree(old_path, ignore_errors=True)
        pruned.append(old_path)
    return {"backup": dest, "manifest": manifest, "pruned": pruned}


def restore(backup_path: str, db_path: str, storage_dir: str, force: bool = False) -> dict[str, Any]:
    """Restore a backup directory created by backup() into db_path/storage_dir."""
    backup_path = os.path.abspath(backup_path)
    manifest_path = os.path.join(backup_path, "manifest.json")
    db_src = os.path.join(backup_path, "swarmboard.db")
    if not os.path.isfile(manifest_path) or not os.path.isfile(db_src):
        raise FileNotFoundError(f"not a swarmboard backup directory: {backup_path}")
    if os.path.exists(db_path) and not force:
        raise FileExistsError(f"target database exists: {db_path} (use force=True/--force to overwrite)")
    with open(manifest_path, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
    if _sha256_file(db_src) != manifest["database"]["sha256"]:
        raise RuntimeError("backup database sha256 mismatch")
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    # Remove stale WAL/SHM files for a clean restore.
    for suffix in ("-wal", "-shm"):
        stale = db_path + suffix
        if os.path.exists(stale):
            os.remove(stale)
    tmp_db = db_path + ".restore.tmp"
    shutil.copyfile(db_src, tmp_db)
    os.replace(tmp_db, db_path)

    storage_restored = False
    storage_info = manifest.get("storage") or {}
    if storage_info.get("included"):
        tar_path = os.path.join(backup_path, "storage.tar.gz")
        if not os.path.isfile(tar_path) or _sha256_file(tar_path) != storage_info.get("sha256"):
            raise RuntimeError("backup storage tarball missing or sha256 mismatch")
        os.makedirs(storage_dir, exist_ok=True)
        if force:
            # Replace existing artifact storage contents when forcing.
            for name in os.listdir(storage_dir):
                p = os.path.join(storage_dir, name)
                if os.path.isdir(p):
                    shutil.rmtree(p)
                else:
                    os.remove(p)
        with tarfile.open(tar_path, "r:gz") as tf:
            tf.extractall(storage_dir)
        storage_restored = True

    conn = sqlite3.connect(db_path)
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        conn.close()
    if integrity != "ok":
        raise RuntimeError(f"restored database failed integrity_check: {integrity}")
    return {
        "database": db_path,
        "storage": storage_dir if storage_restored else None,
        "integrity_check": integrity,
        "manifest": manifest,
    }
