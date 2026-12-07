"""Publish an explicitly selected, verified export with a private resumable receipt."""
import base64
from contextlib import closing
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path

import requests

from cloud_media import Archive, MediaBlocked
from manga_bot.publishing import response_ok, session, upload
from youtube_metadata import MetadataSession, chapters_in_scope, upload_snippet


def main():
    if os.environ.get("STUDIO_HOSTED_BACKUP_KEY"):
        publish_from_checkpoint()
        return
    studio = os.environ["STUDIO_URL"].rstrip("/")
    response = requests.get(studio + "/api/status", auth=("operator", os.environ["STUDIO_OPERATOR_PASSWORD"]),
                            timeout=30, allow_redirects=False)
    response.raise_for_status()
    export_id = os.environ["STUDIO_EXPORT_ID"]
    export = next(row for row in response.json()["exports"] if row["id"] == export_id)
    part = json.loads(export["result"])
    video_id = publish_verified(part, int(os.environ["STUDIO_DRIVE_SLOT"]), os.environ["STUDIO_VIDEO_TITLE"])
    print("Private YouTube video:", video_id, flush=True)


def publish_from_checkpoint():
    from asset_ledger import tracking
    from hosted_job import DriveQueue

    ids = [value.strip() for value in os.environ["STUDIO_EXPORT_ID"].split(",")]
    if not 1 <= len(ids) <= 8 or len(ids)!=len(set(ids)) or any(
            not re.fullmatch(r"[a-z0-9:_-]{1,240}",value) for value in ids):
        raise ValueError("Invalid export selection.")
    key=base64.b64decode(os.environ["STUDIO_HOSTED_BACKUP_KEY"],validate=True)
    with tempfile.TemporaryDirectory(prefix="studio-publish-queue-") as root:
        directory=Path(root)
        drive=DriveQueue(directory,os.environ["MANGA_RCLONE_CONFIG_2"],os.environ["MANGA_DRIVE_REMOTE_2"])
        queue=directory/"queue.sqlite"
        drive.load(queue,key,directory/"queue.aes",retry=True)
        with closing(sqlite3.connect(queue)) as db:
            results=[db.execute("""SELECT payload,result FROM task WHERE id=? AND state='done'
              AND kind IN ('assemble_written','assemble_legacy')""",(export_id,)).fetchone() for export_id in ids]
    if any(not result for result in results):
        raise ValueError("Every selected export must be completed.")
    for export_id,(raw,receipt) in zip(ids,results):
        spec,part=json.loads(raw),json.loads(receipt)
        suffix=f" | Manga Recap Part {int(spec['part'].split('-')[-1])}"
        title=(spec.get("title") or "Manga recap")[:100-len(suffix)].rstrip()+suffix
        if len(ids)==1 and os.environ.get("STUDIO_VIDEO_TITLE"):
            title=os.environ["STUDIO_VIDEO_TITLE"][:100]
        with tracking(export_id):
            publish_verified(part,spec["drive_slot"],title,series=spec.get("title"),
                             chapters=chapters_in_scope(spec.get("scope")))
        print("Private YouTube upload confirmed.",flush=True)


def publish_verified(part, drive_slot, title, deadline=float("inf"), *, local_media=None,
                     series=None, chapters=(), markers=()):
    digest = part["sha256"]
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("The export lacks a verified checksum.")
    with tempfile.TemporaryDirectory(prefix="studio-publish-") as root:
        folder = Path(root)
        archive = Archive(folder, int(part.get("storage_slot",drive_slot)))
        receipt = folder / "youtube.json"
        target = archive.destination + "/private-upload-receipts/" + digest + ".json"
        prior = subprocess.run(["rclone", "--config", str(archive.target), "cat", target, "--retries", "1",
                                "--contimeout", "15s", "--timeout", "30s"], capture_output=True, timeout=90)
        saved_state = None
        if prior.returncode == 0:
            receipt.write_bytes(prior.stdout)
            record = json.loads(prior.stdout)
            if record.get("sha256")!=digest or record.get("channel")!=os.environ["YOUTUBE_CHANNEL_ID"] or record.get("privacy")!="private":
                raise MediaBlocked("Private upload receipt had an unexpected video binding.")
            if record.get("state") == "uploaded":
                return record["video_id"]
            saved_state = (record.get("state"), record.get("session"))
        elif not any(marker in prior.stderr.decode(errors="replace").lower()
                     for marker in ("not found", "doesn't exist")):
            raise MediaBlocked("Could not check the private upload receipt.")

        def checkpoint():
            nonlocal saved_state
            record = json.loads(receipt.read_bytes())
            state = (record.get("state"), record.get("session"))
            if saved_state == state:
                return
            archive.call(archive.target, ["copyto", str(receipt), target, "--checksum"], 180)
            copy = archive.call(archive.target, ["cat", target], 120)
            if copy != receipt.read_bytes():
                raise MediaBlocked("Could not verify the saved upload checkpoint.")
            saved_state = state

        local = local_media
        if local is None:
            local = folder / "video.mp4"
            print("Retrieving the verified Drive export.", flush=True)
            timeout = min(5400 if part.get('full_compilation') else 900, deadline-time.time())
            if timeout <= 0:
                raise TimeoutError("The worker ran out of time before downloading the saved upload.")
            archive.get_output("parts", part, local, ".mp4", timeout=timeout)
        snippet = upload_snippet(title, part, series=series, chapters=chapters, markers=markers)
        video = {"path": str(local), "sha256": digest, "title": snippet["title"],
                 "description": snippet["description"], "privacy": "private"}
        print("Uploading privately to the verified channel.", flush=True)
        with session() as client:
            result = upload(video, receipt, os.environ["YOUTUBE_CHANNEL_ID"], checkpoint,
                            MetadataSession(client, snippet), deadline=deadline)
        return result["video_id"]


def private_video_processed(video_id):
    with session() as client:
        response = client.get("https://www.googleapis.com/youtube/v3/videos", params={
            "part": "snippet,status,processingDetails", "id": video_id,
        }, timeout=60)
        response_ok(response)
    items = response.json().get("items", [])
    if len(items) != 1 or items[0].get("id") != video_id:
        return False
    video = items[0]
    if (video.get("snippet", {}).get("channelId") != os.environ["YOUTUBE_CHANNEL_ID"]
            or video.get("status", {}).get("privacyStatus") != "private"):
        raise MediaBlocked("The full upload does not match the configured channel and privacy.")
    state = video.get("status", {}).get("uploadStatus")
    processing = video.get("processingDetails", {}).get("processingStatus")
    if state in {"deleted", "failed", "rejected"} or processing == "failed":
        raise MediaBlocked("YouTube rejected or failed to process the full video.")
    return state == "processed" and processing in {None, "succeeded", "terminated"}


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # OAuth transport exceptions can include the private resumable URL.
        print("Publishing needs attention:", type(error).__name__, flush=True)
        raise SystemExit(1) from None
