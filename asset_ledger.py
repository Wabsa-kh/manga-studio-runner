"""Write-ahead ownership records for files in the reserved VNext Drive folders."""
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory


owner = ContextVar("studio_asset_owner", default=None)
HASH = re.compile(r"[a-f0-9]{64}")
INTENT = re.compile(r"([a-f0-9]{64})/([a-f0-9]{64})\.json")
COMPONENT = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_. -]{0,199}")
SYSTEM_FOLDERS = {"asset-intents", "hosted-production", "queue", "backups"}


def fingerprint(value):
    return hashlib.sha256(value.encode()).hexdigest()


@contextmanager
def tracking(task):
    token = owner.set(task)
    try:
        yield
    finally:
        owner.reset(token)


def validate(name):
    parts = name.split("/")
    if len(parts) < 2 or parts[0] in SYSTEM_FOLDERS or any(not COMPONENT.fullmatch(part) for part in parts):
        raise ValueError("Invalid Studio asset path.")
    return name


def record(archive, config, args):
    """Save intent before a managed copy or move can change Drive."""
    task = owner.get()
    if task is None or config != archive.target or args[0] not in {"copyto", "copy", "moveto"}:
        return
    operation, source, destination = args[:3]
    prefix = archive.destination + "/"
    if not destination.startswith(prefix):
        return
    target = destination.removeprefix(prefix)
    local = Path(source)
    if operation == "copy":
        if not local.is_dir():
            raise ValueError("Tracked bulk uploads require a local source directory.")
        files = {validate(target + "/" + path.relative_to(local).as_posix()): path.stat().st_size
                 for path in local.rglob("*") if path.is_file()}
    else:
        files = {validate(target): None if source.startswith(prefix) else local.stat().st_size}
    if not files:
        return
    data = json.dumps(files, sort_keys=True, separators=(",", ":"))
    name = f"asset-intents/{fingerprint(task)}/{fingerprint(data)}.json"
    with TemporaryDirectory(prefix="studio-file-intent-") as directory:
        intent = Path(directory) / "intent.json"
        intent.write_bytes(data.encode())
        archive.run(config, ["copyto", str(intent), prefix + name, "--immutable", "--checksum"], 120)


def inventory(archive, directory):
    """Read immutable intents once per Drive, in one bulk download."""
    from cloud_media import MediaNotFound

    root = archive.destination + "/asset-intents"
    try:
        rows = json.loads(archive.call(archive.target, ["lsjson", root, "--recursive", "--files-only"], 120))
    except MediaNotFound:
        return []
    records = []
    for row in rows:
        name = row["Path"]
        if not INTENT.fullmatch(name) or not 0 < row["Size"] <= 2_000_000:
            raise ValueError("Unexpected Studio file inventory record.")
        records.append(name)
    if not records:
        return []
    paths = directory / "intents.txt"
    paths.write_text("".join(name + "\n" for name in records), encoding="ascii")
    archive.call(archive.target, ["copy", root, str(directory), "--files-from-raw", str(paths),
                                  "--no-traverse", "--transfers", "8", "--tpslimit", "6"], 600)
    result = []
    for name in records:
        task, digest = INTENT.fullmatch(name).groups()
        data = (directory / name).read_text(encoding="utf-8")
        if fingerprint(data) != digest:
            raise ValueError("Studio file inventory checksum mismatch.")
        files = json.loads(data)
        for path, size in files.items():
            validate(path)
            if size is not None and (type(size) is not int or size < 0):
                raise ValueError("Unexpected size in Studio file inventory.")
        result.append((archive.dest, task, "asset-intents/" + name, files))
    return result


def exclusive_tasks(db, project):
    return {row[0] for row in db.execute("""
        WITH RECURSIVE owned(id) AS (
            SELECT task_id FROM project_task WHERE project=?
            EXCEPT SELECT task_id FROM project_task WHERE project<>?
        ), retained(id) AS (
            SELECT d.prerequisite FROM dependency d JOIN owned ON owned.id=d.prerequisite
            WHERE d.task_id NOT IN (SELECT id FROM owned)
            UNION
            SELECT d.prerequisite FROM dependency d JOIN retained ON retained.id=d.task_id
            JOIN owned ON owned.id=d.prerequisite
        )
        SELECT id FROM owned EXCEPT SELECT id FROM retained
        """, (project, project))}


def retirement_plan(db, project, records, existing=()):
    """Only release files whose recorded owners and queue references are retiring."""
    exclusive = exclusive_tasks(db, project)
    retiring = {fingerprint(task) for task in exclusive}
    protected = {digest for task, *row in db.execute("SELECT id,payload,result FROM task") if task not in exclusive
                 for value in row if value for digest in HASH.findall(value)}
    claimants = defaultdict(set)
    candidates = {(slot, name): size for slot, name, size in existing}
    manifests = []
    for slot, task, manifest, files in records:
        for name, size in files.items():
            claimants[name].add(task)
            if task in retiring:
                candidates[slot, name] = size or 0
        if task in retiring:
            manifests.append((slot, manifest, 0))
    media = []
    for (slot, name), size in candidates.items():
        parts = name.split("/")
        digest = parts[-2] + parts[-1] if parts[0] == "objects" else parts[-1].split(".")[0]
        if claimants[name] <= retiring and digest not in protected:
            media.append((slot, name, size))
    return sorted(media), sorted(manifests)
