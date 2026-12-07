"""Record Drive capacity and cleanup eligibility without delaying production on a failed check."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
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
    r"(?:receipts|private-upload-receipts)/[a-f0-9]{64}\.json|"
    r"desktop-backups/queue-weekday-[0-6]\.sqlite\.aes|"
    r"maintenance/legacy-manifests/[a-f0-9]{64}\.tar\.xz)"
)
ARCHIVE_INDEX = re.compile(r'[a-z0-9-]+/compilation\.json')
VIDEO_ID = re.compile(r'[A-Za-z0-9_-]+')


def alignment_still_needed(db):
    return db.execute("""SELECT 1 FROM task t WHERE kind IN ('render_written','render_legacy') AND state<>'archived'
        AND ((state<>'done' AND NOT EXISTS(SELECT 1 FROM project_task WHERE task_id=t.id)) OR EXISTS(
          SELECT 1 FROM project_task p WHERE p.task_id=t.id AND NOT EXISTS(
            SELECT 1 FROM control WHERE name='retirement:'||p.project
              AND json_array_length(value,'$.release_parts')>0))) LIMIT 1""").fetchone() is not None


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


def idle_workspace_cleanup(queue, drives, checkpoint=None, *, finalization_only=False, apply=False):
    """Bounded orphan collection after all release and production work has settled."""
    with closing(sqlite3.connect(queue, timeout=8)) as db:
        active = db.execute("""SELECT 1 FROM task WHERE
          (state NOT IN ('done','omitted','archived') AND NOT (kind='colab_discover' AND state='queued' AND attempts=0))
          OR (?=0 AND kind IN ('archive_catalog','colab_discover') AND state='done' AND NOT EXISTS(
            SELECT 1 FROM control WHERE name='retirement:'||task.id AND json_extract(value,'$.final_verified')=1))
          LIMIT 1""", (int(finalization_only),)).fetchone()
        if active and not finalization_only:
            return {"state": "production_or_release_active", "drives": []}
        references = {digest for row in db.execute("""SELECT payload,result FROM task UNION ALL
                      SELECT value,NULL FROM control WHERE name LIKE 'retirement:%' OR name LIKE 'archived-release:%'""")
                      for value in row if value for digest in re.findall(r'[a-f0-9]{64}',value)}
        references.update(hashlib.sha256(task.encode()).hexdigest() for task, in db.execute(
            "SELECT id FROM task WHERE kind IN ('colab_discover','colab_download','colab_upscale','render_written','render_legacy')"))
        unfinished_release = db.execute("""SELECT 1 FROM task WHERE kind IN ('archive_catalog','colab_discover') AND state='done'
          AND NOT EXISTS(SELECT 1 FROM control WHERE name='retirement:'||task.id AND json_extract(value,'$.final_verified')=1) LIMIT 1""").fetchone()
        alignment_in_use = alignment_still_needed(db)
    if checkpoint:
        checkpoint()
    apply = apply or bool(checkpoint)
    fully_idle = not active and not unfinished_release
    cutoff = datetime.now(timezone.utc) - timedelta(days=0 if fully_idle else 1 if finalization_only else 7)
    results = []
    seen_ids = set()
    categories = ('objects','renders','speech','receipts','private-upload-receipts')
    if fully_idle or finalization_only:
        categories += ('desktop-backups','maintenance')
    if fully_idle or (finalization_only and not alignment_in_use):
        categories += ('alignment',)
    with TemporaryDirectory(prefix="studio-idle-cleanup-") as temp:
        for slot, settings in sorted(drives.items(), key=lambda item: int(item[0])):
            drive = Drive(settings, 'manga-studio-vnext')
            try:
                filters = [f'--include=/{folder}/**' for folder in categories]
                listing = json.loads(drive.run('lsjson',drive.root,'--recursive','--files-only',*filters,timeout=90))
                selected = []
                for item in listing:
                    path, file_id = item.get('Path',''), item.get('ID','')
                    if (not file_id or file_id in seen_ids or not WORK_FILE.fullmatch(path)
                            or path.split('/',1)[0] not in categories):
                        continue
                    filename = path.rsplit('/',1)[-1].split('.',1)[0]
                    digest = path.split('/')[1]+filename if path.startswith('objects/') else filename
                    if digest in references or not item.get('ModTime') or datetime.fromisoformat(item['ModTime']) >= cutoff:
                        continue
                    selected.append(item)
                    seen_ids.add(file_id)
                if selected and apply:
                    # An interrupted batch can be inventoried and retried from the Drive listing.
                    names = Path(temp) / 'orphan-files.txt'
                    names.write_text(''.join(item['Path']+'\n' for item in selected),encoding='ascii')
                    drive.run('delete',drive.root,'--files-from-raw',str(names),'--no-traverse',
                              '--drive-use-trash=false','--max-delete',str(len(selected)),'--tpslimit','4',timeout=1200)
                    print(f"Removed {len(selected)} unreferenced workspace files from Drive {int(slot)}.",flush=True)
                results.append({'slot':int(slot),'state':'applied' if apply else 'planned',
                                'count':len(selected),'bytes':sum(max(0,item['Size']) for item in selected)})
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                results.append({'slot':int(slot),'state':'unavailable'})
    return {'state':'applied' if apply else 'planned','drives':results}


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
    try:
        protected, active_titles, chapters = queue_protections(queue, drives, part_one=True)
    except ValueError:
        # The original Part 1 receipt is removed when that title is retired.
        # Approved unread titles can still be cleaned without that old receipt.
        protected, active_titles, chapters = queue_protections(queue, drives, part_one=False)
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


def compact_legacy_history(queue, drive, *, apply=False, objects=False):
    """Remove expired legacy snapshots and collect objects no saved snapshot can reach."""
    with closing(sqlite3.connect(queue,timeout=8)) as db:
        busy = db.execute("""SELECT 1 FROM task WHERE kind IN ('render_legacy','assemble_legacy')
          AND state NOT IN ('done','archived','omitted') UNION ALL
          SELECT 1 FROM control WHERE name='storage_cleanup_pending' LIMIT 1""").fetchone()
        if busy:
            return {'state':'legacy_work_active'}
        pinned = {digest for row in db.execute("SELECT payload,result FROM task UNION ALL SELECT value,NULL FROM control")
                  for raw in row if raw for digest in re.findall(r'[a-f0-9]{64}',raw)}
    pointers, manifests = load_manifests(drive)
    retained = pinned | set(pointers.values())
    cutoff = datetime.now(timezone.utc)-timedelta(days=7)
    items = json.loads(drive.run('lsjson',drive.root+'manifests','--files-only','--no-mimetype',timeout=90))
    obsolete = [item for item in items if re.fullmatch(r'[a-f0-9]{64}\.json',item.get('Path',''))
                and item['Path'][:-5] not in retained and item.get('ModTime')
                and datetime.fromisoformat(item['ModTime'])<cutoff]
    report = {'state':'planned','count':len(obsolete),'bytes':sum(item['Size'] for item in obsolete)}
    if objects:
        removed = {item['Path'] for item in obsolete}
        referenced = pinned | {row['sha256'] for manifest in manifests.values() for row in manifest['files']}
        for item in items:
            name = item.get('Path','')
            if name not in removed and name[:-5] not in pointers.values() and re.fullmatch(r'[a-f0-9]{64}\.json',name):
                referenced.update(row['sha256'] for row in load_manifest(drive,name[:-5])['files'])
        items = json.loads(drive.run('lsjson',drive.root+'objects','--recursive','--files-only','--no-mimetype',timeout=120))
        unreferenced = sorted((item for item in items if re.fullmatch(r'[a-f0-9]{2}/[a-f0-9]{62}',item.get('Path',''))
                               and item['Path'].replace('/','') not in referenced and item.get('ModTime')
                               and datetime.fromisoformat(item['ModTime'])<cutoff),key=lambda item:-item['Size'])
        report.update(orphan_count=len(unreferenced),orphan_bytes=sum(item['Size'] for item in unreferenced))
    else:
        unreferenced = []
    if apply and (obsolete or unreferenced):
        with TemporaryDirectory(prefix='studio-legacy-history-') as tmp:
            names = Path(tmp)/'obsolete-files.txt'
            for folder, selected in (('manifests',obsolete),('objects',unreferenced)):
                for start in range(0,len(selected),500):
                    current = {name:json.loads(drive.get(f'refs/{name}.json'))['manifest_sha256'] for name in pointers}
                    if current!=pointers:
                        return {**report,'state':'archive_changed'}
                    batch = selected[start:start+500]
                    if all(item.get('ID') for item in batch):
                        try:
                            drive.delete_listed_files([item['ID'] for item in batch])
                        except (ImportError,KeyError):
                            names.write_text(''.join(item['Path']+'\n' for item in batch),encoding='ascii')
                            drive.run('delete',drive.root+folder,'--files-from-raw',str(names),'--no-traverse',
                                      '--drive-use-trash=false','--max-delete',str(len(batch)),'--tpslimit','6',timeout=450)
                    else:
                        raise ValueError('Drive did not identify every file in the cleanup batch.')
                    print(f'Removed {len(batch)} obsolete legacy {folder} ({sum(item["Size"] for item in batch)/1024**3:.2f} GiB).',flush=True)
        report['state']='applied'
    return report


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
    workspace = idle_workspace_cleanup(queue, drives, checkpoint,
                                       finalization_only=os.environ.get('STUDIO_FINALIZE_ONLY')=='1')
    history = {'state':'unavailable'}
    if '1' in drives:
        try:
            history = compact_legacy_history(queue, Drive(drives['1'],'manga-studio'), apply=bool(checkpoint),
                                             objects=bool(checkpoint))
        except (OSError,ValueError,RuntimeError,subprocess.SubprocessError):
            history = {'state':'unavailable'}
    library = 'read_only'
    if checkpoint and '2' in drives:
        try:
            library = refresh_release_library(drives)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            library = 'unavailable'
        with ThreadPoolExecutor(max_workers=4) as pool:
            slots = list(pool.map(capacity, sorted(drives.items())))
    return {"checked_utc": datetime.now(timezone.utc).isoformat(), "drives": slots, "plan": plan,
            "workspace":workspace, "library":library,"legacy_history":history}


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


def purge_idle_workspaces(queue, checkpoint, *, release_finished=False):
    """Remove the reserved VNext storage roots after their final release and cleanup."""
    with closing(sqlite3.connect(queue,timeout=8)) as db, db:
        if db.execute("""SELECT 1 FROM task WHERE kind IN ('archive_catalog','colab_discover')
              OR state NOT IN ('done','archived','omitted') LIMIT 1""").fetchone():
            return False
        if db.execute("SELECT 1 FROM control WHERE name LIKE 'archived-release:%' LIMIT 1").fetchone():
            return False
        requested = db.execute("SELECT 1 FROM control WHERE name='idle_storage_cleanup'").fetchone()
        if not (release_finished or requested):
            return False
        db.execute("INSERT OR IGNORE INTO control(name,value) VALUES('idle_storage_cleanup','1')")
    checkpoint()

    def root_id(drive):
        listing = json.loads(drive.run('lsjson',drive.remote,'--dirs-only','--no-modtime',timeout=60))
        matches = [item.get('ID') for item in listing if item.get('IsDir') and item.get('Path')=='manga-studio-vnext']
        if len(matches)>1 or (matches and not matches[0]):
            raise ValueError('The reserved Studio folder could not be identified uniquely.')
        return matches[0] if matches else None

    with TemporaryDirectory(prefix='studio-idle-workspaces-') as temp:
        drives = {}
        for slot in (1,*configured_slots()[1]):
            suffix = '' if slot==1 else f'_{slot}'
            config = os.environ.get('MANGA_RCLONE_CONFIG'+suffix)
            remote = 'gdrive:' if slot==1 else os.environ.get('MANGA_DRIVE_REMOTE'+suffix)
            if config and remote and re.fullmatch(r'[A-Za-z0-9_. -]+:',remote):
                path = Path(temp)/f'drive-{slot}.conf'
                path.write_text(config,encoding='utf-8')
                path.chmod(0o600)
                drives[slot] = Drive({'config':str(path),'remote':remote},'manga-studio-vnext')
        primary = drives[2]
        primary_id = root_id(primary)
        seen = {primary_id}
        for slot in [*(slot for slot in drives if slot!=2),2]:
            drive = drives[slot]
            identifier = root_id(drive)
            if not identifier or (slot!=2 and identifier in seen):
                continue
            path = drive.remote+'manga-studio-vnext'
            if root_id(drive)!=identifier:
                raise ValueError('Drive folder identity changed before idle cleanup.')
            drive.run('purge',path,'--drive-use-trash=false',timeout=180)
            if slot!=2 and root_id(drive) is not None:
                raise RuntimeError('A Studio workspace folder is still present.')
            seen.add(identifier)
    print('The idle Studio workspaces and queue checkpoint were removed.',flush=True)
    return True
