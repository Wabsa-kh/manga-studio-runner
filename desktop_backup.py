"""Copy a consistent encrypted SQLite checkpoint to the assigned private Drive."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import gzip
import hashlib
import json
from pathlib import Path
import secrets
import sqlite3
import subprocess
from tempfile import TemporaryDirectory

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from workers import rclone_path

ROOT = Path(__file__).resolve().parent
PRIVATE = ROOT / ".private/desktop"
KEY = PRIVATE / "recovery.key"
MARKER = PRIVATE / "drive-backup.json"
HEADER = b"manga-studio-backup-v1"


def decrypt(data, key):
    if not data.startswith(HEADER):
        raise ValueError("Unrecognized backup format.")
    offset = len(HEADER)
    return gzip.decompress(AESGCM(key).decrypt(data[offset:offset + 12], data[offset + 12:], HEADER))


def checkpoint():
    database = PRIVATE / "studio.sqlite"
    if not database.is_file():
        return "No desktop project to back up."
    with closing(sqlite3.connect(database, timeout=10)) as db:
        if not db.execute("""SELECT 1 FROM task WHERE kind IN ('archive_catalog','colab_discover')
                          LIMIT 1""").fetchone():
            return "No desktop project to back up."
    config = json.loads((PRIVATE / "connections.json").read_text(encoding="utf-8-sig"))
    drive = config["drives"]["2"]
    destination = drive["remote"] + "manga-studio-vnext/desktop-backups/"
    day = datetime.now(timezone.utc).date()
    if MARKER.exists() and json.loads(MARKER.read_text())["utc_date"] == str(day):
        return "Today's verified Drive checkpoint already exists."
    if not KEY.exists():
        with KEY.open("xb") as file:
            file.write(secrets.token_bytes(32))
    key = KEY.read_bytes()
    with TemporaryDirectory(prefix="studio-backup-", dir=PRIVATE) as folder:
        scratch = Path(folder)
        snapshot = scratch / "queue.sqlite"
        with closing(sqlite3.connect(database, timeout=10)) as active:
            with closing(sqlite3.connect(snapshot)) as backup:
                active.backup(backup)
                if backup.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise ValueError("SQLite checkpoint integrity check failed.")
        original = snapshot.read_bytes()
        nonce = secrets.token_bytes(12)
        payload = HEADER + nonce + AESGCM(key).encrypt(nonce, gzip.compress(original), HEADER)
        if decrypt(payload, key) != original:
            raise ValueError("Encrypted backup failed its verification.")
        file = scratch / "studio.sqlite.aes"
        file.write_bytes(payload)
        target = destination + f"queue-weekday-{day.weekday()}.sqlite.aes"
        rclone = rclone_path()
        if not rclone:
            raise RuntimeError("The Drive client is unavailable.")
        drive_config = scratch / "drive.conf"
        drive_config.write_bytes(Path(drive["config"]).read_bytes())
        def drive_call(*args):
            run = subprocess.run([str(rclone), "--config", str(drive_config), *args,
                                  "--retries", "2", "--contimeout", "15s", "--timeout", "45s"],
                                 capture_output=True, timeout=240)
            if run.returncode:
                raise RuntimeError("Drive checkpoint transfer or verification failed.")
            return run.stdout
        drive_call("copyto", str(file), target, "--checksum")
        remote = json.loads(drive_call("lsjson", target, "--stat", "--hash"))
        hashes = {name.lower(): value for name, value in remote.get("Hashes", {}).items()}
        if remote.get("Size") != len(payload) or hashes.get("md5") != hashlib.md5(payload).hexdigest():
            raise ValueError("Drive checkpoint size or hash did not match.")
        state = {"utc_date": str(day), "verified_utc": datetime.now(timezone.utc).isoformat(),
                 "drive_slot": 2, "file_id": remote.get("ID"), "bytes": len(payload),
                 "sha256": hashlib.sha256(payload).hexdigest(), "object": target}
        pending = MARKER.with_suffix(".new")
        pending.write_text(json.dumps(state, indent=2), encoding="utf-8")
        pending.replace(MARKER)
        return "Encrypted Drive checkpoint uploaded and hash-verified."


def restore(source, key, target):
    payload = decrypt(source.read_bytes(), key.read_bytes())
    with target.open("xb") as out:
        out.write(payload)
    try:
        with closing(sqlite3.connect(target)) as db:
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("Restored SQLite database did not validate.")
    except BaseException:
        target.unlink()
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--restore", nargs=3, type=Path, metavar=("ENCRYPTED_FILE", "RECOVERY_KEY", "NEW_DATABASE"))
    args = parser.parse_args()
    if args.restore:
        restore(*args.restore)
        print("Checkpoint recovered into a new verified database.", flush=True)
    else:
        print(checkpoint(), flush=True)
