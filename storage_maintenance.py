"""Record Drive capacity and cleanup eligibility without delaying production on a failed check."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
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

WORK_FILE = re.compile(
    r"(?:objects/[a-f0-9]{2}/[a-f0-9]{62}|renders/[a-f0-9]{2}/[a-f0-9]{64}\.mp4|"
    r"speech/[a-f0-9]{2}/[a-f0-9]{64}\.wav|alignment/[a-f0-9]{2}/[a-f0-9]{64}\.json|"
    r"(?:receipts|private-upload-receipts)/[a-f0-9]{64}\.json)"
)
ARCHIVE_INDEX = re.compile(r'[a-z0-9-]+/compilation\.json')
VIDEO_ID = re.compile(r'[A-Za-z0-9_-]+')


def refresh_release_library(drives):
    """Build a single private index, keeping video files on their verified Drives."""
    home = Drive(drives['2'], 'manga-studio-vnext')
    releases = {}
    for settings in drives.values():
        drive = Drive(settings, 'manga-studio-vnext')
        try:
            rows = json.loads(drive.run('lsjson',drive.root+'finished','--recursive','--files-only',
                                        '--include=*/compilation.json',timeout=60))
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            # Leave the previous complete index in place if any account is unreachable.
            try:
                drive.capacity()
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                return 'unavailable'
            # A Drive can be reachable while its export directory has never been created.
            continue
        for row in rows:
            path = row.get('Path','')
            if not ARCHIVE_INDEX.fullmatch(path):
                continue
            released = json.loads(drive.get('finished/'+path))
            final = released.get('final') or {}
            if not VIDEO_ID.fullmatch(final.get('drive_file_id') or ''):
                continue
            previous = releases.get(path)
            if previous and previous['final']['drive_file_id'] != final['drive_file_id']:
                return 'conflicting_release_indexes'
            releases[path] = released
    if not releases:
        return 'no_verified_releases'
    lines = ['Manga Studio finished videos', '']
    for release in sorted(releases.values(), key=lambda row: row['title'].casefold()):
        lines.append(release['title'].replace('\n',' '))
        for label, video in [('Full compilation',release['final']),
                             *((f"Part {part['part']:02}",part) for part in release.get('parts',[]))]:
            file_id = video.get('drive_file_id') or ''
            youtube_id = video.get('youtube_id') or ''
            if VIDEO_ID.fullmatch(file_id):
                lines.append(f'{label} · https://drive.google.com/file/d/{file_id}/view')
            if VIDEO_ID.fullmatch(youtube_id):
                lines.append(f'{label} (private YouTube) · https://www.youtube.com/watch?v={youtube_id}')
        lines.append('')
    with TemporaryDirectory(prefix='studio-release-library-') as temp:
        file = Path(temp) / 'Video library.txt'
        file.write_text('\n'.join(lines),encoding='utf-8')
        home.run('copyto',str(file),home.root+'finished/'+file.name,'--checksum',timeout=90)
        if home.get('finished/'+file.name)!=file.read_bytes():
            raise ValueError('The release library index could not be verified.')
    return 'updated'


def idle_workspace_cleanup(queue, drives, checkpoint=None):
    """Bounded orphan collection after all release and production work has settled."""
    with closing(sqlite3.connect(queue, timeout=8)) as db:
        active = db.execute("""SELECT 1 FROM task WHERE
          (state NOT IN ('done','omitted','archived') AND NOT (kind='colab_discover' AND state='queued' AND attempts=0))
          OR (kind IN ('archive_catalog','colab_discover') AND state='done' AND NOT EXISTS(
            SELECT 1 FROM control WHERE name='retirement:'||task.id AND json_extract(value,'$.final_verified')=1))
          LIMIT 1""").fetchone()
        if active:
            return {"state": "production_or_release_active", "drives": []}
        references = {digest for row in db.execute("SELECT payload,result FROM task UNION ALL SELECT value,NULL FROM control WHERE name LIKE 'retirement:%'")
                      for value in row if value for digest in re.findall(r'[a-f0-9]{64}',value)}
    if checkpoint:
        checkpoint()
    cutoff = datetime.now(timezone.utc) - timedelta(days=7)
    results = []
    seen_ids = set()
    with TemporaryDirectory(prefix="studio-idle-cleanup-") as temp:
        for slot, settings in sorted(drives.items(), key=lambda item: int(item[0])):
            drive = Drive(settings, 'manga-studio-vnext')
            try:
                filters = [f'--include=/{folder}/**' for folder in
                           ('objects','renders','speech','alignment','receipts','private-upload-receipts')]
                listing = json.loads(drive.run('lsjson',drive.root,'--recursive','--files-only',*filters,timeout=90))
                selected = []
                for item in listing:
                    path, file_id = item.get('Path',''), item.get('ID','')
                    if not file_id or file_id in seen_ids or not WORK_FILE.fullmatch(path):
                        continue
                    filename = path.rsplit('/',1)[-1].split('.',1)[0]
                    digest = path.split('/')[1]+filename if path.startswith('objects/') else filename
                    if digest in references or not item.get('ModTime') or datetime.fromisoformat(item['ModTime']) >= cutoff:
                        continue
                    selected.append(item)
                    seen_ids.add(file_id)
                if selected and checkpoint:
                    # An interrupted batch can be inventoried and retried from the Drive listing.
                    names = Path(temp) / 'orphan-files.txt'
                    names.write_text(''.join(item['Path']+'\n' for item in selected),encoding='ascii')
                    drive.run('delete',drive.root,'--files-from-raw',str(names),'--no-traverse',
                              '--drive-use-trash=false','--max-delete',str(len(selected)),'--tpslimit','4',timeout=1200)
                results.append({'slot':int(slot),'state':'applied' if checkpoint else 'planned',
                                'count':len(selected),'bytes':sum(max(0,item['Size']) for item in selected)})
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                results.append({'slot':int(slot),'state':'unavailable'})
    return {'state':'applied' if checkpoint else 'planned','drives':results}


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
    workspace = idle_workspace_cleanup(queue, drives, checkpoint)
    library = 'read_only'
    if checkpoint and '2' in drives:
        try:
            library = refresh_release_library(drives)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            library = 'unavailable'
        with ThreadPoolExecutor(max_workers=4) as pool:
            slots = list(pool.map(capacity, sorted(drives.items())))
    return {"checked_utc": datetime.now(timezone.utc).isoformat(), "drives": slots, "plan": plan,
            "workspace":workspace, "library":library}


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
