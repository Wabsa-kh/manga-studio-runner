"""Record Drive capacity and cleanup eligibility without delaying production on a failed check."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from tempfile import TemporaryDirectory

from drive_retention import (Drive, load_manifest, load_manifests, plan_cleanup, prepare_manifests,
                             queue_protections, trash_prepared)
from hosted_resources import configured_slots, DRIVE_RESERVE


def trim_legacy(queue, drive, drives, unread, free, checkpoint):
    with closing(sqlite3.connect(queue, timeout=8)) as db:
        pending = db.execute("SELECT value FROM control WHERE name='storage_cleanup_pending'").fetchone()
        active = db.execute("""SELECT 1 FROM task WHERE kind IN ('render_legacy','assemble_legacy')
          AND state NOT IN ('done','omitted','archived') LIMIT 1""").fetchone()
    if active:
        return {"state": "legacy_work_active"}
    old_plan = json.loads(pending[0]) if pending else None
    if old_plan:
        pointers = old_plan["source_pointers"]
        manifests = {name: load_manifest(drive, digest) for name,digest in pointers.items()}
    else:
        pointers, manifests = load_manifests(drive)
    protected, active_titles, chapters = queue_protections(queue, drives, part_one=True)
    selected, compacted = plan_cleanup(manifests, unread, protected, active_titles, chapters)
    summary = {"state": "planned", "count": len(selected), "bytes": sum(item["bytes"] for item in selected.values())}
    if old_plan and selected!=old_plan["selected"]:
        return {**summary, "state": "selection_changed"}
    if not selected:
        return {**summary, "state": "nothing_eligible"}
    if not old_plan and (free or 0)<32*1024**2:
        return {**summary, "state": "blocked_drive_full"}
    if checkpoint is None:
        return summary

    with TemporaryDirectory(prefix="legacy-drive-trash-") as temp:
        work = Path(temp)
        if old_plan:
            plan = old_plan
        else:
            replacements = prepare_manifests(drive, compacted, work)
            plan = {"state": "archive_prepared", "source_pointers": pointers, "new_pointers": replacements,
                    "selected": selected, "objects": list(selected.values())}

        def persist():
            with closing(sqlite3.connect(queue, timeout=8)) as db, db:
                if plan["state"]=="trashed":
                    db.execute("DELETE FROM control WHERE name='storage_cleanup_pending'")
                else:
                    db.execute("INSERT OR REPLACE INTO control(name,value) VALUES('storage_cleanup_pending',?)",
                               (json.dumps(plan),))
            checkpoint()

        persist()
        trash_prepared(drive, plan, work, persist, timeout=210)
    return {**summary, "state": "trashed"}


def review_storage(queue, drives, unread, checkpoint=None):
    def capacity(entry):
        slot, settings = entry
        try:
            totals = Drive(settings, "manga-studio-vnext").capacity()
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            return {"slot": int(slot), "state": "unavailable"}
        free = totals.get("free")
        state = "unavailable" if free is None else "low" if free<DRIVE_RESERVE else "ready"
        return {"slot": int(slot), "state": state, **totals}

    with ThreadPoolExecutor(max_workers=4) as pool:
        slots = list(pool.map(capacity, sorted(drives.items())))
    plan = {"state": "unavailable"}
    if "1" in drives and unread:
        try:
            drive = Drive(drives["1"], "manga-studio")
            free = next((slot.get("free") for slot in slots if slot["slot"]==1), None)
            plan = trim_legacy(queue, drive, drives, unread, free, checkpoint)
        except (KeyError, ValueError, OSError, RuntimeError, sqlite3.Error, subprocess.SubprocessError):
            with closing(sqlite3.connect(queue, timeout=8)) as db:
                saved = db.execute("SELECT 1 FROM control WHERE name='storage_cleanup_pending'").fetchone()
            plan = {"state": "cleanup_interrupted" if saved else "needs_verified_archive"}
    return {"checked_utc": datetime.now(timezone.utc).isoformat(), "drives": slots, "plan": plan}


def record_storage(queue, checkpoint=None):
    unread = os.environ.get("STUDIO_LEGACY_RETENTION_UNREAD", "").split()
    if not all(re.fullmatch(r"[0-9a-f]{12}", title) for title in unread):
        raise ValueError("Storage retention needs exact archive IDs.")
    with TemporaryDirectory(prefix="studio-drive-audit-") as temp:
        drives = {}
        for slot in (1, *configured_slots()[1]):
            suffix = "" if slot==1 else f"_{slot}"
            config = os.environ.get("MANGA_RCLONE_CONFIG"+suffix)
            remote = "gdrive:" if slot==1 else os.environ.get("MANGA_DRIVE_REMOTE"+suffix)
            if config and remote:
                path = Path(temp)/f"drive-{slot}.conf"
                path.write_text(config, encoding="utf-8")
                path.chmod(0o600)
                drives[str(slot)] = {"config": str(path), "remote": remote}
        audit = review_storage(queue, drives, unread, checkpoint)
    with closing(sqlite3.connect(queue, timeout=8)) as db, db:
        db.execute("INSERT OR REPLACE INTO control(name,value) VALUES('storage_audit',?)", (json.dumps(audit),))
    return audit
