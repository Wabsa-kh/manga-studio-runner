"""Import an existing checkpoint's private progress summary without copying media."""
import argparse
import json
import re
from collections import defaultdict
from hashlib import sha256
from pathlib import Path, PurePosixPath

from store import Store

def import_checkpoint(store, folder):
    data = (folder / "manifest.json").read_bytes()
    manifest = json.loads(data)
    library = (folder / "library.json").read_bytes()
    expected = next(r["sha256"] for r in manifest["files"] if r["path"] == "library.json")
    if sha256(library).hexdigest() != expected:
        raise ValueError("Library and manifest do not belong to the same checkpoint.")
    counts = defaultdict(lambda: defaultdict(int))
    for row in manifest["files"]:
        match = re.fullmatch(r"manga/([a-f0-9]{12})/(.+)", row["path"])
        if not match:
            continue
        ident, name = match.groups()
        path = PurePosixPath(name)
        if name.startswith("source/") and path.suffix.lower() in {".png",".jpg",".jpeg",".webp"}:
            counts[ident]["pages"] += 1
        elif path.match("job/pages/*.json"):
            counts[ident]["evidence_records"] += 1
        elif path.match("job/units/*/draft.json"):
            counts[ident]["scripts"] += 1
        elif name.startswith("upscaled/") and path.suffix.lower() == ".png":
            counts[ident]["upscaled"] += 1
        elif path.match("job/parts/*/speech/complete.json"):
            counts[ident]["narration"] += 1
        elif path.match("job/parts/*/complete.json"):
            counts[ident]["videos"] += 1
    books = []
    for item in json.loads(library)["manga"]:
        ident = item["id"]
        public = {"id":ident, "title":item["title"], "state":item.get("state","unknown"),
                  "expected_chapters":item.get("expected_chapters"),
                  "downloaded_chapters":item.get("downloaded_chapters",0), **counts[ident]}
        books.append(public)
    fingerprint = sha256(data).hexdigest()
    with store.transaction(True) as db:
        added = db.execute("INSERT OR IGNORE INTO imported_checkpoints VALUES(?,?,?)",
                           (fingerprint, manifest["created"], json.dumps(books))).rowcount
        if added:
            store.event(db,"legacy_checkpoint_imported",{"books":len(books),"files":len(manifest["files"])})
    return len(books)

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    store = Store(Path(__file__).resolve().parent / "state/studio.sqlite")
    print(f"Indexed {import_checkpoint(store,args.folder)} manga from the legacy checkpoint.")
