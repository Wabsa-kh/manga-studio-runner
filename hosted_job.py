"""Run a bounded GitHub production session from the private Drive queue."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import base64
import configparser
import gzip
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

import requests
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from desktop_backup import HEADER, decrypt
from desktop_projects import assign_projects
from drive_errors import transient_drive_error
from cloud_colab import RENDER_KINDS, RENDER_UNAVAILABLE
from cloud_keys import KEY_SWEEP_EXHAUSTED, READER_COOLDOWN, reader_retry_delay
from cloud_media import MediaBlocked
from hosted_resources import apply_upscale_mode, balance_upscale_queue, configured_slots, place_intake

ROOT = Path(__file__).resolve().parent
OBJECT = "manga-studio-vnext/hosted-production/queue.sqlite.aes"
PORT = 8767
URL = f"http://127.0.0.1:{PORT}"
SCHEMA = ROOT / "cloud/schema.sql"
OPERATOR_COMMANDS = {"pause", "stage", "project", "project-editorial", "project-settings", "project-upscale", "cleanup-project", "retire-project", "retire-archive", "task-control", "retry-media", "queue"}


def initialize_queue(path):
    with closing(sqlite3.connect(path,timeout=8)) as db:
        db.executescript(SCHEMA.read_text(encoding='utf-8'))


def apply_queue_command(raw, cloud, password, queue, save_state=None):
    command = json.loads(raw)
    action = command.get("action")
    payload = command.get("payload")
    if action not in OPERATOR_COMMANDS or not isinstance(payload, dict):
        raise ValueError("Unknown production queue command.")
    if action == "queue" and payload.get("kind") != "colab_discover":
        raise ValueError("Only manga intake can be submitted from the hosted controls.")
    if action == "task-control" and payload.get("action") == "retry-writer":
        with closing(sqlite3.connect(queue, timeout=8)) as db, db:
            changed = db.execute("""UPDATE task SET state='queued',attempts=0,due=unixepoch(),
                updated=unixepoch(),worker=NULL,lease=NULL,expires=NULL,progress=0,
                payload=json_set(payload,'$.prefer_evidence_writer',json('true'))
                WHERE id=? AND kind='write_unit' AND state='review' AND updated<=unixepoch()-600
                  AND json_extract(result,'$.reason') LIKE 'Writer acceptance is unknown%'
                  AND (SELECT count(*) FROM request_usage WHERE task_id=task.id AND status='unknown')=2
                  AND NOT EXISTS(SELECT 1 FROM request_usage WHERE task_id=task.id AND settled IS NULL)
                  AND NOT EXISTS(SELECT 1 FROM event WHERE task_id=task.id AND action IN ('writer_operator_retry','generation_timeout_recovery'))""",
                (payload.get("id"),)).rowcount
            if changed != 1:
                raise ValueError("The writer is no longer eligible for an operator retry.")
            db.execute("INSERT INTO event(task_id,action,at,detail) VALUES(?,'writer_operator_retry',unixepoch(),'{}')",
                       (payload["id"],))
        print("Hosted writer retry queued. Previous request receipts were preserved.", flush=True)
        return
    if action == "task-control" and payload.get("action") == "retry-reader":
        ids = payload.get("ids")
        if not isinstance(ids, list) or not 1 <= len(ids) <= 20 or not all(isinstance(item, str) for item in ids):
            raise ValueError("Select up to 20 reviewed reader tasks.")
        with closing(sqlite3.connect(queue, timeout=8)) as db, db:
            changed = db.executemany("""UPDATE task SET state='queued',attempts=0,due=0,
                updated=unixepoch(),worker=NULL,lease=NULL,expires=NULL,progress=0,
                payload=json_set(payload,'$.prefer_alternate_reader',json('true'))
                WHERE id=? AND kind='read_page' AND state='review' AND updated<=unixepoch()-600
                  AND ((json_extract(result,'$.reason') LIKE 'Provider acceptance is unknown%'
                        AND (SELECT count(*) FROM request_usage WHERE task_id=task.id AND status='unknown')=2)
                       OR (json_extract(result,'$.reason')='Worker error: TimeoutExpired'
                           AND NOT EXISTS(SELECT 1 FROM request_usage WHERE task_id=task.id)))
                  AND NOT EXISTS(SELECT 1 FROM request_usage WHERE task_id=task.id AND settled IS NULL)
                  AND NOT EXISTS(SELECT 1 FROM event WHERE task_id=task.id AND action IN ('reader_operator_retry','generation_timeout_recovery'))""",
                [(item,) for item in ids]).rowcount
            if changed != len(ids):
                raise ValueError("One or more reader tasks are no longer eligible for this retry.")
            db.executemany("INSERT INTO event(task_id,action,at,detail) VALUES(?,'reader_operator_retry',unixepoch(),'{}')",
                           [(item,) for item in ids])
        print(f"Hosted reader retries queued for {changed} pages. Previous request receipts were preserved.", flush=True)
        return
    if action == "cleanup-project":
        from project_retention import cleanup_project

        report=cleanup_project(queue,payload["id"],payload.get("plan"),save_state)
        print(f"Project cleanup {report['state']}: {report['count']} files, {report['bytes']/1024**3:.2f} GiB.",flush=True)
        return
    if action == "retire-project":
        from project_retirement import retire

        if save_state is None or payload.get("keep_finished") is not True:
            raise ValueError("A verified checkpoint and confirmation to preserve final videos are required.")
        retire(queue,payload["id"],save_state,purge_working=True,
               force_cleanup=payload.get("force_cleanup") is True, deadline=time.time()+5*60*60)
        return
    if action == 'retire-archive':
        from project_retirement import retire_archived_release

        if save_state is None:
            raise ValueError('A verified checkpoint is required before clearing Drive copies.')
        slug = payload.get('slug','')
        if not isinstance(slug,str) or not re.fullmatch(r'[a-z0-9-]{1,160}',slug):
            raise ValueError('Select an exact Studio archive folder.')
        if payload.get('queue_only') is True:
            with closing(sqlite3.connect(queue,timeout=8)) as db, db:
                db.execute("INSERT OR IGNORE INTO control(name,value) VALUES(?,'{}')",('archived-release:'+slug,))
            save_state()
            print('Archived compilation queued.',flush=True)
        else:
            retire_archived_release(queue,slug,save_state,time.time()+5*60*60)
        return
    if action == "queue":
        spec = {**payload["payload"], "colab_slot": 0, "drive_slot": 0,
                "upscale_profiles": "auto" if payload["payload"].get("upscaling",True) else [], "production": True}
        payload["payload"] = place_intake(spec, queue)
    if action in {"project-settings","project-upscale"} and payload.get("upscaling") is True:
        payload["upscale_profiles"] = configured_slots()[0]
    cloud("/api/" + action, payload, operator=password)
    if action=="project-settings" and payload.get("retry_storage") is True:
        with closing(sqlite3.connect(queue,timeout=8)) as db, db:
            db.execute("""UPDATE task SET state='queued',attempts=0,due=unixepoch(),updated=unixepoch()
                WHERE kind='assemble_written' AND state IN ('queued','review')
                AND json_extract(payload,'$.series')=?
                AND (json_extract(result,'$.reason') LIKE 'Registered output Drives are full or unavailable%'
                     OR json_extract(result,'$.reason') LIKE 'Reachable output Drives lack the space%'
                     OR json_extract(result,'$.reason') LIKE 'Drive capacity could not be verified%')""",(payload["id"],))
    if action in {"project-settings","project-upscale"} and "upscaling" in payload:
        assign_projects(queue)
        apply_upscale_mode(queue,payload["id"])
    print(f"Hosted queue command applied: {action}.", flush=True)


def snapshot(database, target, key, resume=False):
    copy = target.with_name("snapshot-copy.sqlite")
    with closing(sqlite3.connect(database, timeout=20)) as source, closing(sqlite3.connect(copy)) as dest:
        source.backup(dest)
        if resume:
            dest.execute("UPDATE control SET value='0' WHERE name='paused'")
            dest.commit()
        if dest.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("Queue snapshot did not pass SQLite verification.")
    nonce = secrets.token_bytes(12)
    target.write_bytes(HEADER + nonce + AESGCM(key).encrypt(nonce, gzip.compress(copy.read_bytes()), HEADER))
    copy.unlink()


class CheckpointUnavailable(RuntimeError):
    """A checkpoint could not be confirmed on Drive."""


class DriveQueue:
    def __init__(self, directory, drive_config, remote):
        from workers import rclone_path
        executable = rclone_path()
        if not executable:
            raise RuntimeError("The Drive client is unavailable.")
        path = directory / "drive.conf"
        path.write_text(drive_config, encoding="utf-8")
        path.chmod(0o600)
        self.config = path
        self.remote = remote.removesuffix(":")
        self.command = [str(executable), "--config", str(path)]
        if not remote.endswith(":"):raise ValueError("A bare Drive remote is required for the hosted queue.")
        self.target = remote + OBJECT

    def run(self, *args, absent_ok=False):
        refreshed = False
        for attempt in range(4):
            try:
                proc = subprocess.run([*self.command, *map(str,args), "--retries", "2",
                                       "--contimeout", "15s", "--timeout", "30s"],
                                      capture_output=True, timeout=90)
            except subprocess.TimeoutExpired:
                if attempt == 3:
                    raise CheckpointUnavailable("Hosted queue Drive transfer timed out.") from None
                print("Queue Drive transfer timed out. Retrying.", flush=True)
                time.sleep((8, 20, 45)[attempt])
                continue
            error = proc.stderr.decode(errors="replace").lower()
            if (not refreshed and proc.returncode and "401" in error
                    and "invalid authentication credentials" in error and self.refresh_access_token()):
                refreshed = True
                continue
            if proc.returncode and transient_drive_error(error):
                if attempt == 3:
                    raise CheckpointUnavailable("Hosted queue Drive request limit persisted after retries.")
                print("Queue Drive request limit reached. Retrying.", flush=True)
                time.sleep((8, 20, 45)[attempt])
                continue
            break
        if proc.returncode:
            if absent_ok and any(reason in error for reason in ('file not found','object not found','directory not found',"doesn't exist")):
                return None
            raise CheckpointUnavailable("Hosted queue Drive transfer could not be verified.")
        return proc.stdout

    def refresh_access_token(self):
        config=configparser.ConfigParser(interpolation=None)
        try:
            config.read(self.config,encoding="utf-8")
            token=json.loads(config[self.remote]["token"])
            if not token.get("refresh_token"):
                return False
            token["expiry"]="2000-01-01T00:00:00Z"
            config[self.remote]["token"]=json.dumps(token)
            with self.config.open("w",encoding="utf-8") as file:
                config.write(file)
        except (KeyError, OSError, ValueError, configparser.Error):
            return False
        return True

    def save(self, encrypted, initial=False):
        self.run("copyto", encrypted, self.target, "--checksum",
                 *(["--immutable"] if initial else []))
        listing = json.loads(self.run("lsjson", self.target, "--stat", "--hash"))
        hashes = {k.lower():v.lower() for k,v in listing.get("Hashes",{}).items()}
        if hashes.get("md5") != hashlib.md5(encrypted.read_bytes()).hexdigest():
            raise CheckpointUnavailable("Hosted queue checkpoint checksum mismatch.")
        print("Private queue checkpoint verified.", flush=True)

    def load(self, path, key, encrypted, retry=False):
        delays = (0, 8, 20) if retry else (0,)
        for attempt, delay in enumerate(delays, 1):
            if delay:
                time.sleep(delay)
            try:
                self.run("copyto", self.target, encrypted, "--multi-thread-streams", "0")
            except CheckpointUnavailable:
                if attempt == len(delays):
                    raise
                print(f"Checkpoint restore attempt {attempt} failed. Retrying Drive.", flush=True)
            else:
                break
        path.write_bytes(decrypt(encrypted.read_bytes(), key))
        with closing(sqlite3.connect(path)) as db:
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("Hosted checkpoint is damaged.")
            db.executescript(SCHEMA.read_text(encoding="utf-8"))


def seed(database, key_file, config_file):
    cfg = json.loads(config_file.read_text(encoding="utf-8-sig"))["drives"]["2"]
    with closing(sqlite3.connect(database, timeout=10)) as db:
        if db.execute("SELECT value FROM control WHERE name='paused'").fetchone()[0] != "1":
            raise ValueError("Pause the desktop queue before moving ownership.")
        if db.execute("SELECT 1 FROM task WHERE state='running' AND expires>unixepoch() LIMIT 1").fetchone():
            raise ValueError("Wait for active tasks to commit before moving ownership.")
    with TemporaryDirectory() as temp:
        path = Path(temp)
        drive = DriveQueue(path, Path(cfg["config"]).read_text(encoding="utf-8-sig"), cfg["remote"])
        encrypted = path / "queue.aes"
        snapshot(database, encrypted, key_file.read_bytes(), resume=True)
        drive.save(encrypted, initial=True)


def report(database):
    with closing(sqlite3.connect(database, timeout=12)) as db:
        lines = ["## Manga Studio production", "",
                 "Checkpoint recorded " + datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"), ""]
        projects = db.execute("""SELECT p.id,json_extract(p.payload,'$.title'),c.value
          FROM task p LEFT JOIN control c ON c.name='project:'||p.id
          WHERE p.kind='archive_catalog'""").fetchall()
        for project,title,state in projects:
            lines.append(f"### {title or 'Manga'}" + (" (paused)" if state=="paused" else ""))
            work = db.execute("""SELECT t.kind,t.state,count(*) FROM project_task p
              JOIN task t ON p.task_id=t.id WHERE p.project=? GROUP BY t.kind,t.state""",(project,)).fetchall()
            for kind in ("read_page","write_unit","tts","render_written","assemble_written","publish_private"):
                data = [(status,count) for group,status,count in work if group==kind]
                if data:
                    lines.append("- " + kind.replace("_"," ").capitalize() + " â€” " +
                                 ", ".join(f"{n} {state}" for state,n in data))
            lines.append("")
        parts = db.execute("SELECT id,result FROM task WHERE state='done' AND kind IN ('assemble_legacy','assemble_written')").fetchall()
        lines.extend(["### Completed videos",""])
        for id,raw in parts:
            part=json.loads(raw)
            name=part.get("title") or ("7th Time Loop" if ":5263eb4241b5:" in id else "Manga")
            drive_id=part.get("drive_file_id") or ""
            if drive_id and all(c.isascii() and (c.isalnum() or c in "_-") for c in drive_id):
                uploaded=db.execute("SELECT json_extract(result,'$.youtube_id') FROM task WHERE id=? AND state='done'",
                                    ("publish:"+part.get("sha256",""),)).fetchone()
                youtube=uploaded[0] if uploaded else ""
                suffix=f" · [Private YouTube](https://www.youtube.com/watch?v={youtube})" if youtube and all(c.isascii() and (c.isalnum() or c in "_-") for c in youtube) else ""
                lines.append(f"- [{name} {part['part']}](https://drive.google.com/file/d/{drive_id}/view)"+suffix)
        if not parts:
            lines.append("No assembled videos yet.")
        pending=db.execute("""SELECT DISTINCT json_extract(result,'$.reason') FROM task
          WHERE state IN ('queued','review') AND result IS NOT NULL AND json_extract(result,'$.reason') IS NOT NULL LIMIT 6""").fetchall()
        if pending:
            lines.extend(["","### Current holds",""])
            lines.extend("- " + str(reason).replace(chr(10)," ")[:240] for (reason,) in pending)
        storage=db.execute("SELECT value FROM control WHERE name='storage_audit'").fetchone()
        if storage:
            audit=json.loads(storage[0])
            lines.extend(["", "### Drive storage", "", f"Checked {audit['checked_utc']}"])
            for slot in audit['drives']:
                lines.append(f"- Drive {slot['slot']} · {slot['free']/1024**3:.2f} GiB free"
                             if 'free' in slot else f"- Drive {slot['slot']} · unreachable")
            plan=audit['plan']
            if 'count' in plan:
                lines.append(f"- Legacy cleanup · {plan['count']} files · {plan['bytes']/1024**3:.2f} GiB · "
                             f"{plan['state'].replace('_',' ')}")
            for slot in audit.get('workspace',{}).get('drives',[]):
                if slot.get('count'):
                    lines.append(f"- Drive {slot['slot']} workspace · {slot['count']} unused files · "
                                 f"{slot['bytes']/1024**3:.2f} GiB · {slot['state']}")
            history = audit.get('legacy_history',{})
            if 'count' in history:
                removed = history['bytes']+history.get('orphan_bytes',0)
                files = history['count']+history.get('orphan_count',0)
                lines.append(f"- Legacy snapshot and object cleanup · {files} files · {removed/1024**3:.2f} GiB · "
                             f"{history['state'].replace('_',' ')}")
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            Path(summary).write_text("\n".join(lines)+"\n",encoding="utf-8")
        else:
            print("\n".join(lines),flush=True)


def pending_soon(database, cutoff, suspended=()):
    with closing(sqlite3.connect(database, timeout=10)) as db:
        return db.execute("""SELECT 1 FROM task t WHERE (
          (t.state='queued' AND t.attempts<3 AND t.due>unixepoch() AND t.due<=?)
          OR (t.state='running' AND t.attempts<3 AND t.expires>unixepoch() AND t.expires<=?
            AND t.kind IN ('render_written','render_legacy','assemble_written','assemble_legacy','publish_private')
            AND NOT EXISTS(SELECT 1 FROM request_usage u WHERE u.task_id=t.id AND u.settled IS NULL))
          OR (t.state='review' AND t.kind IN ('read_page','write_unit','tts')
            AND t.updated+600>unixepoch() AND t.updated+600<=?
            AND (json_extract(t.result,'$.reason') LIKE '%acceptance is unknown%'
                 OR json_extract(t.result,'$.error')='Lease expired repeatedly')
            AND ((SELECT count(*) FROM request_usage u WHERE u.task_id=t.id AND
                  (u.status='unknown' OR u.settled IS NULL))=1
              OR (t.kind IN ('read_page','write_unit')
                  AND (SELECT count(*) FROM request_usage u WHERE u.task_id=t.id AND u.status='unknown' AND u.settled IS NOT NULL)=2
                  AND NOT EXISTS(SELECT 1 FROM request_usage u WHERE u.task_id=t.id AND u.settled IS NULL)
                  AND NOT EXISTS(SELECT 1 FROM event WHERE task_id=t.id AND action IN
                    ('generation_timeout_recovery','reader_operator_retry','writer_operator_retry'))))))
          AND t.kind NOT IN (SELECT value FROM json_each(?))
          AND NOT EXISTS(SELECT 1 FROM control WHERE name IN ('paused','stage:'||t.kind) AND value='1')
          AND (NOT EXISTS(SELECT 1 FROM project_task WHERE task_id=t.id)
            OR EXISTS(SELECT 1 FROM project_task p WHERE p.task_id=t.id AND NOT EXISTS(
             SELECT 1 FROM control WHERE name='project:'||p.project AND value IN ('paused','archived'))))
          AND NOT EXISTS(SELECT 1 FROM dependency d JOIN task p ON p.id=d.prerequisite
           WHERE d.task_id=t.id AND p.state!='done' AND NOT (
            t.kind IN ('write_unit','render_written') AND p.kind='read_page' AND p.state='omitted')
           AND NOT (t.kind='write_unit' AND p.kind='read_page' AND p.state='review'
             AND p.id NOT IN (SELECT value FROM json_each(t.payload,'$.readings'))
             AND EXISTS(SELECT 1 FROM event WHERE task_id=p.id AND action='source_transfer_retry_v1')))
          LIMIT 1""",(int(cutoff),int(cutoff),int(cutoff),json.dumps(sorted(suspended)))).fetchone() is not None


def blocked_work_summary(database):
    """Explain remaining work rather than describing a blocked queue as idle."""
    with closing(sqlite3.connect(database,timeout=8)) as db:
        pending=db.execute("SELECT count(*) FROM task WHERE state='queued'").fetchone()[0]
        holds=db.execute("""SELECT t.kind,json_extract(t.payload,'$.unit'),json_extract(t.payload,'$.page_id'),
          coalesce(json_extract(t.result,'$.reason'),'Review required'),
          (SELECT count(*) FROM dependency d JOIN task q ON q.id=d.task_id
            WHERE d.prerequisite=t.id AND q.state='queued')
          FROM task t WHERE state='review' LIMIT 12""").fetchall()
        if not pending and not holds:
            return
        print(f"Remaining queue: {pending} queued; {len(holds)} review holds shown.",flush=True)
        for kind,unit,page,reason,dependents in holds:
            print(f"Blocked: {kind} {unit or page or ''} ({dependents} queued dependents) — {str(reason)[:220]}",flush=True)


def productive_count(database):
    with closing(sqlite3.connect(database, timeout=8)) as db:
        return db.execute("""
            SELECT count(*) FROM task WHERE state IN ('done','omitted')
              AND kind IN ('colab_discover','colab_download','colab_upscale','read_page','write_editorial',
                           'write_unit','tts','render_written','assemble_written','render_legacy','assemble_legacy','publish_private')
        """).fetchone()[0]


def checkpoint(drive, queue, encrypted, key):
    snapshot(queue,encrypted,key)
    try:
        drive.save(encrypted)
    except CheckpointUnavailable as error:
        print(f"Checkpoint pending. {error} Retrying while the session remains active.", flush=True)
        return time.time()+30
    report(queue)
    return time.time()+240


def stop_worker(process, force=False):
    if os.name=="posix":
        try:
            os.killpg(process.pid,signal.SIGKILL if force else signal.SIGTERM)
        except ProcessLookupError:
            pass
    elif force:
        process.kill()
    else:
        process.terminate()


def choose_colab_slot(slots, failed, active):
    return next((slot for slot in slots if slot not in active and slot not in failed),0)


def continuation_work(database, available):
    if not available:
        return False
    with closing(sqlite3.connect(database, timeout=8)) as db:
        return db.execute("""
          SELECT 1 FROM task t WHERE t.kind IN (SELECT value FROM json_each(?))
            AND t.attempts<3
            AND ((t.state='queued' AND t.due<=unixepoch()+60)
              OR (t.state='running' AND t.expires<=unixepoch()+150))
            AND NOT EXISTS(SELECT 1 FROM control WHERE name IN ('paused','stage:'||t.kind) AND value='1')
            AND (NOT EXISTS(SELECT 1 FROM project_task WHERE task_id=t.id)
              OR EXISTS(SELECT 1 FROM project_task q WHERE q.task_id=t.id AND NOT EXISTS(
                SELECT 1 FROM control WHERE name='project:'||q.project AND value IN ('paused','archived'))))
            AND NOT EXISTS(SELECT 1 FROM dependency d JOIN task p ON p.id=d.prerequisite
              WHERE d.task_id=t.id AND p.state<>'done' AND NOT (
                t.kind IN ('write_unit','render_written') AND p.kind='read_page' AND p.state='omitted')
           AND NOT (t.kind='write_unit' AND p.kind='read_page' AND p.state='review'
             AND p.id NOT IN (SELECT value FROM json_each(t.payload,'$.readings'))
             AND EXISTS(SELECT 1 FROM event WHERE task_id=p.id AND action='source_transfer_retry_v1')))
            AND NOT EXISTS(SELECT 1 FROM request_usage u WHERE u.task_id=t.id AND u.settled IS NULL)
          LIMIT 1
        """,(json.dumps(sorted(available)),)).fetchone() is not None


def hosted(minutes):
    finalization_deadline = time.time()+5*60*60
    key=base64.b64decode(os.environ["STUDIO_HOSTED_BACKUP_KEY"],validate=True)
    with TemporaryDirectory(prefix="hosted-manga-") as temp:
        folder=Path(temp)
        queue=folder/"queue.sqlite"
        encrypted=folder/"queue.aes"
        drive=DriveQueue(folder,os.environ["MANGA_RCLONE_CONFIG_2"],os.environ["MANGA_DRIVE_REMOTE_2"])
        command = os.environ.get('STUDIO_QUEUE_COMMAND')
        existing = drive.run('lsjson',drive.target,'--stat',absent_ok=True)
        if existing is None:
            if command and json.loads(command).get('action')=='queue':
                initialize_queue(queue)
            else:
                print('No production queue exists. Nothing was written to Drive.',flush=True)
                return
        else:
            drive.load(queue,key,encrypted,retry=True)
        if os.environ.get('STUDIO_CHECKPOINT_CHECK') == '1':
            print('Private queue restored and verified without writes.',flush=True)
            return
        initial_done=productive_count(queue)
        env={**os.environ,"STUDIO_URL":URL,"STUDIO_LOCAL_DB":str(queue),"STUDIO_LOCAL_PORT":str(PORT),
             "STUDIO_OWNER_PID":str(os.getpid())}
        os.environ.update(env)
        from cloud_runner import cloud
        from cloud_production import prepare_editorial_defaults, queue_private_exports, reconcile, recover_known_holds, upgrade_unstarted_upscaling, parallel_writer_context
        from project_retirement import clean_materialized_project, next_finished_project, retire, retire_archived_release, save_release_plans
        stop_at=time.time()+minutes*60
        finish_video_at=stop_at+(30*60 if minutes>=20 else 0)-45
        renders = RENDER_KINDS
        groups = {"reading": {"read_page", "probe", "transcribe"}, "writing": {"write_unit"},
                  "presentation": {"write_editorial"},
                  "speech": {"tts"}, "render-1": renders, "render-2": renders,
                  "assembly": {"assemble_written", "assemble_legacy"}}
        auto_publish=bool(os.environ.get("YOUTUBE_TOKEN_JSON") and os.environ.get("YOUTUBE_CHANNEL_ID"))
        for stage, kind, count in (("reading", "read_page", 4), ("writing", "write_unit", 3), ("speech", "tts", 4)):
            for number in range(2, count+1):
                groups[f"{stage}-{number}"] = {kind}
        if auto_publish:
            groups["publishing"]={"publish_private"}
        core_count = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
        colab_render = os.environ.get("STUDIO_RENDER_BACKEND", "colab")=="colab"
        colab_slots=configured_slots()[0] if shutil.which("colab") else []
        if colab_render:
            for number in range(3, len(colab_slots)+1):
                groups[f"render-{number}"] = renders
        if (colab_render and len(colab_slots)<2) or (not colab_render and core_count<2):
            groups.pop("render-2")
        render_groups={name for name in groups if name.startswith("render-")}
        media_groups = render_groups | {"assembly"} | ({"publishing"} if auto_publish else set())
        gpu_tool = shutil.which("nvidia-smi")
        gpu = ""
        if gpu_tool:
            try:
                gpu = subprocess.run([gpu_tool,"-L"],capture_output=True,text=True,timeout=5).stdout.strip()
            except (OSError,subprocess.TimeoutExpired):
                gpu = "check unavailable"
        print(f"GitHub host: {core_count} shared vCPUs, GPU detected: {gpu or 'none'}. "
              f"Render backend: {'Colab T4 with CPU fallback' if colab_render else 'GitHub CPU'}; "
              f"{min(len(render_groups),len(colab_slots)) if colab_render else len(render_groups)} render slots.",flush=True)
        print(f"Production window: {minutes} min. Active video jobs get up to "
              f"{30 if minutes>=20 else 0} extra minutes to finish and checkpoint.", flush=True)
        for slot in colab_slots:
            groups[f"colab-{slot}"]={"colab_discover","colab_download","colab_upscale"}
        server=subprocess.Popen(["node","desktop_server.mjs"],cwd=ROOT,env=env)
        children={}
        attempted={}
        reader_restarts={}
        reader_retry_at={}
        observed_exits={}
        suspended_groups=set()
        failed_render_profiles=set()
        worker_profiles={}
        last_progress=0
        end_reason=None
        released_project = False
        finalize_only = os.environ.get("STUDIO_FINALIZE_ONLY")=="1"
        try:
            for _ in range(30):
                try:
                    if requests.get(URL+"/",auth=("operator",env["STUDIO_OPERATOR_PASSWORD"]),timeout=2).ok:break
                except requests.RequestException:
                    pass
                time.sleep(1)
            else:raise RuntimeError("Hosted controller did not start.")
            command=os.environ.get("STUDIO_QUEUE_COMMAND")
            if command:
                def save_state():
                    snapshot(queue,encrypted,key)
                    for attempt, delay in enumerate((0, 15, 45), 1):
                        if delay:
                            time.sleep(delay)
                        try:
                            drive.save(encrypted)
                            return
                        except CheckpointUnavailable:
                            if attempt == 3:
                                raise
                            print("Queue command checkpoint unavailable. Retrying Drive.", flush=True)

                apply_queue_command(command,cloud,env["STUDIO_OPERATOR_PASSWORD"],queue,save_state)
            if os.environ.get("STUDIO_CONTROL_ONLY")=="1":
                return
            assign_projects(queue)
            prepare_editorial_defaults(queue)
            upgraded = upgrade_unstarted_upscaling(queue)
            if upgraded:
                print(f"Set the new 4× upscale preset for {upgraded} unstarted projects.",flush=True)
            next_checkpoint=0
            last_plan=0
            if finalize_only:
                end_reason="release and storage maintenance only"
            while not finalize_only and time.time()<stop_at-180:
                now=time.time()
                if now-last_plan>=45:
                    assign_projects(queue)
                    restored = recover_known_holds(queue)
                    if restored:
                        print(f"Recovered {restored} production tasks from known failures.",flush=True)
                    balance_upscale_queue(queue, colab_slots)
                    save_release_plans(queue, reconcile(cloud))
                    parallel_writer_context(queue)
                    assign_projects(queue)
                    if auto_publish and queue_private_exports(queue):
                        assign_projects(queue)
                    last_plan=now
                if now>=next_checkpoint:
                    next_checkpoint=checkpoint(drive,queue,encrypted,key)
                now=time.time()
                if now>=stop_at-180:
                    end_reason="production time limit"
                    break
                for group,process in children.items():
                    status=process.poll()
                    if status==RENDER_UNAVAILABLE and group in worker_profiles:
                        slot=worker_profiles.pop(group)
                        failed_render_profiles.add(slot)
                        print(f"Colab slot {slot} could not render. Keeping the clip queued and trying other slots.",flush=True)
                    if status==READER_COOLDOWN and observed_exits.get(group) is not process:
                        observed_exits[group]=process
                        sweeps=reader_restarts.get(group,0)+1
                        reader_restarts[group]=sweeps
                        delay=reader_retry_delay(sweeps,group)
                        if delay is None:
                            suspended_groups.add(group)
                            print(f"Stage {group} still blocked after cooldown retries; keeping its work.",flush=True)
                        else:
                            reader_retry_at[group]=now+delay
                            print(f"Stage {group} hit a temporary reader hold; will recheck in {delay}s.",flush=True)
                    if status==KEY_SWEEP_EXHAUSTED and group not in suspended_groups:
                        suspended_groups.add(group)
                        print(f"Stage {group} exhausted its eligible keys; keeping its work for the next run.",flush=True)
                if colab_render and not (set(colab_slots)-failed_render_profiles) and not render_groups<=suspended_groups:
                    colab_render=False
                    for name in tuple(render_groups):
                        if name not in ("render-1", "render-2"):
                            suspended_groups.add(name)
                    if core_count>=2:
                        groups["render-2"]=renders
                        render_groups.add("render-2")
                        media_groups.add("render-2")
                    print("Colab render slots are unavailable. Continuing on GitHub CPU.",flush=True)
                active_profiles={slot for name,slot in worker_profiles.items() if children[name].poll() is None}
                remaining=set().union(*(kinds for group,kinds in groups.items() if group not in suspended_groups))
                suspended=set().union(*groups.values())-remaining
                ready=[row for row in cloud("/worker/ready",{})["kinds"] if row["kind"] in remaining]
                busy=False
                renders_ready = sum(row["count"] for row in ready if row["kind"] in renders)
                assembly_ready = any(row["kind"] in groups["assembly"] for row in ready)
                publish_ready = any(row["kind"]=="publish_private" for row in ready)
                for group,kinds in groups.items():
                    if group in suspended_groups or now<reader_retry_at.get(group,0):
                        continue
                    process=children.get(group)
                    if process and process.poll() is None:
                        busy=True
                        continue
                    profile=int(group.rsplit("-",1)[-1]) if group.startswith("colab-") else 0
                    eligible=any(row["kind"] in kinds and (not profile or row.get("profile")==profile) for row in ready)
                    assembling = children.get("assembly") and children["assembly"].poll() is None
                    if group.startswith("render-") and (not renders_ready or
                            (not colab_render and (assembly_ready or assembling))):
                        continue
                    # Remote renders do not use the GitHub CPU that assembles the parts.
                    assembly_conflicts = ("publishing",) if colab_render else (*render_groups, "publishing")
                    if group == "assembly" and (publish_ready or any(children.get(name) and children[name].poll() is None
                                                   for name in assembly_conflicts)):
                        continue
                    if group == "publishing" and assembling:
                        continue
                    media = group in media_groups
                    runtime_slot=profile
                    if colab_render and group in render_groups:
                        runtime_slot=choose_colab_slot(colab_slots,failed_render_profiles,active_profiles)
                        if not runtime_slot:
                            continue
                    if runtime_slot and runtime_slot in active_profiles:
                        continue
                    needs_time=group.startswith(("writing","speech","colab-"))
                    claim_buffer=480 if needs_time and minutes>=20 else 180
                    claim_until=int(stop_at-claim_buffer)
                    if eligible and now<claim_until and now-attempted.get(group,0)>(10 if media and process and not process.returncode else 90):
                        child={**env,"STUDIO_SLOT":"hosted-"+group,"STUDIO_KINDS":",".join(sorted(kinds)),
                               "STUDIO_COLAB_PROFILE":str(profile),"STUDIO_ACTIVE_MINUTES":str(minutes),
                               "STUDIO_CLAIM_UNTIL":str(claim_until)}
                        if media:
                            child["STUDIO_JOB_LIMIT"] = "1"
                            child["STUDIO_MEDIA_DEADLINE"] = str(finish_video_at-180)
                        if colab_render and group in render_groups:
                            child["STUDIO_RENDER_COLAB"]=str(runtime_slot)
                        command = [sys.executable, "-u", "cloud_runner.py"]
                        if group.startswith("render-"):
                            renders_ready -= 1
                        children[group]=subprocess.Popen(command,cwd=ROOT,env=child,start_new_session=os.name=="posix")
                        if runtime_slot:
                            worker_profiles[group]=runtime_slot
                            active_profiles.add(runtime_slot)
                        print("Started stage",group,f"on Colab slot {runtime_slot}" if runtime_slot else "",flush=True)
                        attempted[group]=now
                        busy=True
                waiting_reader=any(group not in suspended_groups and now<until<stop_at-180
                                   for group,until in reader_retry_at.items())
                if ready or busy or waiting_reader:
                    last_progress=now
                if not ready and not busy and (not last_progress or now-last_progress>75):
                    if not pending_soon(queue,min(stop_at-180,now+600),suspended):
                        end_reason=("remaining work blocked after key sweep: " + ", ".join(sorted(suspended_groups))
                                    if suspended_groups else "no ready work in this session")
                        blocked_work_summary(queue)
                        break
                time.sleep(10)
            if end_reason is None:
                end_reason="production time limit"
            # Give existing tasks time to commit, then continue waiting only for active video work.
            while any(p.poll() is None for p in children.values()) and time.time()<stop_at-45:
                time.sleep(4)
            active_media=[p for name,p in children.items() if name in media_groups and p.poll() is None]
            if active_media and time.time()<finish_video_at:
                print(f"Claim window closed. Waiting for {len(active_media)} active video jobs to save.", flush=True)
                while any(p.poll() is None for p in active_media) and time.time()<finish_video_at:
                    if time.time()>=next_checkpoint:
                        next_checkpoint=checkpoint(drive,queue,encrypted,key)
                    time.sleep(4)
            if any(p.poll() is None for p in active_media):
                print("Video finish window expired. Completed outputs are saved; unfinished jobs can retry.", flush=True)
        finally:
            for process in children.values():
                if process.poll() is None:
                    stop_worker(process)
            for name,process in children.items():
                try:process.wait(timeout=32 if colab_render and name in render_groups else 8)
                except subprocess.TimeoutExpired:
                    stop_worker(process,force=True)
                    process.wait(timeout=8)
            try:
                def save_cleanup():
                    snapshot(queue,encrypted,key)
                    for attempt,delay in enumerate((0,15,45),1):
                        if delay:
                            time.sleep(delay)
                        try:
                            drive.save(encrypted)
                            return
                        except CheckpointUnavailable:
                            if attempt==3:
                                raise
                            print("Release checkpoint pending. Retrying Drive verification.",flush=True)

                if end_reason and minutes>=20 and auto_publish and os.environ.get('STUDIO_SKIP_FINALIZATION')!='1':
                    allow_cleanup = os.environ.get("STUDIO_AUTO_TRASH")=="1"
                    try:
                        while time.time()<finalization_deadline:
                            project = next_finished_project(queue, require_upload=True, finalization_only=not allow_cleanup)
                            if not project:
                                break
                            print("Finalizing a verified full video.", flush=True)
                            completed = retire(queue, project, save_cleanup, purge_working=True, deadline=finalization_deadline,
                                               allow_cleanup=allow_cleanup, reclaim_before_final=False)
                            released_project = released_project or bool(completed)
                            if not completed:
                                break
                    except (MediaBlocked, TimeoutError):
                        print("Full release deferred. Verified parts and progress were kept.", flush=True)
                    except Exception as error:
                        print(f"Full release needs another production attempt ({type(error).__name__}).", flush=True)
                    if allow_cleanup and time.time()<finalization_deadline:
                        with closing(sqlite3.connect(queue,timeout=8)) as db:
                            archived = [name.removeprefix('archived-release:') for name, in db.execute(
                                "SELECT name FROM control WHERE name LIKE 'archived-release:%' ORDER BY name")]
                        for slug in archived:
                            if time.time()>=finalization_deadline:
                                break
                            try:
                                print('Finalizing an archived collection.',flush=True)
                                completed = retire_archived_release(queue,slug,save_cleanup,finalization_deadline)
                                released_project = released_project or bool(completed)
                            except (MediaBlocked,TimeoutError,CheckpointUnavailable,OSError,ValueError):
                                print('Archived compilation deferred. Drive video copies were retained.',flush=True)
                if end_reason and minutes>=20 and os.environ.get("STUDIO_STORAGE_AUDIT")=="1":
                    from storage_maintenance import record_storage

                    try:
                        apply_cleanup = os.environ.get("STUDIO_AUTO_TRASH")=="1"
                        if os.environ.get('STUDIO_SKIP_FINALIZATION')=='1':
                            project = next_finished_project(queue,require_upload=True)
                            if project:
                                try:
                                    removed = clean_materialized_project(queue,project,save_cleanup)
                                    if removed:
                                        print(f'Removed {removed} working and cache files from verified finished parts.',flush=True)
                                except (MediaBlocked,CheckpointUnavailable):
                                    print('Project working-file cleanup deferred. Verified finished parts were kept.',flush=True)
                        record_storage(queue, save_cleanup if apply_cleanup else None)
                    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
                        print(f"Storage check could not finish ({type(error).__name__}); keeping the production checkpoint.", flush=True)
                cleared = False
                if end_reason and minutes>=20 and os.environ.get('STUDIO_AUTO_TRASH')=='1':
                    from storage_maintenance import purge_idle_workspaces

                    try:
                        cleared = purge_idle_workspaces(queue,save_cleanup,release_finished=released_project)
                    except (OSError,ValueError,RuntimeError,KeyError,sqlite3.Error,subprocess.SubprocessError):
                        print('Idle workspace cleanup will retry from its saved checkpoint.',flush=True)
                with closing(sqlite3.connect(queue,timeout=8)) as db:
                    has_intake = db.execute("SELECT 1 FROM task WHERE kind='colab_discover' LIMIT 1").fetchone()
                if not cleared and (existing is not None or has_intake):
                    snapshot(queue,encrypted,key)
                    try:
                        drive.save(encrypted)
                    except CheckpointUnavailable as error:
                        print(f"Retrying final checkpoint. {error}", flush=True)
                        drive.save(encrypted)
                report(queue)
            finally:
                server.terminate()
                server.wait(timeout=12)
        print("Session ended:",end_reason,flush=True)
        available=set().union(*(kinds for group,kinds in groups.items() if group not in suspended_groups))
        progress=productive_count(queue)-initial_done
        if (end_reason=="production time limit" and progress>0
                and continuation_work(queue,available) and os.environ.get("GITHUB_OUTPUT")):
            if int(os.environ.get("STUDIO_CONTINUATION", "0"))>=2:
                print("Ready work saved for the next scheduled or manual run.",flush=True)
            else:
                with Path(os.environ["GITHUB_OUTPUT"]).open("a",encoding="utf-8") as output:
                    output.write("continue=true\n")
                print("Saved ready work for an automatic follow-up.",flush=True)


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", nargs=3, type=Path, metavar=("DATABASE","KEY","CONNECTIONS"))
    parser.add_argument("--minutes", type=int, default=40)
    args=parser.parse_args()
    if args.minutes!=8 and not 20<=args.minutes<=300:
        parser.error("--minutes must be 20 to 300, or 8 for verification")
    if args.seed:seed(*args.seed)
    else:
        from google_allocation import reserve_for_manhwa
        reserve_for_manhwa()
        hosted(args.minutes)
