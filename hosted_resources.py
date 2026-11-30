"""Choose registered accounts for new hosted production jobs."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from animevideo_upscale import ANIME_UPSCALE
from cloud_media import Archive, MediaBlocked
from editorial import DEFAULT_EDITORIAL

HOSTED_SLOTS = tuple(range(2, 9))
DRIVE_RESERVE = 2 * 1024**3


def configured_slots():
    colab = [slot for slot in HOSTED_SLOTS if os.environ.get(f"COLAB_ADC_JSON_{slot}")]
    drives = [slot for slot in HOSTED_SLOTS if os.environ.get(f"MANGA_RCLONE_CONFIG_{slot}") and
              os.environ.get(f"MANGA_DRIVE_REMOTE_{slot}")]
    return colab, drives


def balance_upscale_queue(queue, slots):
    """Give queued production batches any registered GPU that is not cooling down."""
    if not slots:
        return
    with closing(sqlite3.connect(queue, timeout=8)) as db, db:
        holds = {int(name.rsplit(':',1)[-1]) for name, in db.execute("SELECT name FROM control "
            "WHERE name LIKE 'colab-gpu:%' AND CAST(value AS INTEGER)>unixepoch()")}
        available = [slot for slot in slots if slot not in holds]
        load = dict(db.execute("SELECT json_extract(payload,'$.colab_slot'),count(*) FROM task "
            "WHERE kind='colab_upscale' AND state='running' GROUP BY 1"))
        db.execute("""UPDATE task SET payload=json_set(payload,'$.upscale_profiles',json(?))
            WHERE kind IN ('archive_catalog','colab_discover') AND json_extract(payload,'$.production')=1
            AND json_array_length(payload,'$.upscale_profiles')>0
            AND json_extract(payload,'$.upscale_profiles')<>json(?)""",(json.dumps(slots),json.dumps(slots)))
        db.execute("""UPDATE task SET priority=5 WHERE kind='colab_upscale' AND state='queued' AND priority>5
            AND EXISTS(SELECT 1 FROM dependency d JOIN task render ON render.id=d.task_id
                WHERE d.prerequisite=task.id AND render.kind='render_written' AND render.state='queued')""")
        batches = db.execute("""SELECT id,payload FROM task WHERE kind='colab_upscale' AND state='queued'
            AND json_array_length(payload,'$.upscale_profiles')>0 ORDER BY priority,due,id""").fetchall()
        changes=[]
        for task,raw in batches:
            spec=json.loads(raw)
            slot=spec['colab_slot']
            pool_changed=spec['upscale_profiles']!=slots
            if available and (pool_changed or slot not in available):
                slot=min(available,key=lambda candidate:(load.get(candidate,0),candidate))
            elif slot not in slots:
                slot=slots[0]
            load[slot]=load.get(slot,0)+1
            if pool_changed or slot!=spec['colab_slot']:
                spec.update(upscale_profiles=slots,colab_slot=slot,failed_colab_slots=[])
                changes.append((json.dumps(spec),task))
        db.executemany("UPDATE task SET payload=? WHERE id=? AND state='queued'",changes)


def place_intake(options, queue):
    payload = dict(options)
    payload["editorial"] = {**DEFAULT_EDITORIAL,**payload.get("editorial",{})}
    colab, drives = configured_slots()
    if not colab or not drives:
        raise ValueError("Connect at least one Colab account and one production Drive.")

    with closing(sqlite3.connect(queue, timeout=8)) as db:
        load = dict(db.execute("""
            SELECT json_extract(payload,'$.colab_slot'), count(*) FROM task
            WHERE kind IN ('colab_download','colab_discover','colab_upscale')
              AND state IN ('queued','running') GROUP BY 1
        """))
        existing = db.execute("""
            SELECT payload FROM task WHERE kind='colab_discover'
              AND json_extract(payload,'$.url')=? ORDER BY updated LIMIT 1
        """, (payload.get("url"),)).fetchone()
    if existing:
        # Preserve stable media addresses and task IDs on accidental resubmission.
        return json.loads(existing[0])

    selected = payload.get("colab_slot")
    if selected == 0:
        downloaders = sorted(colab, key=lambda slot: (load.get(slot, 0), slot))
        payload["colab_slot"] = downloaders[0]
        payload["download_profiles"] = downloaders
    elif selected not in colab:
        raise ValueError("The selected download account is not registered.")
    else:
        payload["download_profiles"] = [selected]

    if payload.get("upscale_profiles") == "auto":
        payload["upscale_profiles"] = sorted(colab, key=lambda slot: (load.get(slot, 0), slot))
    elif any(slot not in colab for slot in payload.get("upscale_profiles", [])):
        raise ValueError("One of the upscale accounts is not registered.")
    if payload.get("upscale_profiles"):
        payload.setdefault("upscale_model",ANIME_UPSCALE)

    if payload.get("drive_slot") == 0:
        def space(slot):
            try:
                with TemporaryDirectory(prefix="studio-intake-") as folder:
                    return slot, Archive(Path(folder), slot).free() or 0
            except (MediaBlocked, OSError, ValueError):
                return slot, 0

        with ThreadPoolExecutor(max_workers=min(4, len(drives))) as pool:
            capacities = list(pool.map(space, drives))
        slot, free = max(capacities, key=lambda entry: (entry[1], -entry[0]))
        if free < DRIVE_RESERVE:
            raise ValueError("No reachable production Drive has at least 2 GiB free.")
        payload["drive_slot"] = slot
    elif payload.get("drive_slot") not in drives:
        raise ValueError("The selected production Drive is not registered.")
    return payload
