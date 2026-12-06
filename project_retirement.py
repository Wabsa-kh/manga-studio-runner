"""Archive finished parts, then remove a completed title and its private working records."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
import time

from cloud_media import Archive, MediaBlocked, MediaNotFound
from drive_retention import Drive, load_manifests, object_path, prepare_manifests, trash_prepared
from project_retention import selected_media


def save_release_plans(queue, plans):
    if plans:
        with closing(sqlite3.connect(queue, timeout=8)) as db, db:
            db.executemany("INSERT OR IGNORE INTO control(name,value) VALUES(?,?)",
                           (("release-plan:"+project,json.dumps(scopes)) for project,scopes in plans.items()))


def next_finished_project(queue, require_upload, *, only_project=None, finalization_only=False):
    """Check the full frozen release plan after production workers have stopped."""
    with closing(sqlite3.connect(queue, timeout=8)) as db:
        for key, raw in db.execute("SELECT name,value FROM control WHERE name LIKE 'release-plan:%' ORDER BY name"):
            project = key.removeprefix("release-plan:")
            if only_project is not None and project != only_project:
                continue
            if db.execute("SELECT 1 FROM control WHERE name=? AND value='paused'",('project:'+project,)).fetchone():
                continue
            catalog = db.execute("SELECT payload FROM task WHERE id=?", (project,)).fetchone()
            settings = json.loads(catalog[0]) if catalog else {}
            if only_project is None and (finalization_only or settings.get('cleanup_after_upload') is False) and db.execute(
                "SELECT 1 FROM control WHERE name=? AND json_extract(value,'$.final_verified')=1",
                ('retirement:'+project,)).fetchone():
                continue
            scopes = json.loads(raw)
            parts = db.execute("""SELECT state,payload,result FROM task WHERE kind='assemble_written'
                AND json_extract(payload,'$.series')=? ORDER BY json_extract(payload,'$.part')""",(project,)).fetchall()
            if not scopes or len(parts)!=len(scopes) or any(state!='done' or not receipt for state,_,receipt in parts):
                continue
            specs = [json.loads(payload) for _,payload,_ in parts]
            receipts = [json.loads(receipt) for _,_,receipt in parts]
            if [spec['scope']['scope_hash'] for spec in specs] != scopes:
                continue
            if any(not receipt.get('timeline') or not receipt.get('drive_file_id') for receipt in receipts):
                continue
            if require_upload and settings.get('release_mode')!='full_only' and any(not db.execute("""SELECT 1 FROM task WHERE id=? AND kind='publish_private'
                AND state='done' AND json_extract(result,'$.youtube_id') IS NOT NULL""",
                ('publish:'+receipt['sha256'],)).fetchone() for receipt in receipts):
                continue
            if db.execute("""SELECT 1 FROM project_task p JOIN task t ON t.id=p.task_id WHERE p.project=?
                AND t.state NOT IN ('done','omitted','archived') LIMIT 1""",(project,)).fetchone():
                continue
            return project
    return None


def export_stat(drive, path):
    for delay in (0, 10, 30):
        if delay:
            time.sleep(delay)
        try:
            return json.loads(drive.call(drive.target,["lsjson",path,"--stat","--hash"],45))
        except MediaNotFound:
            return None
        except MediaBlocked:
            if delay==30:
                raise


def keep_parts(queue, project, slug, folder):
    with closing(sqlite3.connect(queue,timeout=8)) as db:
        rows = db.execute("""SELECT t.payload,t.result FROM task t JOIN project_task p ON p.task_id=t.id
            WHERE p.project=? AND t.kind IN ('assemble_written','assemble_legacy') AND t.state='done'
            ORDER BY json_extract(t.payload,'$.part')""",(project,)).fetchall()
        uploads = dict(db.execute("""SELECT substr(id,9),json_extract(result,'$.youtube_id') FROM task
            WHERE kind='publish_private' AND state='done'"""))
        shared_ids = {file_id for file_id, in db.execute("""SELECT json_extract(t.result,'$.drive_file_id')
            FROM task t JOIN project_task p ON p.task_id=t.id
            WHERE p.project<>? AND t.kind IN ('assemble_written','assemble_legacy') AND t.state='done'""", (project,))}
    files = []
    for number,(raw,record) in enumerate(rows,1):
        spec,record=json.loads(raw),json.loads(record)
        digest=record["sha256"]
        if (not re.fullmatch(r"[a-f0-9]{64}",digest) or spec["part"]!=f"part-{number:03}"
                or record["object"]!=f"parts/{digest[:2]}/{digest}.mp4" or not record.get("drive_file_id")):
            raise ValueError("The finished parts must be verified and sequential before removing this project.")
        if record['drive_file_id'] in shared_ids:
            raise MediaBlocked("A finished part is also owned by another project. The shared file was kept.")
        drive=Archive(folder,record.get("storage_slot",spec["drive_slot"]))
        name=f"finished/{slug}/Part {number:02}.mp4"
        source=drive.destination+"/"+record["object"]
        target=drive.destination+"/"+name
        stat=export_stat(drive,target)
        if stat and stat.get("ID")!=record["drive_file_id"]:
            raise ValueError("A different export already occupies the intended archive path.")
        if not stat:
            saved=export_stat(drive,source)
            if not saved or saved.get("ID")!=record["drive_file_id"] or saved.get("Size")!=record["bytes"]:
                raise ValueError("The intended source export could not be confirmed.")
            drive.call(drive.target,["moveto",source,target,"--immutable"],180)
            stat=export_stat(drive,target)
        if not stat:
            raise ValueError("Drive could not confirm the moved export.")
        hashes={key.lower().replace('-',''):value.lower() for key,value in stat.get("Hashes",{}).items()}
        if (stat.get("ID")!=record["drive_file_id"] or stat.get("Size")!=record["bytes"]
                or (hashes.get("sha256") and hashes["sha256"]!=digest)):
            raise ValueError("The archived export differs from the verified file.")
        files.append({"part":number,"drive_slot":drive.dest,"object":name,"sha256":digest,
                      "bytes":record["bytes"],"drive_file_id":stat["ID"],"youtube_id":uploads.get(digest),
                      "width":record["width"],"height":record["height"],"duration":record["duration"],"fps":record["fps"],
                      "timeline":record.get("timeline"),"editorial":spec.get("editorial_text")})
        print(f"Verified Part {number:02} on Drive {drive.dest}.",flush=True)
    if not files:
        raise ValueError("No finished videos could be verified.")
    return files


def write_release_index(folder, slug, title, files, final):
    collection={"title":title,"parts":files,"format_version":3}
    if final:
        collection["final"] = final
    manifest=folder/"compilation.json"
    manifest.write_text(json.dumps(collection,ensure_ascii=False,indent=2),encoding="utf-8")
    index=folder/"parts.txt"
    links = [f"Part {row['part']:02} · https://drive.google.com/file/d/{row['drive_file_id']}/view" for row in files]
    slots = {2, *(row['drive_slot'] for row in files)}
    if final:
        links[:0] = [f"Full video on Drive · https://drive.google.com/file/d/{final['drive_file_id']}/view",
                     f"Full video on YouTube · https://www.youtube.com/watch?v={final['youtube_id']}", ""]
        slots.add(final["storage_slot"])
    index.write_text(title+"\n\n"+"\n".join(links)+"\n",encoding="utf-8")
    for slot in sorted(slots):
        drive=Archive(folder,slot)
        base=f"{drive.destination}/finished/{slug}"
        for item in (manifest,index):
            drive.call(drive.target,["copyto",str(item),base+"/"+item.name,"--checksum"],90)
            if drive.call(drive.target,["cat",base+"/"+item.name],60)!=item.read_bytes():
                raise ValueError("The archived compilation index could not be verified.")
        print(f"Verified finished parts and compilation index on Drive {slot} in finished/{slug}.",flush=True)


def finalize_video(folder, slug, title, files, journal, save, deadline):
    from cloud_media import StorageHold
    from cloud_publish import private_video_processed, publish_verified
    from compile_parts import compile_collection, execution_timeout, story_interval
    from render_tasks import inspect_video, media_tools

    intervals = [story_interval(part) for part in files]
    if any(interval is None for interval in intervals):
        raise MediaBlocked("The final compilation needs verified story ranges for all parts.")
    duration = sum(float((end-start)/fps) for start,end,fps in intervals)
    if duration > 12*60*60:
        raise MediaBlocked("The story is longer than YouTube's 12-hour upload limit.")

    archive = Archive(folder, files[0]["drive_slot"])
    receipt = journal.get("final_export")
    local = None
    if not receipt:
        local = folder/"full.mp4"
        drives = {part['drive_slot']: archive.on_slot(part['drive_slot']) for part in files}
        connections = {str(slot): {"config":str(drive.target),"remote":drive.remote} for slot,drive in drives.items()}
        compile_collection({"parts":files}, local, connections, deadline=deadline)
        _, probe = media_tools()
        meta = inspect_video(local, probe)
        if abs(meta['duration'] - duration) > max(1, len(files)*0.1):
            raise MediaBlocked("The final compilation duration does not match the complete story.")
        if local.stat().st_size > 256_000_000_000:
            raise MediaBlocked("The final compilation exceeds YouTube's file-size limit.")
        try:
            receipt = {**meta, **archive.put_video(local,"parts",timeout=execution_timeout(deadline,5400)),
                       "full_compilation":True}
        except StorageHold:
            raise MediaBlocked("A Drive needs enough space to save the final video and resume the upload.") from None
        if not receipt['drive_file_id']:
            raise MediaBlocked("Drive did not identify the verified final video.")
        journal['final_export'] = receipt
        save()

    if not journal.get("youtube_id"):
        journal['youtube_id'] = publish_verified(receipt, receipt['storage_slot'],
            f"{title} | Full Manga Recap"[:100], deadline, local_media=local)
        save()
    youtube_id = journal['youtube_id']
    if not private_video_processed(youtube_id):
        print("The private full video is on YouTube and is still processing. Cleanup will resume on a later run.", flush=True)
        return None

    drive = archive.on_slot(receipt['storage_slot'])
    name = f"finished/{slug}/Full Manga.mp4"
    target = drive.destination+"/"+name
    stat = export_stat(drive,target)
    if not stat:
        source = drive.destination+"/"+receipt['object']
        original = export_stat(drive,source)
        if not original or original.get('ID') != receipt['drive_file_id'] or original.get('Size') != receipt['bytes']:
            raise MediaBlocked("Could not confirm the verified source for the full video archive.")
        drive.call(drive.target,["moveto",source,target,"--immutable"],180)
        stat = export_stat(drive,target)
    if not stat or stat.get('ID') != receipt['drive_file_id'] or stat.get('Size') != receipt['bytes']:
        raise MediaBlocked("The full video archive could not be verified.")
    return {**receipt,"object":name,"youtube_id":youtube_id}


def remove_upload_checkpoints(queue, project, folder, files, final):
    with closing(sqlite3.connect(queue, timeout=8)) as db:
        for part in [*files, final]:
            digest = part['sha256']
            if not re.fullmatch(r'[a-f0-9]{64}',digest) or not part.get('youtube_id'):
                continue
            if db.execute("""SELECT 1 FROM task t WHERE json_extract(t.result,'$.sha256')=?
                AND (NOT EXISTS(SELECT 1 FROM project_task p WHERE p.task_id=t.id AND p.project=?)
                     OR EXISTS(SELECT 1 FROM project_task p WHERE p.task_id=t.id AND p.project<>?)) LIMIT 1""",
                (digest,project,project)).fetchone():
                continue
            drive = Archive(folder, part.get('storage_slot', part.get('drive_slot')))
            path = f"{drive.destination}/private-upload-receipts/{digest}.json"
            if export_stat(drive,path):
                drive.call(drive.target,["deletefile",path,"--drive-use-trash=false"],75)


def remove_internal_parts(folder, slug, files, final):
    for part in files:
        name = f"finished/{slug}/Part {part['part']:02}.mp4"
        if part['object'] != name or part['drive_file_id'] == final['drive_file_id']:
            raise MediaBlocked("An internal part does not match its cleanup record.")
        drive = Archive(folder, part['drive_slot'])
        path = drive.destination+"/"+name
        current = export_stat(drive,path)
        if current:
            if current.get('ID') != part['drive_file_id'] or current.get('Size') != part['bytes']:
                raise MediaBlocked("An internal part changed before cleanup.")
            drive.call(drive.target,["deletefile",path,"--drive-use-trash=false"],75)


def delete_records(queue, project):
    with closing(sqlite3.connect(queue,timeout=8)) as db, db:
        db.execute("PRAGMA secure_delete=ON")
        exclusive = {row[0] for row in db.execute("""SELECT p.task_id FROM project_task p WHERE p.project=?
           AND NOT EXISTS(SELECT 1 FROM project_task x WHERE x.task_id=p.task_id AND x.project<>?)""",(project,project))}
        edges=db.execute("SELECT task_id,prerequisite FROM dependency").fetchall()
        while True:
            retained={parent for child,parent in edges if child not in exclusive and parent in exclusive}
            if not retained:break
            exclusive-=retained
        ids=json.dumps(sorted(exclusive))
        db.execute("DELETE FROM event WHERE task_id IN (SELECT value FROM json_each(?))",(ids,))
        # Quota counters remain valid after deleting identifying project information.
        db.execute("UPDATE request_usage SET task_id='' WHERE task_id IN (SELECT value FROM json_each(?))",(ids,))
        db.execute("DELETE FROM dependency WHERE task_id IN (SELECT value FROM json_each(?))",(ids,))
        db.execute("DELETE FROM project_task_label WHERE project=?",(project,))
        db.execute("DELETE FROM project_task WHERE project=?",(project,))
        db.execute("DELETE FROM task WHERE id IN (SELECT value FROM json_each(?))",(ids,))
        db.execute("DELETE FROM control WHERE name IN (?,?,?,?)",('project:'+project,'project_cleanup:'+project,'retirement:'+project,'release-plan:'+project))
    return len(exclusive)


def remove_working_media(folder, media, purge_working):
    names = folder / 'working-objects.txt'
    for slot in sorted({slot for slot, _, _ in media}):
        drive = Archive(folder, slot)
        selected = [name for store, name, _ in media if store == slot]
        names.write_text(''.join(name + '\n' for name in selected), encoding='ascii')
        trash = 'false' if purge_working else 'true'
        drive.call(drive.target, ['delete', drive.destination, '--files-from-raw', str(names), '--no-traverse',
                   f'--drive-use-trash={trash}', '--max-delete', str(len(selected)), '--tpslimit', '5'], 1200)


def retire(queue, project, checkpoint, *, purge_working=False, force_cleanup=False, allow_cleanup=True,
           reclaim_before_final=False, deadline=float('inf')):
    if not os.environ.get("YOUTUBE_TOKEN_JSON") or not os.environ.get("YOUTUBE_CHANNEL_ID"):
        raise MediaBlocked("Connect the YouTube channel to finish and clean up this title.")
    if next_finished_project(queue, require_upload=True, only_project=project) != project:
        raise ValueError("The complete frozen release plan and part uploads must be verified first.")
    key="retirement:"+project
    with closing(sqlite3.connect(queue,timeout=8)) as db, db:
        found=db.execute("SELECT payload,result FROM task WHERE id=? AND kind IN ('archive_catalog','colab_discover')",(project,)).fetchone()
        if not found:
            raise ValueError("Project already removed or unavailable.")
        if db.execute("""SELECT 1 FROM project_task p JOIN task t ON t.id=p.task_id WHERE p.project=?
                         AND t.state NOT IN ('done','omitted','archived') LIMIT 1""",(project,)).fetchone():
            raise ValueError("Finish all project tasks before removing its working files.")
        spec,catalog=map(json.loads,found)
        title=spec["title"]
        slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-") or hashlib.sha256(project.encode()).hexdigest()[:16]
        old=db.execute("SELECT value FROM control WHERE name=?",(key,)).fetchone()
        journal=json.loads(old[0]) if old else {}
        db.execute("INSERT OR IGNORE INTO control(name,value) VALUES(?,?)",(key,json.dumps(journal)))
        db.execute("INSERT OR REPLACE INTO control(name,value) VALUES(?,'archived')",('project:'+project,))
    checkpoint()
    with TemporaryDirectory(prefix="studio-retire-") as directory:
        folder=Path(directory)

        def save():
            with closing(sqlite3.connect(queue,timeout=8)) as db, db:
                db.execute("INSERT OR REPLACE INTO control(name,value) VALUES(?,?)",(key,json.dumps(journal)))
            checkpoint()

        files = journal.get('release_parts')
        if not files:
            files=keep_parts(queue,project,slug,folder)
            journal['release_parts'] = files
            save()
        if [part["part"] for part in files]!=list(range(1,len(files)+1)):
            raise ValueError("The finished video sequence is incomplete.")
        if (reclaim_before_final and allow_cleanup and purge_working and not journal.get('render_cache_removed')
                and (spec.get('cleanup_after_upload') is not False or force_cleanup)):
            with closing(sqlite3.connect(queue,timeout=8)) as db:
                cache = selected_media(db, project, {'render_written'})
            remove_working_media(folder, cache, purge_working=True)
            journal['render_cache_removed'] = True
            save()
            print(f"Released {len(cache)} rendered clips after verifying the finished parts.",flush=True)
        final = finalize_video(folder,slug,title,files,journal,save,deadline)
        if final is None:
            return
        full_only = spec.get('release_mode') == 'full_only'
        write_release_index(folder,slug,title,[] if full_only else files,final)
        if not journal.get('final_verified'):
            journal['final_verified'] = True
            save()
        print(f"Full video verified on Drive {final['storage_slot']} and privately on YouTube.",flush=True)
        if not allow_cleanup:
            print("Full release verified. Working files are kept for scheduled cleanup.",flush=True)
            return
        if spec.get('cleanup_after_upload') is False and not force_cleanup:
            print("Project cleanup is waiting for the dashboard command.",flush=True)
            return
        if full_only and not journal.get('internal_parts_removed'):
            remove_internal_parts(folder,slug,files,final)
            journal['internal_parts_removed'] = True
            save()
        if not journal.get('upload_checkpoints_removed'):
            remove_upload_checkpoints(queue,project,folder,files,final)
            journal['upload_checkpoints_removed'] = True
            save()
        if not journal.get("working_media_done"):
            with closing(sqlite3.connect(queue,timeout=8)) as db:
                kinds = {'colab_download','colab_upscale','tts'} if journal.get('render_cache_removed') else None
                media=selected_media(db,project,kinds)
            remove_working_media(folder, media, purge_working)
            journal["working_media_done"]=True
            save()
            action = 'Permanently removed' if purge_working else 'Moved to Trash'
            print(f"{action}: {len(media)} working media objects.",flush=True)
        ids={c["url"].split(":")[1] for c in catalog.get("chapters",[]) if c["url"].startswith("legacy:")}
        if ids and not journal.get("legacy_done"):
            if len(ids)!=1 or any(not re.fullmatch(r"[a-f0-9]{12}",slug) for slug in ids):
                raise ValueError("Project has no unambiguous legacy archive prefix.")
            config=folder/"legacy.conf"
            config.write_text(os.environ["MANGA_RCLONE_CONFIG"],encoding="utf-8");config.chmod(0o600)
            source=Drive({"config":str(config),"remote":"gdrive:"},"manga-studio")
            archive_plan=journal.get("legacy")
            if not archive_plan:
                pointers,manifests=load_manifests(source)
                prefix=f"manga/{ids.pop()}/"
                with closing(sqlite3.connect(queue,timeout=8)) as db:
                    protected={digest for row in db.execute("""SELECT payload,result FROM task WHERE NOT EXISTS(
                        SELECT 1 FROM project_task p WHERE p.project=? AND p.task_id=task.id) OR EXISTS(
                        SELECT 1 FROM project_task p WHERE p.project<>? AND p.task_id=task.id)""",(project,project))
                        for raw in row if raw for digest in re.findall(r"[a-f0-9]{64}",raw)}
                protected.update(row["sha256"] for manifest in manifests.values() for row in manifest["files"]
                                 if not row["path"].startswith(prefix))
                targets={row["sha256"] for manifest in manifests.values() for row in manifest["files"]
                         if row["path"].startswith(prefix) and row["sha256"] not in protected}
                compacted={name:{**manifest,"files":[row for row in manifest["files"] if not row["path"].startswith(prefix)]}
                           for name,manifest in manifests.items()}
                archive_plan={"source_pointers":pointers,"new_pointers":prepare_manifests(source,compacted,folder),
                              "state":"archive_prepared","objects":[{"object":object_path(digest)} for digest in sorted(targets)]}
                journal["legacy"]=archive_plan
                save()
            if archive_plan["objects"] and archive_plan.get("state")!="trashed":
                trash_prepared(source,archive_plan,folder,save,timeout=5400)
            journal["legacy_done"]=True
            save()
            print(f"Moved {len(archive_plan['objects'])} legacy working objects to Trash.",flush=True)
    count=delete_records(queue,project)
    checkpoint()
    print(f"Removed {count} project records and their associated dashboard logs.",flush=True)
