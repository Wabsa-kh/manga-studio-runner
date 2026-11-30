"""Move unpinned legacy manifests to a verified recovery bundle on another Drive."""
import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import tarfile
from tempfile import TemporaryDirectory

from drive_retention import Drive, PRIVATE, write_report


MIB = 1024**2
MANIFEST = re.compile(r"([0-9a-f]{64})\.json")


def checksum(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def protected_manifests(source, directory):
    from hosted_report import download

    directory.mkdir()
    database = directory/"queue.sqlite"
    download(PRIVATE, database)
    with closing(sqlite3.connect(database)) as queue:
        protected = {digest for row in queue.execute("SELECT payload,result FROM task")
                     for field in row if field for digest in re.findall(r"[0-9a-f]{64}", field)}
    refs = json.loads(source.run("lsjson", source.root+"refs", "--files-only"))
    if not refs:
        raise ValueError("Legacy archive references are unavailable.")
    for reference in refs:
        name = reference["Name"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]+\.json", name):
            raise ValueError("Unexpected file in archive references.")
        protected.add(json.loads(source.get("refs/"+name))["manifest_sha256"])
    return protected


def choose_manifests(rows, pinned, needed, cutoff):
    counts = Counter(row["Name"] for row in rows)
    batch = []
    remaining = needed
    for row in sorted(rows, key=lambda item:(-item["Size"],item["ModTime"])):
        match = MANIFEST.fullmatch(row["Name"])
        if not match or counts[row["Name"]]!=1 or match[1] in pinned or row["Size"]<=0:
            continue
        if datetime.fromisoformat(row["ModTime"].replace("Z", "+00:00"))>cutoff:
            continue
        batch.append(row["Name"])
        remaining -= row["Size"]
        if remaining<=0:
            return batch
    raise ValueError("The verified unpinned manifests cannot supply the requested headroom.")


def relocate(source, cold, target, apply, min_age_days=7):
    capacity = source.capacity().get("free")
    if capacity is None:
        raise RuntimeError("Could not read Drive 1 capacity.")
    if capacity>=target:
        print(f"Drive 1 already has {capacity/MIB:.1f} MiB free.", flush=True)
        return
    with TemporaryDirectory(prefix="studio-drive-rebalance-") as temp:
        work = Path(temp)
        inventory = json.loads(source.run("lsjson", source.root+"manifests", "--files-only"))
        pinned = protected_manifests(source, work/"initial")
        cutoff = datetime.now(timezone.utc) - timedelta(days=min_age_days)
        names = choose_manifests(inventory, pinned, target-capacity, cutoff)
        print(f"Eligible for relocation: {len(names)} historical manifests.",flush=True)
        if not apply:
            return
        paths = work/"files.txt"
        paths.write_text("".join(name+"\n" for name in names),encoding="ascii")
        files = work/"manifests"
        source.run("copy", source.root+"manifests", str(files), "--files-from-raw", str(paths),
                   "--transfers", "6", "--tpslimit", "8", timeout=max(600,3*len(names)))
        if any(checksum(files/name)!=name[:-5] for name in names):
            raise RuntimeError("A historical manifest does not match its content checksum.")
        backup = work/"recovery.tar.xz"
        with tarfile.open(backup,"w:xz",preset=6) as archive:
            for name in names:
                archive.add(files/name,arcname=name,recursive=False)
        digest = checksum(backup)
        verified = work/"verified.tar.xz"
        for slot, drive in cold.items():
            destination = drive.root+"maintenance/legacy-manifests/"+digest+".tar.xz"
            try:
                drive.run("copyto",str(backup),destination,"--immutable","--checksum",timeout=90)
                verified.unlink(missing_ok=True)
                drive.run("copyto",destination,str(verified),timeout=90)
                if checksum(verified)==digest:
                    break
            except (RuntimeError,OSError,subprocess.SubprocessError):
                pass
            print(f"Drive {slot} could not verify the recovery copy. Trying the next Drive.",flush=True)
        else:
            raise RuntimeError("Could not verify a second copy. Drive 1 is unchanged.")
        if pinned := ({name[:-5] for name in names} & protected_manifests(source, work/"before-move")):
            raise RuntimeError(f"{len(pinned)} manifest references changed. The originals are still in place.")
        directory = PRIVATE/"recovery"
        directory.mkdir(exist_ok=True)
        report = {"state":"backup_verified","backup_sha256":digest,"backup":destination,"drive_slot":slot,"names":names,
                  "verified_utc":datetime.now(timezone.utc).isoformat(),"initial_free":capacity}
        journal = directory/(digest+".json")
        write_report(journal,report)
        print(f"Drive {slot} recovery copy downloaded and verified. Moving the exact source copies.", flush=True)
        source.run("delete", source.root+"manifests", "--files-from-raw", str(paths),
                   "--max-delete",str(len(names)),"--drive-use-trash=false","--checkers","6","--tpslimit","6",
                   timeout=max(450,3*len(names)))
        report.update(state="relocated", free_after=source.capacity().get("free"))
        write_report(journal,report)
        print(f"Relocated {len(names)} manifests. Drive 1 reported free space: {report['free_after']/MIB:.1f} MiB.",flush=True)


def restore(source, cold, digest):
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("Supply the SHA-256 of the historical manifest bundle.")
    with TemporaryDirectory(prefix="studio-drive-restore-") as temp:
        work = Path(temp)
        bundle = work/"restore.tar.xz"
        cold.run("copyto", cold.root+"maintenance/legacy-manifests/"+digest+".tar.xz", str(bundle), timeout=240)
        if checksum(bundle)!=digest:
            raise RuntimeError("Historical manifest bundle checksum did not match.")
        restored = work/"manifests"
        restored.mkdir()
        with tarfile.open(bundle,"r:xz") as archive:
            for item in archive.getmembers():
                match = MANIFEST.fullmatch(item.name)
                if not match or not item.isfile() or (restored/item.name).exists():
                    raise ValueError("Unexpected file in the historical manifest bundle.")
                with archive.extractfile(item) as data:
                    contents = data.read()
                if hashlib.sha256(contents).hexdigest()!=match[1]:
                    raise ValueError("Manifest checksum mismatch in the restore bundle.")
                (restored/item.name).write_bytes(contents)
        if sum(path.stat().st_size for path in restored.iterdir())>(source.capacity().get("free") or 0):
            raise RuntimeError("Drive 1 lacks enough room to restore this bundle.")
        source.run("copy", str(restored), source.root+"manifests", "--checksum", "--immutable", timeout=600)
        print("The historical manifests were restored.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--apply", action="store_true", help="Move only manifests backed up and verified on another Drive")
    action.add_argument("--restore", metavar="SHA256", help="Restore a verified manifest bundle from its saved Drive")
    parser.add_argument("--free-gib", type=float, default=64/1024, help="Desired free space on Drive 1")
    parser.add_argument("--min-age-days", type=int, default=7, help="Keep unpinned manifests newer than this")
    args = parser.parse_args()
    if not 0 < args.free_gib <= 15 or args.min_age_days < 1:
        parser.error("Choose free space between 0 and 15 GiB and an age of at least one day.")
    drives = json.loads((PRIVATE/"connections.json").read_text(encoding="utf-8-sig"))["drives"]
    source = Drive(drives["1"],"manga-studio")
    cold = {slot: Drive(drives[slot],"manga-studio-vnext") for slot in ("4","3","2") if slot in drives}
    if args.restore:
        if not re.fullmatch(r"[0-9a-f]{64}", args.restore):
            parser.error("Supply the SHA-256 of the historical manifest bundle.")
        journal = json.loads((PRIVATE/"recovery"/(args.restore+".json")).read_text(encoding="utf-8"))
        restore(source, cold[journal["drive_slot"]], args.restore)
    else:
        relocate(source, cold, round(args.free_gib*1024**3), args.apply, args.min_age_days)


if __name__=="__main__":
    main()
