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
