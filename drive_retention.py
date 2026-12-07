"""Plan and trash verified obsolete objects from the legacy production Drive."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import configparser
from contextlib import closing
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from tempfile import TemporaryDirectory
from uuid import uuid4

from workers import rclone_path

ROOT = Path(__file__).resolve().parent
PRIVATE = ROOT / ".private" / "desktop"
PART_ONE_MANGA = "5263eb4241b5"
SHA = re.compile(r"[0-9a-f]{64}")


class Drive:
    def __init__(self, settings, archive):
        self.remote = settings["remote"]
        self.root = self.remote + archive + "/"
        self.args = [str(rclone_path()), "--config", settings["config"]]

    def run(self, *args, timeout=60):
        result = subprocess.run([*self.args, *args, "--retries", "1", "--contimeout", "12s",
                                 "--timeout", "25s"], capture_output=True, timeout=timeout)
        if result.returncode:
            raise RuntimeError("Drive operation failed: " + str(args[0]))
        return result.stdout

    def get(self, path):
        return self.run("cat", self.root + path)

    def capacity(self):
        totals = json.loads(self.run("about", self.remote, "--json", timeout=20))
        return {key: totals[key] for key in ("total", "used", "free", "trashed") if isinstance(totals.get(key), int)}

    def delete_listed_files(self, ids):
        """Permanently delete only the exact Drive file IDs from a verified inventory."""
        import requests
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2.credentials import Credentials

        if not ids or any(not re.fullmatch(r'[A-Za-z0-9_-]+',value) for value in ids):
            raise ValueError('Invalid Drive cleanup file IDs.')
        profile = configparser.ConfigParser(interpolation=None)
        profile.read(self.args[2],encoding='utf-8-sig')
        settings = profile[self.remote.removesuffix(':')]
        if not settings.get('client_id') or not settings.get('client_secret'):
            raise KeyError('The profile uses rclone-managed OAuth credentials.')
        token = json.loads(settings['token'])
        def delete_batch(pending):
            credentials = Credentials(None,refresh_token=token['refresh_token'],
                                      token_uri='https://oauth2.googleapis.com/token',
                                      client_id=settings['client_id'],client_secret=settings['client_secret'])
            with AuthorizedSession(credentials) as session:
                for wait in (0,2,5,12,30):
                    if wait:
                        time.sleep(wait)
                    boundary = f'studio_{uuid4().hex}'
                    body = ''.join(f'--{boundary}\r\nContent-Type: application/http\r\n\r\n'
                                   f'DELETE /drive/v3/files/{item}?supportsAllDrives=true HTTP/1.1\r\n\r\n'
                                   for item in pending)+f'--{boundary}--\r\n'
                    try:
                        response = session.post('https://www.googleapis.com/batch/drive/v3',data=body.encode('ascii'),
                            headers={'Content-Type':f'multipart/mixed; boundary={boundary}'},timeout=(15,45))
                    except requests.RequestException:
                        continue
                    if response.status_code in (409,429,500,502,503,504) or (
                            response.status_code==403 and b'ratelimitexceeded' in response.content.lower()):
                        continue
                    if not response.ok:
                        raise RuntimeError(f'Drive rejected a cleanup batch (HTTP {response.status_code}).')
                    header = 'Content-Type: '+response.headers.get('Content-Type','')+'\r\n\r\n'
                    message = BytesParser(policy=policy.default).parsebytes(header.encode('ascii')+response.content)
                    parts = list(message.iter_parts())
                    if len(parts)!=len(pending):
                        raise RuntimeError('Drive did not return a receipt for every deleted file.')
                    retries = []
                    for item, part in zip(pending,parts):
                        payload = part.get_payload(decode=True) or b''
                        match = re.match(rb'HTTP/\d(?:\.\d)?\s+(\d{3})',payload)
                        if not match:
                            raise RuntimeError('A Drive deletion receipt had no status code.')
                        status = int(match[1])
                        if status in (409,429,500,502,503,504) or (status==403 and b'ratelimitexceeded' in payload.lower()):
                            retries.append(item)
                        elif status not in (204,404):
                            raise RuntimeError(f'Drive could not remove a listed file (HTTP {status}).')
                    pending = retries
                    if not pending:
                        break
                if pending:
                    raise RuntimeError('Drive throttled cleanup. Remaining files can be inventoried again.')
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(delete_batch,[ids[start:start+75] for start in range(0,len(ids),75)]))


def object_path(digest):
    if not SHA.fullmatch(digest):
        raise ValueError("Manifest contains an invalid object hash.")
    return digest[:2] + "/" + digest[2:]


def load_manifests(drive):
    pointers = {name: json.loads(drive.get(f"refs/{name}.json"))["manifest_sha256"]
                for name in ("latest", "previous")}
    return pointers, {name: load_manifest(drive, digest) for name,digest in pointers.items()}


def load_manifest(drive, digest):
    if not SHA.fullmatch(digest):
        raise ValueError("Invalid manifest pointer.")
    content = drive.get(f"manifests/{digest}.json")
    if hashlib.sha256(content).hexdigest() != digest:
        raise ValueError("A legacy manifest failed verification.")
    return json.loads(content)


def queue_protections(queue, drives, part_one):
    with closing(sqlite3.connect(queue)) as db:
        active = db.execute("SELECT payload,result FROM task WHERE state NOT IN ('done','omitted','archived')").fetchall()
        catalogs = db.execute("SELECT result FROM task WHERE kind='archive_catalog'").fetchall()
        part = db.execute("""SELECT payload,result FROM task
            WHERE kind='assemble_legacy' AND state='done'
            AND json_extract(payload,'$.manga')=? AND json_extract(payload,'$.part')='part-001'""",
            (PART_ONE_MANGA,)).fetchone()
        open_legacy = db.execute("""
            SELECT 1 FROM task WHERE kind IN ('render_legacy','assemble_legacy')
              AND state NOT IN ('done','omitted','archived')
              AND json_extract(payload,'$.manga')=? LIMIT 1
        """,(PART_ONE_MANGA,)).fetchone()
    protected_hashes = {h for row in active for value in row if value for h in SHA.findall(value)}
    active_series = {chapter["url"].split(":")[1] for raw, in catalogs if raw
                     for chapter in json.loads(raw).get("chapters", []) if chapter["url"].startswith("legacy:")}
    chapters = set()
    if part_one:
        if open_legacy or not part:
            raise ValueError("Part 1 must have a committed video and no pending legacy render work.")
        payload, receipt = map(json.loads, part)
        digest = receipt["sha256"]
        if receipt["object"] != f"parts/{digest[:2]}/{digest}.mp4" or not SHA.fullmatch(digest):
            raise ValueError("Unexpected Part 1 video address.")
        target = Drive(drives[str(payload["drive_slot"])], "manga-studio-vnext")
        stat = json.loads(target.run("lsjson", target.root + receipt["object"], "--stat"))
        if stat.get("Size") != receipt["bytes"] or stat.get("ID") != receipt["drive_file_id"]:
            raise ValueError("Could not verify the retained Part 1 file.")
        legacy = Drive(drives["1"], "manga-studio")
        scope_path = f"manga/{PART_ONE_MANGA}/job/parts/part-001/scope.json"
        frozen = load_manifest(legacy, payload["manifest"])
        scope_digest = next((row["sha256"] for row in frozen["files"] if row["path"]==scope_path), None)
        if not scope_digest:
            raise ValueError("The verified Part 1 chapter scope is missing.")
        scope_content = legacy.get("objects/" + object_path(scope_digest))
        if hashlib.sha256(scope_content).hexdigest()!=scope_digest:
            raise ValueError("The verified Part 1 chapter scope changed.")
        scope = json.loads(scope_content)
        if [unit["id"] for unit in scope["units"]] != payload["units"]:
            raise ValueError("The saved chapter scope differs from the finalized Part 1 unit list.")
        chapters = {"Chapter " + name for unit in scope["units"] for name in unit["chapters"]}
    return protected_hashes, active_series, chapters


def plan_cleanup(manifests, unread, protected_hashes, active_series, chapters):
    rows = [row for manifest in manifests.values() for row in manifest["files"]]
    unread = set(unread)
    for series in unread:
        prefix = f"manga/{series}/"
        if series in active_series or any(row["path"].startswith(prefix+"job/") for row in rows):
            raise ValueError(f"{series} has production records and cannot be cleaned as unread.")

    def reason(row):
        parts = row["path"].split("/")
        if len(parts)<4 or parts[0]!="manga":
            return None
        _, series, stage, chapter = parts[:4]
        if series in unread and stage in ("downloads","source"):
            return "unread:"+series
        if series==PART_ONE_MANGA and stage=="upscaled" and chapter in chapters:
            return "part-one-upscales"
        return None

    kept = {row["sha256"] for row in rows if reason(row) is None} | protected_hashes
    selected = {}
    for row in rows:
        category = reason(row)
        if category and row["sha256"] not in kept:
            selected.setdefault(row["sha256"], {
                "category":category,"bytes":row.get("bytes",row.get("size",0)),
                "object":object_path(row["sha256"]),
            })
    compacted = {name:{**manifest,"files":[row for row in manifest["files"] if row["sha256"] not in selected]}
                 for name,manifest in manifests.items()}
    return selected, compacted


def checked_put(drive, path, contents, folder):
    source = folder / "upload.json"
    source.write_bytes(contents)
    drive.run("copyto", str(source), drive.root + path, "--checksum")
    if drive.get(path) != contents:
        raise RuntimeError("Could not verify the updated archive record.")


def trash_prepared(drive, report, folder, checkpoint, timeout=900, *, purge=False):
    """Resume an interrupted cleanup only if both archive pointers still belong to it."""
    original = report["source_pointers"]
    replacements = report["new_pointers"]
    for name in ("previous", "latest"):
        load_manifest(drive, replacements[name])
    actual = {name: json.loads(drive.get(f"refs/{name}.json"))["manifest_sha256"] for name in replacements}
    if any(actual[name] not in (original[name], replacements[name]) for name in replacements):
        raise RuntimeError("An archive pointer changed. No files were sent to Trash.")
    for name, digest in replacements.items():
        if actual[name]!=digest:
            checked_put(drive, f"refs/{name}.json", json.dumps({"manifest_sha256": digest}).encode(), folder)
    verified = {name: json.loads(drive.get(f"refs/{name}.json"))["manifest_sha256"] for name in replacements}
    if verified!=replacements:
        raise RuntimeError("The compact archive pointers could not be confirmed.")
    report["state"]="archive_refs_updated"
    checkpoint()
    paths = [item["object"] for item in report["objects"]]
    if not paths or not all(re.fullmatch(r"[0-9a-f]{2}/[0-9a-f]{62}", path) for path in paths):
        raise ValueError("The cleanup journal contains an invalid object address.")
    names = folder/"objects.txt"
    names.write_text("".join(path+"\n" for path in paths), encoding="ascii")
    drive.run("delete", drive.root+"objects", "--files-from-raw", str(names), "--no-traverse",
              f"--drive-use-trash={'false' if purge else 'true'}", "--max-delete", str(len(paths)),
              "--checkers", "5", "--tpslimit", "6", timeout=timeout)
    report["state"]="trashed"
    checkpoint()


def write_report(path, report):
    candidate = path.with_suffix(".new")
    candidate.write_text(json.dumps(report, indent=2), encoding="utf-8")
    candidate.replace(path)


def prepare_manifests(drive, compacted, folder):
    replacements = {}
    for name in ("previous", "latest"):
        manifest = json.dumps(compacted[name],ensure_ascii=False).encode()
        digest = hashlib.sha256(manifest).hexdigest()
        checked_put(drive, f"manifests/{digest}.json", manifest, folder)
        replacements[name]=digest
    return replacements


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--unread", action="append", default=[])
    parser.add_argument("--part-one-upscales", action="store_true")
    parser.add_argument("--trash", action="store_true", help="Apply this plan using recoverable Drive Trash")
    args = parser.parse_args()
    if any(not re.fullmatch(r"[0-9a-f]{12}", title) for title in args.unread):
        parser.error("Each unread title must be an exact legacy archive ID.")
    drives = json.loads((PRIVATE/"connections.json").read_text(encoding="utf-8-sig"))["drives"]
    drive = Drive(drives["1"], "manga-studio")
    with TemporaryDirectory(prefix="manga-retention-") as temp:
        folder = Path(temp)
        queue = PRIVATE/"reporting"/"viewer.sqlite"
        if args.trash:
            from hosted_report import download

            queue = folder/"queue.sqlite"
            download(PRIVATE, queue)
        pointers, manifests = load_manifests(drive)
        protected, series, chapters = queue_protections(queue, drives, args.part_one_upscales)
        journal = PRIVATE/"drive1-cleanup-plan.json"
        previous = json.loads(journal.read_text(encoding="utf-8")) if journal.exists() else {}
        if previous.get("state") in ("archive_prepared", "archive_refs_updated"):
            if not args.trash:
                print("An interrupted cleanup is saved. Run the same selection with --trash to resume.", flush=True)
                return
            older = {name: load_manifest(drive, digest) for name,digest in previous["source_pointers"].items()}
            eligible, _ = plan_cleanup(older, args.unread, protected, series, chapters)
            if {item["object"] for item in eligible.values()} != {item["object"] for item in previous["objects"]}:
                raise RuntimeError("The saved cleanup selection no longer matches the verified queue.")
            trash_prepared(drive, previous, folder, lambda: write_report(journal, previous))
            print(f"trashed: {len(eligible)} objects from the interrupted cleanup.",flush=True)
            return
        selected, compacted = plan_cleanup(manifests, args.unread, protected, series, chapters)
        size = sum(item["bytes"] for item in selected.values())
        counts = dict(Counter(item["category"] for item in selected.values()))
        report = {"objects":list(selected.values()),"bytes":size,"counts":counts,"source_pointers":pointers,
                  "created_utc":datetime.now(timezone.utc).isoformat(),"state":"planned"}
        if args.trash and selected and (drive.capacity().get("free") or 0) < 32 * 1024**2:
            report["state"]="blocked_drive_full"
            write_report(journal, report)
            print("Drive 1 needs at least 32 MiB free to save the verified cleanup manifests.",flush=True)
            return
        if args.trash and selected:
            # Keep both complete historical manifest files and journal the old pointers.
            archived = PRIVATE/f"drive1-cleanup-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}.json"
            def checkpoint():
                write_report(journal, report)
                write_report(archived, report)

            checkpoint()
            try:
                replacements=prepare_manifests(drive, compacted, folder)
            except (RuntimeError,subprocess.TimeoutExpired):
                report["state"]="blocked_manifest_upload"
                checkpoint()
                raise
            report.update(state="archive_prepared", new_pointers=replacements)
            checkpoint()
            trash_prepared(drive, report, folder, checkpoint)
        write_report(journal, report)
        print(f"{report['state']}: {len(selected)} objects, {size/1024**3:.2f} GiB. {counts}",flush=True)


if __name__ == "__main__":
    main()
