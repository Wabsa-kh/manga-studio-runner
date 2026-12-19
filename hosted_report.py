"""Private localhost viewer for the current GitHub/Drive production checkpoint."""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import time

import requests

from hosted_job import DriveQueue, initialize_queue

ROOT = Path(__file__).resolve().parent
PORT = 8767
URL = f"http://127.0.0.1:{PORT}"


def copy_database(source, target):
    with closing(sqlite3.connect(source, timeout=12)) as current:
        with closing(sqlite3.connect(target, timeout=12)) as viewed:
            # Repeated full checkpoint refreshes otherwise accumulate a large
            # local WAL if the viewer remains open for days.
            viewed.execute("PRAGMA journal_size_limit=33554432")
            current.backup(viewed)
            _, frames, saved = viewed.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
            if frames == saved and frames > 0:
                viewed.execute("PRAGMA busy_timeout=1000")
                viewed.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def download(private, target):
    settings = json.loads((private / "connections.json").read_text(encoding="utf-8-sig"))["drives"]["2"]
    drive_config = Path(settings["config"]).read_text(encoding="utf-8-sig")
    key = (private / "hosted-key.bin").read_bytes()
    last_read = target.parent / "report-state.json"
    try:
        known = json.loads(last_read.read_text(encoding="utf-8")).get("checkpoint_md5")
    except (OSError, ValueError):
        known = None
    with TemporaryDirectory(prefix="studio-report-") as temp:
        folder = Path(temp)
        latest = folder / "current.sqlite"
        encrypted = folder / "current.aes"
        drive = DriveQueue(folder, drive_config, settings["remote"])
        listing = drive.run('lsjson',drive.target,'--stat','--hash',absent_ok=True)
        if listing is None:
            if known=='empty' and target.exists():
                return False
            initialize_queue(latest)
            verified = 'empty'
        else:
            current = {name.lower(): value.lower() for name,value in json.loads(listing).get('Hashes',{}).items()}.get('md5')
            if current and current==known and target.exists():
                return False
            drive.load(latest,key,encrypted)
            verified = hashlib.md5(encrypted.read_bytes()).hexdigest()
        copy_database(latest, target)
    candidate = last_read.with_suffix(".new")
    candidate.write_text(json.dumps({"fetched_utc": datetime.now(timezone.utc).isoformat(),
                                     "checkpoint_md5": verified}), encoding="utf-8")
    candidate.replace(last_read)
    return True


def view(private, auth, open_browser):
    account = ("operator", auth["password"])
    try:
        running = requests.get(URL + "/api/live", auth=account, timeout=2)
        if running.ok:
            if not running.json().get("health", {}).get("report_only"):
                raise RuntimeError("A production controller already occupies the report port.")
            if open_browser:
                import webbrowser
                webbrowser.open(URL)
            return
    except requests.RequestException:
        pass
    location = private / "reporting"
    location.mkdir(exist_ok=True)
    database = location / "viewer.sqlite"
    if not database.exists():
        initialize_queue(database)
    env = {**os.environ, "STUDIO_LOCAL_DB": str(database), "STUDIO_LOCAL_PORT": str(PORT),
           "STUDIO_OWNER_PID": str(os.getpid()), "STUDIO_OPERATOR_PASSWORD": auth["password"],
           "STUDIO_WORKER_TOKEN": auth["worker_token"], "STUDIO_REPORT_ONLY": "1"}
    server = subprocess.Popen(["node", "desktop_server.mjs"], cwd=ROOT, env=env)
    try:
        for _ in range(120):
            if server.poll() is not None:
                raise RuntimeError("Report viewer did not start.")
            try:
                ready = requests.get(URL + "/api/live", auth=account, timeout=2)
                if ready.ok and ready.json().get("health", {}).get("report_only"):
                    break
            except requests.RequestException:
                pass
            time.sleep(.5)
        else:
            raise RuntimeError("Report viewer did not start.")
        print("Manga Studio report at " + URL, flush=True)
        if open_browser:
            import webbrowser
            webbrowser.open(URL)
        while server.poll() is None:
            try:
                if download(private, database):
                    print("Hosted Drive report refreshed.", flush=True)
            except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
                print("Keeping the last verified report:", type(error).__name__, flush=True)
            for _ in range(48):
                if server.poll() is not None:
                    return
                time.sleep(5)
    finally:
        if server.poll() is None:
            server.terminate()
            server.wait(timeout=10)
