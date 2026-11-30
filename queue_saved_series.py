"""Register a saved title for VNext without copying or rereading its original pages."""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath

import requests

from queue_checkpoint import IMAGE_SUFFIXES, PAGE


def build(manifest, manga):
    root = f"manga/{manga}/"
    saved = {PurePosixPath(row["path"]).stem: row["sha256"] for row in manifest["files"]
             if row["path"].startswith(root + "job/pages/") and row["path"].endswith(".json")}
    chapters = {}
    for row in manifest["files"]:
        path = PurePosixPath(row["path"])
        if not row["path"].startswith(root + "source/") or path.suffix.lower() not in IMAGE_SUFFIXES:
            continue
        matched = PAGE.fullmatch(path.parent.name)
        if not matched or not path.stem.isdecimal():
            continue
        chapter = tuple(map(int, matched[1].split(".")))
        label = ".".join(map(str, chapter))
        record = {"sha256": row["sha256"], "bytes": row["size"],
                  "evidence": saved.get(f"ch{label}-p{path.stem}")}
        chapters.setdefault(chapter, []).append((int(path.stem), record))
    result = []
    for chapter, pages in sorted(chapters.items()):
        ordered = sorted(pages, key=lambda row: row[0])
        if [number for number, _ in ordered] != list(range(1, len(ordered) + 1)):
            raise ValueError(f"Chapter {chapter} is missing originals or contains conflicting page numbers.")
        label = ".".join(map(str, chapter))
        result.append({"key": f"legacy:{manga}:{label}", "name": f"Chapter {label}",
                       "artifacts": [record for _, record in ordered]})
    return result


if __name__ == "__main__":
    import re

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkpoint", type=Path)
    parser.add_argument("manga")
    parser.add_argument("--manifest-sha", required=True)
    parser.add_argument("--drive", type=int, choices=(2, 3, 4), default=2)
    parser.add_argument("--colab", type=int, nargs="*", choices=(2, 3, 4), default=(2, 3))
    parser.add_argument("--after-chapter", help="Resume after this complete chapter.")
    parser.add_argument("--after-unit", help="Carry forward this accepted legacy script.")
    parser.add_argument("--first-part", type=int, default=1)
    parser.add_argument("--submit", action="store_true")
    args = parser.parse_args()
    archive = (args.checkpoint / "manifest.json").read_bytes()
    if hashlib.sha256(archive).hexdigest() != args.manifest_sha:
        parser.error("Use the original verified manifest bytes for this checkpoint.")
    manifest = json.loads(archive)
    library = (args.checkpoint / "library.json").read_bytes()
    if hashlib.sha256(library).hexdigest() != next(row["sha256"] for row in manifest["files"] if row["path"] == "library.json"):
        parser.error("The library must belong to the verified manifest.")
    item = next((row for row in json.loads(library)["manga"] if row["id"] == args.manga), None)
    if not item or not item.get("download_complete"):
        parser.error("The title needs a completed download receipt before import.")
    chapters = build(manifest, args.manga)
    if len(chapters) != item["downloaded_chapters"]:
        parser.error("Archived source chapter count differs from the download receipt.")
    if args.after_chapter:
        edge = next((i for i, chapter in enumerate(chapters) if chapter["name"] == "Chapter " + args.after_chapter), None)
        if edge is None or edge + 1 == len(chapters):
            parser.error("Continuation needs a known completed chapter and remaining source.")
        chapters = chapters[edge + 1:]
    lead = None
    if args.after_unit:
        name = f"manga/{args.manga}/job/units/{args.after_unit}/draft.json"
        lead = next((row["sha256"] for row in manifest["files"] if row["path"] == name), None)
        if lead is None:
            parser.error("The preceding accepted draft is missing from the checkpoint.")
    flat = [record for chapter in chapters for record in chapter["artifacts"]]
    print({"title": item["title"], "chapters": len(chapters), "originals": len(flat),
           "saved_evidence_candidates": sum(bool(page["evidence"]) for page in flat)})
    if args.submit:
        access = json.loads((Path(__file__).resolve().parent.parent / "setup-private/vnext-cloud-access.json").read_text())
        url = access["url"].rstrip("/")
        if not re.fullmatch(r"https://[a-z0-9.-]+\.workers\.dev", url):
            parser.error("Use the configured Cloudflare URL.")
        response = requests.post(url + "/api/import-series",
            json={"manifest": args.manifest_sha, "title": item["title"], "drive_slot": args.drive,
                  "upscale_profiles": args.colab, "chapters": chapters, "first_part": args.first_part, "lead": lead},
            headers={"Origin": url, "X-Studio-Control": "1"},
            auth=("operator", access["password"]), timeout=45, allow_redirects=False)
        response.raise_for_status()
        print(response.json())
