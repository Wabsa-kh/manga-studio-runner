"""Queue a bounded batch of unread original pages from a legacy Drive checkpoint."""
import argparse
import hashlib
import json
import re
from pathlib import Path, PurePosixPath

import requests

PAGE = re.compile(r"^Chapter\s+(\d+(?:\.\d+)*)$", re.I)
IMAGE_SUFFIXES={".png",".jpg",".jpeg",".webp"}

def plan(manifest, manga_id):
    folder=f"manga/{manga_id}/"
    completed={PurePosixPath(row["path"]).stem for row in manifest["files"]
               if row["path"].startswith(folder+"job/pages/") and row["path"].endswith(".json")}
    pages=[]
    for row in manifest["files"]:
        path=PurePosixPath(row["path"])
        if not row["path"].startswith(folder+"source/") or path.suffix.lower() not in IMAGE_SUFFIXES:
            continue
        label=PAGE.fullmatch(path.parent.name)
        if not label or not path.stem.isdecimal():
            continue
        chapter=tuple(int(n) for n in label[1].split("."))
        page_id=f"ch{'.'.join(map(str,chapter))}-p{path.stem}"
        if page_id not in completed:
            pages.append((chapter,int(path.stem),page_id,row["sha256"]))
    pages.sort()
    if len({p[2] for p in pages})!=len(pages):
        raise ValueError("The archive contains conflicting originals for a page. Review before queuing.")
    return [dict(page_id=p,sha256=h,drive_slot=1) for _,_,p,h in pages]

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("checkpoint",type=Path)
    p.add_argument("manga_id")
    p.add_argument("--limit",type=int,default=16)
    p.add_argument("--submit",action="store_true")
    p.add_argument("--access",type=Path,
                   default=Path(__file__).resolve().parent.parent/"setup-private/vnext-cloud-access.json")
    a=p.parse_args()
    if not re.fullmatch(r"[a-f0-9]{12}",a.manga_id) or not 1<=a.limit<=64:
        p.error("Use a legacy manga ID and a limit between 1 and 64.")
    manifest=json.loads((a.checkpoint/"manifest.json").read_bytes())
    library=(a.checkpoint/"library.json").read_bytes()
    expected=next(row["sha256"] for row in manifest["files"] if row["path"]=="library.json")
    if hashlib.sha256(library).hexdigest()!=expected:
        p.error("The library and manifest must be from the same checkpoint.")
    if not any(row["id"]==a.manga_id for row in json.loads(library)["manga"]):
        p.error("Manga ID is absent from the checkpoint.")
    records=plan(manifest,a.manga_id)
    selected=records[:a.limit]
    print(f"{len(records)} unread originals in the checkpoint. Selected {len(selected)}.")
    if selected:print(selected[0]["page_id"],"through",selected[-1]["page_id"])
    if not a.submit:return
    access=json.loads(a.access.read_text())
    url=access["url"].rstrip("/")
    if not re.fullmatch(r"https://[a-z0-9.-]+\.workers\.dev",url):
        p.error("Use the configured Cloudflare dashboard URL.")
    with requests.Session() as session:
        session.auth=("operator",access["password"])
        for record in selected:
            r=session.post(url+"/api/queue",json={"kind":"read_page","payload":record},
                           headers={"Origin":url,"X-Studio-Control":"1"},timeout=20,allow_redirects=False)
            r.raise_for_status()
            print(record["page_id"],"retained" if r.json().get("reused") else "queued")

if __name__=="__main__":
    main()
