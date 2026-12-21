"""Reconcile one-series production from committed receipts. Safe to rerun."""
import hashlib
import json
from contextlib import closing
import re
import sqlite3

from animevideo_upscale import ANIME_UPSCALE
from editorial import DEFAULT_EDITORIAL, part_segments
from part_planner import plan_parts


def identity(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def upscale_id(inputs, drive, model):
    return "colab_upscale:" + identity([inputs, drive, model] if model else [inputs, drive])


def upgrade_unstarted_upscaling(queue):
    """Adopt the new preset for existing titles with no accepted upscale or render work."""
    with closing(sqlite3.connect(queue, timeout=8)) as db, db:
        catalogs = db.execute("""SELECT id,payload FROM task WHERE kind IN ('archive_catalog','colab_discover')
            AND (kind='archive_catalog' OR json_extract(payload,'$.production')=1)
            AND json_array_length(payload,'$.upscale_profiles')>0
            AND json_extract(payload,'$.upscale_model') IS NULL""").fetchall()
        upgraded = 0
        for project, raw in catalogs:
            media = db.execute("""SELECT t.id,t.kind,t.state FROM project_task p JOIN task t ON t.id=p.task_id
                WHERE p.project=? AND t.kind IN ('colab_upscale','render_written','assemble_written')""", (project,)).fetchall()
            if any(kind!='colab_upscale' or state not in ('queued','paused','archived') for _,kind,state in media):
                continue
            db.executemany("""UPDATE task SET state='archived', updated=unixepoch()
                WHERE id=? AND NOT EXISTS(SELECT 1 FROM project_task WHERE task_id=task.id AND project<>?)""",
                ((task,project) for task,_,state in media if state!='archived'))
            for table in ('project_task_label','project_task'):
                db.executemany(f"DELETE FROM {table} WHERE project=? AND task_id=?",
                               ((project,task) for task,_,_ in media))
            db.execute("UPDATE task SET payload=? WHERE id=?", (json.dumps({**json.loads(raw),"upscale_model":ANIME_UPSCALE}),project))
            upgraded += 1
        return upgraded


def recover_speech_holds(db):
    """Move legacy speech verification out of rendering and into resumable TTS work."""
    from cloud_narration import PROFILE

    consumers = db.execute("""SELECT id,state FROM task WHERE kind IN ('render_written','assemble_written')
       AND (state='queued' OR (state='review' AND (
         json_extract(result,'$.reason')='Saved speech needs local lead-in verification before it can be used.'
         OR json_extract(result,'$.reason') LIKE 'Saved speech verification:%'
         OR json_extract(result,'$.reason') LIKE 'Saved speech processing failed:%'
         OR json_extract(result,'$.reason')='Media validation: Speech alignment failed after two local models')))
       AND NOT EXISTS(SELECT 1 FROM control WHERE name IN ('paused','stage:'||task.kind,'stage:tts') AND value='1')
       AND NOT EXISTS(SELECT 1 FROM project_task p JOIN control c ON c.name='project:'||p.project
          WHERE p.task_id=task.id AND c.value IN ('paused','archived'))""").fetchall()
    recovered = 0
    for consumer,state in consumers:
        speech = db.execute("""SELECT t.id,t.payload,t.result FROM dependency d JOIN task t ON t.id=d.prerequisite
             WHERE d.task_id=? AND t.kind='tts' AND t.state='done'
             AND json_extract(t.result,'$.speech_profile')=?""",(consumer,PROFILE)).fetchall()
        # Never replace an audio receipt already handed to an active renderer.
        if any(db.execute("""SELECT 1 FROM dependency d JOIN task t ON t.id=d.task_id
                   WHERE d.prerequisite=? AND t.state='running' LIMIT 1""",(key,)).fetchone()
               for key,_,_ in speech):
            continue
        for key,raw,result in speech:
            body = json.loads(raw)
            receipt = json.loads(result)
            # The raw archive remains available through retries and is still
            # owned by the original task in the media ledger.
            body['repair_speech'] = receipt
            db.execute("""UPDATE task SET state='queued',payload=?,attempts=0,due=unixepoch(),
                updated=unixepoch(),progress=0,worker=NULL,lease=NULL,expires=NULL WHERE id=?""",
                (json.dumps(body),key))
            db.execute("INSERT INTO event(task_id,action,at,detail) VALUES(?,'prepare_saved_speech',unixepoch(),'{}')",(key,))
            recovered += 1
        if state=='review' and (speech or not db.execute("""SELECT 1 FROM event
                WHERE task_id=? AND action='speech_preparation_recovery_v3'""",(consumer,)).fetchone()):
            db.execute("""UPDATE task SET state='queued',attempts=0,due=unixepoch(),updated=unixepoch(),
                progress=0,worker=NULL,lease=NULL,expires=NULL WHERE id=?""",(consumer,))
            db.execute("INSERT INTO event(task_id,action,at,detail) VALUES(?,'speech_preparation_recovery_v3',unixepoch(),'{}')",(consumer,))
            recovered += 1
    alignment = db.execute("""SELECT id FROM task WHERE kind='render_written' AND state='review'
       AND json_extract(result,'$.reason')='Media validation: Speech alignment failed after independent transcription'
       AND NOT EXISTS(SELECT 1 FROM event WHERE task_id=task.id AND action='alignment_speech_recovery_v1')
       AND NOT EXISTS(SELECT 1 FROM control WHERE name IN ('paused','stage:'||task.kind,'stage:tts') AND value='1')
       AND NOT EXISTS(SELECT 1 FROM project_task p JOIN control c ON c.name='project:'||p.project
           WHERE p.task_id=task.id AND c.value IN ('paused','archived'))""").fetchall()
    for (consumer,) in alignment:
        speech = db.execute("""SELECT t.id,t.payload,t.result FROM dependency d JOIN task t ON t.id=d.prerequisite
            WHERE d.task_id=? AND t.kind='tts' AND t.state='done'""",(consumer,)).fetchall()
        if not speech or any(db.execute("""SELECT 1 FROM dependency d JOIN task t ON t.id=d.task_id
                   WHERE d.prerequisite=? AND t.state='running' LIMIT 1""",(key,)).fetchone()
               for key,_,_ in speech):
            continue
        for key,raw,result in speech:
            body = json.loads(raw)
            body.update(direct_speech=True,repair_speech=json.loads(result))
            db.execute("""UPDATE task SET state='queued',payload=?,attempts=0,due=unixepoch(),updated=unixepoch(),
                  progress=0,worker=NULL,lease=NULL,expires=NULL WHERE id=?""",(json.dumps(body),key))
            recovered += 1
        db.execute("""UPDATE task SET state='queued',attempts=0,due=unixepoch(),updated=unixepoch(),
             progress=0,worker=NULL,lease=NULL,expires=NULL WHERE id=?""",(consumer,))
        db.execute("INSERT INTO event(task_id,action,at,detail) VALUES(?,'alignment_speech_recovery_v1',unixepoch(),'{}')",(consumer,))
        recovered += 1
    return recovered


def recover_source_and_metadata(db):
    from cloud_writer import metadata_only, metadata_receipt

    eligible = """NOT EXISTS(SELECT 1 FROM control WHERE name IN ('paused','stage:'||task.kind) AND value='1')
      AND NOT EXISTS(SELECT 1 FROM project_task p JOIN control c ON c.name='project:'||p.project
          WHERE p.task_id=task.id AND c.value IN ('paused','archived'))"""
    # A failed file transfer happens before the provider request. Retry the
    # original content address without regenerating or changing accepted evidence.
    pages=db.execute(f"""UPDATE task SET state='queued',attempts=0,due=unixepoch(),
      updated=unixepoch(),progress=0,worker=NULL,lease=NULL,expires=NULL
      WHERE kind='read_page' AND state='review'
      AND json_extract(result,'$.reason')='Source could not be downloaded and hash-verified.'
      AND NOT EXISTS(SELECT 1 FROM event WHERE task_id=task.id AND action='source_transfer_retry_v1')
      AND NOT EXISTS(SELECT 1 FROM request_usage WHERE task_id=task.id AND (settled IS NULL OR status='unknown'))
      AND {eligible} RETURNING id""").fetchall()
    db.executemany("INSERT INTO event(task_id,action,at,detail) VALUES(?,'source_transfer_retry_v1',unixepoch(),'{}')",pages)
    completed=0
    rows=db.execute(f"""SELECT id,payload FROM task WHERE kind='write_unit'
      AND (state='queued' OR (state='review' AND json_extract(result,'$.reason') LIKE '%Empty narration%'))
      AND {eligible}""").fetchall()
    for task,raw in rows:
        body=json.loads(raw)
        keys=body.get('readings',[])
        if not keys:
            continue
        receipts=db.execute("""SELECT result FROM task WHERE kind='read_page' AND state='done'
          AND id IN (SELECT value FROM json_each(?))""",(json.dumps(keys),)).fetchall()
        if len(receipts)!=len(keys):
            continue
        readings=[json.loads(receipt) for receipt, in receipts]
        if not metadata_only(readings):
            continue
        result=metadata_receipt(body,readings)
        db.execute("""UPDATE task SET state='omitted',result=?,progress=100,updated=unixepoch(),
          worker=NULL,lease=NULL,expires=NULL WHERE id=?""",(json.dumps(result),task))
        db.execute("INSERT INTO event(task_id,action,at,detail) VALUES(?,'metadata_unit_complete',unixepoch(),?)",
                   (task,json.dumps({'reason':result['reason']})))
        completed+=1
    return len(pages)+completed


def recover_missing_media(db):
    """Retry opaque storage failures, and rebuild only a verified missing dependency."""
    old=db.execute("""UPDATE task SET state='queued',attempts=0,due=unixepoch(),updated=unixepoch(),
       progress=0,worker=NULL,lease=NULL,expires=NULL
       WHERE kind IN ('render_written','assemble_written','render_legacy','assemble_legacy') AND state='review'
       AND json_extract(result,'$.reason')='Drive could not find the requested object.'
       AND NOT EXISTS(SELECT 1 FROM event WHERE task_id=task.id AND action='media_lookup_retry_v1')
       AND NOT EXISTS(SELECT 1 FROM control WHERE name IN ('paused','stage:'||task.kind) AND value='1')
       AND NOT EXISTS(SELECT 1 FROM project_task p JOIN control c ON c.name='project:'||p.project
           WHERE p.task_id=task.id AND c.value IN ('paused','archived')) RETURNING id""").fetchall()
    db.executemany("INSERT INTO event(task_id,action,at,detail) VALUES(?,'media_lookup_retry_v1',unixepoch(),'{}')",old)
    repaired=0
    failures=db.execute("""SELECT id,result FROM task WHERE state='review' AND kind IN ('assemble_written','render_written')
        AND json_extract(result,'$.missing_task') IS NOT NULL
        AND NOT EXISTS(SELECT 1 FROM control WHERE name IN ('paused','stage:'||task.kind) AND value='1')
        AND NOT EXISTS(SELECT 1 FROM project_task p JOIN control c ON c.name='project:'||p.project
            WHERE p.task_id=task.id AND c.value IN ('paused','archived'))""").fetchall()
    for consumer,raw in failures:
        failure=json.loads(raw); key=failure['missing_task'];digest=failure['missing_sha256']
        existing=db.execute("""SELECT t.state,json_extract(t.result,'$.sha256'),json_extract(t.payload,'$.media_repair')
            FROM dependency d JOIN task t ON t.id=d.prerequisite WHERE d.task_id=? AND t.id=?""",(consumer,key)).fetchone()
        if existing and (existing[0] in ('queued','running') and existing[2]==digest or existing[0]=='done' and existing[1]!=digest):
            db.execute("""UPDATE task SET state='queued',attempts=0,due=unixepoch(),updated=unixepoch(),
                progress=0,worker=NULL,lease=NULL,expires=NULL WHERE id=?""",(consumer,))
            repaired+=1
            continue
        source=db.execute("""SELECT t.kind,t.payload,t.result FROM dependency d JOIN task t ON t.id=d.prerequisite
          WHERE d.task_id=? AND t.id=? AND t.state='done' AND t.kind IN ('render_written','tts')
          AND json_extract(t.result,'$.sha256')=?
          AND NOT EXISTS(SELECT 1 FROM dependency x JOIN task active ON active.id=x.task_id
                         WHERE x.prerequisite=t.id AND active.state='running')
          AND NOT EXISTS(SELECT 1 FROM control WHERE name='stage:'||t.kind AND value='1')""",(consumer,key,digest)).fetchone()
        if not source or db.execute("SELECT 1 FROM event WHERE task_id=? AND action='missing_media_rebuild' LIMIT 1",(key,)).fetchone():
            continue
        kind,payload,receipt=source;body=json.loads(payload)
        body['media_repair']=digest
        if kind=='tts':
            body.update(direct_speech=True,direct_validation_retries=0,repair_speech=json.loads(receipt))
        db.execute("""UPDATE task SET state='queued',payload=?,attempts=0,due=unixepoch(),updated=unixepoch(),
            progress=0,worker=NULL,lease=NULL,expires=NULL WHERE id=?""",(json.dumps(body),key))
        db.execute("INSERT INTO event(task_id,action,at,detail) VALUES(?,'missing_media_rebuild',unixepoch(),?)",
                   (key,json.dumps({'sha256':digest})))
        db.execute("""UPDATE task SET state='queued',attempts=0,due=unixepoch(),updated=unixepoch(),
            progress=0,worker=NULL,lease=NULL,expires=NULL WHERE id=?""",(consumer,))
        repaired+=2
    return len(old)+repaired


def recover_known_holds(queue):
    """Recover known failures without dropping evidence or clearing request receipts."""
    with closing(sqlite3.connect(queue,timeout=8)) as db, db:
        speech = recover_speech_holds(db)
        source_and_metadata = recover_source_and_metadata(db)
        media_recovery = recover_missing_media(db)
        short_alignment = db.execute("""UPDATE task SET state='queued',attempts=0,due=unixepoch(),
          updated=unixepoch(),progress=0,worker=NULL,lease=NULL,expires=NULL
          WHERE state='review' AND kind='render_written'
          AND json_extract(result,'$.reason')='Media validation: Speech alignment failed after two local models'
          AND EXISTS(SELECT 1 FROM dependency d JOIN task w ON w.id=d.prerequisite
             WHERE d.task_id=task.id AND w.kind='write_unit' AND w.state='done'
             AND json_array_length(w.result,'$.draft.beats')=1)""").rowcount
        transfer = db.execute("""UPDATE task SET state='queued',attempts=0,due=unixepoch(),
          updated=unixepoch(),progress=0,worker=NULL,lease=NULL,expires=NULL
          WHERE state='review' AND kind IN ('render_written','render_legacy','assemble_written','assemble_legacy')
          AND json_extract(result,'$.reason') IN ('Drive operation copyto timed out.',
            'Drive operation copyto failed: transfer or verification error.')""").rowcount
        shorter_wait = db.execute("""UPDATE task SET due=updated+180
          WHERE state='queued' AND kind IN ('colab_discover','colab_download') AND due>updated+180
          AND json_extract(result,'$.reason')='Drive receipt lookup timed out.'""").rowcount
        rows = db.execute("""SELECT id FROM task WHERE state='review' AND (
          (kind IN ('assemble_written','assemble_legacy','render_written','render_legacy','tts') AND
           (json_extract(result,'$.reason') LIKE '%insufficient room including the 1 GiB reserve%'
            OR json_extract(result,'$.reason') LIKE 'The selected Drive needs%GiB free%'
            OR json_extract(result,'$.reason') LIKE 'Drive operation % failed: rate limit.'
            OR json_extract(result,'$.reason')='Drive operation copyto timed out.'
            OR json_extract(result,'$.reason')='Drive operation copyto failed: transfer or verification error.'))
          OR (kind='colab_upscale' AND json_extract(result,'$.reason')='The runtime returned without a verified output receipt.')
          OR (kind='render_written' AND json_extract(result,'$.reason')='Worker error: Attention')
          OR (kind IN ('read_page','write_unit','tts','render_written','assemble_written')
            AND json_extract(result,'$.reason')='Worker error: TimeoutExpired'
            AND (kind<>'read_page' OR EXISTS(SELECT 1 FROM project_task p WHERE task_id=task.id AND NOT EXISTS(
              SELECT 1 FROM control WHERE name='project:'||p.project AND value IN ('paused','archived'))))
            AND NOT EXISTS(SELECT 1 FROM request_usage WHERE task_id=task.id AND (settled IS NULL OR status='unknown')))
          OR (kind='write_unit' AND (json_extract(result,'$.reason') LIKE 'Writer validation recovery exhausted%source commentary in narration%'
              OR json_extract(result,'$.reason')='Writer content screening rejected this unit.')
            AND NOT EXISTS(SELECT 1 FROM request_usage WHERE task_id=task.id AND settled IS NULL))
          OR (kind='write_unit' AND json_extract(result,'$.reason')='Writer source could not be hash-verified.'
            AND NOT EXISTS(SELECT 1 FROM request_usage WHERE task_id=task.id)))
          AND NOT EXISTS(SELECT 1 FROM event WHERE task_id=task.id AND action='automatic_recovery_v1')""").fetchall()
        for task, in rows:
            db.execute("UPDATE task SET state='queued',attempts=0,due=unixepoch(),updated=unixepoch(),progress=0 WHERE id=?",(task,))
            db.execute("INSERT INTO event(task_id,action,at,detail) VALUES(?,'automatic_recovery_v1',unixepoch(),'{}')",(task,))
        recovered = db.execute("""UPDATE task SET state='queued',attempts=0,due=0,updated=unixepoch(),
          worker=NULL,lease=NULL,expires=NULL,progress=0,
          payload=json_set(payload,CASE kind WHEN 'read_page' THEN '$.prefer_alternate_reader'
                                             ELSE '$.prefer_evidence_writer' END,json('true'))
          WHERE state='review' AND updated<=unixepoch()-600
          AND ((kind='read_page' AND json_extract(result,'$.reason') LIKE 'Provider acceptance is unknown%')
            OR (kind='write_unit' AND json_extract(result,'$.reason') LIKE 'Writer acceptance is unknown%'))
          AND (SELECT count(*) FROM request_usage WHERE task_id=task.id AND status='unknown')=2
          AND NOT EXISTS(SELECT 1 FROM request_usage WHERE task_id=task.id AND settled IS NULL)
          AND NOT EXISTS(SELECT 1 FROM control WHERE name IN ('paused','stage:'||task.kind) AND value='1')
          AND (NOT EXISTS(SELECT 1 FROM project_task WHERE task_id=task.id)
            OR EXISTS(SELECT 1 FROM project_task p WHERE p.task_id=task.id AND NOT EXISTS(
              SELECT 1 FROM control WHERE name='project:'||p.project AND value IN ('paused','archived'))))
          AND NOT EXISTS(SELECT 1 FROM event WHERE task_id=task.id AND action IN
            ('generation_timeout_recovery','reader_operator_retry','writer_operator_retry'))
          RETURNING id""").fetchall()
        db.executemany("INSERT INTO event(task_id,action,at,detail) VALUES(?,'generation_timeout_recovery',unixepoch(),'{}')",recovered)
    return len(rows)+len(recovered)+shorter_wait+transfer+short_alignment+speech+source_and_metadata+media_recovery


def parallel_writer_context(queue):
    """Replace draft-only barriers with prior source evidence; keep stable task IDs."""
    with closing(sqlite3.connect(queue,timeout=8)) as db, db:
        rows = db.execute("SELECT id,payload FROM task WHERE kind='write_unit' AND state='queued' AND json_extract(payload,'$.context_readings') IS NULL").fetchall()
        for task, raw in rows:
            body = json.loads(raw)
            context = []
            for previous in body.get('previous', []):
                row = db.execute('SELECT payload FROM task WHERE id=? AND kind=\'write_unit\'', (previous,)).fetchone()
                if row:
                    context.extend(json.loads(row[0]).get('readings', []))
            context = list(dict.fromkeys(context))
            db.executemany('INSERT OR IGNORE INTO dependency VALUES(?,?)', ((task, page) for page in context))
            db.executemany('DELETE FROM dependency WHERE task_id=? AND prerequisite=?', ((task, prior) for prior in body.get('previous', [])))
            body['context_readings'] = context
            db.execute('UPDATE task SET payload=?,priority=? WHERE id=?', (json.dumps(body),int(body['unit'].split('-')[-1]),task))
        return len(rows)


def prepare_editorial_defaults(queue):
    with closing(sqlite3.connect(queue,timeout=8)) as db, db:
        db.execute("""UPDATE task SET payload=json_set(payload,'$.editorial',json(?))
          WHERE kind IN ('archive_catalog','colab_discover') AND json_extract(payload,'$.editorial') IS NULL
            AND NOT EXISTS(SELECT 1 FROM project_task p JOIN task member ON member.id=p.task_id
              WHERE p.project=task.id AND member.kind IN ('render_written','render_legacy','assemble_written','assemble_legacy'))""",
                   (json.dumps(DEFAULT_EDITORIAL),))


def queue_private_exports(queue):
    """Pair each completed part to its own resumable private upload, once per video hash."""
    with closing(sqlite3.connect(queue,timeout=8)) as db, db:
        rows = db.execute("""SELECT t.id,t.payload,t.result FROM task t
          WHERE t.kind='assemble_written' AND t.state='done' AND EXISTS (
            SELECT 1 FROM project_task p LEFT JOIN task catalogue ON catalogue.id=p.project
            WHERE p.task_id=t.id AND coalesce(json_extract(catalogue.payload,'$.release_mode'),'parts_and_full')<>'full_only' AND NOT EXISTS(
              SELECT 1 FROM control WHERE name='project:'||p.project AND value IN ('paused','archived')))
          ORDER BY json_extract(t.payload,'$.part')""").fetchall()
        queued = 0
        for export,body,receipt in rows:
            part, file = json.loads(body), json.loads(receipt)
            digest = file.get("sha256", "")
            slot = file.get("storage_slot",part.get("drive_slot"))
            label = part.get("part","")
            if (not re.fullmatch(r"[0-9a-f]{64}",digest) or slot not in range(2,9)
                    or not re.fullmatch(r"part-[0-9]{3,}",label) or not file.get("drive_file_id")):
                continue
            number = int(label.split("-")[-1])
            suffix = f" | Manga Recap Part {number}"
            title = (part.get('title') or 'Manga recap')[:100-len(suffix)].rstrip()+suffix
            task = "publish:"+digest
            cursor = db.execute("""INSERT OR IGNORE INTO task(id,kind,payload,priority,state,due,updated)
              VALUES(?,'publish_private',?,?,'queued',unixepoch(),unixepoch())""",
              (task,json.dumps({"drive_slot":slot,"title":title}),number))
            db.execute("INSERT OR IGNORE INTO dependency VALUES(?,?)",(task,export))
            queued += cursor.rowcount
    return queued


def batches(artifacts):
    batch = []
    size = 0
    for item in artifacts:
        if batch and (len(batch) >= 18 or size + item["bytes"] > 12_000_000):
            yield batch
            batch = []
            size = 0
        batch.append(item)
        size += item["bytes"]
    if batch:
        yield batch


def reconcile(cloud):
    finished_plans = {}
    def lookup(ids):
        rows = []
        for start in range(0, len(ids), 150):
            rows.extend(cloud("/worker/production-state", {"ids": ids[start:start + 150]})["tasks"])
        return {row["id"]: row for row in rows}

    for catalog in cloud("/worker/production-series", {})["series"]:
        spec = json.loads(catalog["payload"])
        presentation = dict(spec.get('editorial') or {})
        directions = {role: presentation.get(role+'_direction','').strip() for role in ('intro','outro','cta')
                      if not presentation.get(role,'').strip() and presentation.get(role+'_direction','').strip()
                      and (role!='outro' or presentation.get('include_outro',True))
                      and (role!='cta' or presentation.get('subscribe',True))}
        editorial_ready = True
        if directions and spec.get('release_mode')!='full_only':
            editorial = cloud('/worker/production-editorial', {'series':catalog['id'], 'title':spec['title'], 'directions':directions})
            editorial_ready = editorial['state'] in ('done','omitted')
            if editorial['state']=='done':
                presentation.update(json.loads(editorial['result'])['messages'])
        chapters = json.loads(catalog["result"])["chapters"]
        drive = spec["drive_slot"]
        archive = spec.get("archive", "vnext")
        download_kind = "archive_chapter" if archive == "legacy" else "colab_download"
        download_ids = [download_kind + ":" + identity([chapter["url"], drive]) for chapter in chapters]
        downloads = lookup(download_ids)
        unit_number = 0
        writers = []
        plans = {}
        gpu_jobs = {}
        profiles = spec.get("upscale_profiles") or []
        model = spec.get("upscale_model") if profiles else None
        all_downloaded = True
        for chapter, job_id in zip(chapters, download_ids):
            row = downloads.get(job_id)
            if not row or row["state"] != "done":
                all_downloaded = False
                break
            receipt = json.loads(row["result"])
            prefix = hashlib.sha256(chapter["url"].encode()).hexdigest()[:24]
            artifacts = [
                {"read_id": f"read:{prefix}-p{i:03}:{item['sha256']}", **item}
                for i, item in enumerate(receipt["artifacts"], 1)
            ]
            for batch in batches(artifacts):
                unit_number += 1
                body = {
                    "unit": f"unit-{unit_number:04}",
                    "chapters": [chapter["name"]],
                    "readings": [page["read_id"] for page in batch],
                    "previous": writers[-12:],
                }
                if spec.get("lead") and len(writers) < 12:
                    body["lead"] = spec["lead"]
                writer = "write:" + identity(body)
                writers.append(writer)
                plans[writer] = body
                if profiles:
                    unique = list(dict.fromkeys(page["sha256"] for page in batch))
                    gpu_body = {"inputs": unique, "drive_slot": drive, "input_archive": archive,
                                "colab_slot": profiles[(unit_number - 1) % len(profiles)],
                                "upscale_profiles": profiles}
                    if model:
                        gpu_body["upscale_model"] = model
                    gpu_id = upscale_id(unique, drive, model)
                    gpu_jobs[writer] = (gpu_id, gpu_body)

        writer_status = lookup(writers)
        for writer in [key for key in writers if key not in writer_status][:12]:
            result = cloud("/worker/production-write", {"payload": plans[writer]})
            if result["id"] != writer:
                raise ValueError("Unexpected writer identity.")
        planned = cloud("/worker/production-frozen", {"series": catalog["id"]})
        frozen = planned["parts"]
        frozen_renders = set(planned.get("renders", []))
        variants={}
        renders={}
        for writer in writers:
            base=f"render:{drive}:{writer[6:]}"
            preferred=base+(f":{model or 'upscaled'}" if writer in gpu_jobs else "")
            variants[writer]=list(dict.fromkeys([preferred,base,base+":"+ANIME_UPSCALE,base+":upscaled"]))
            renders[writer]=preferred
        render_status=lookup(list({variant for group in variants.values() for variant in group}))
        for writer,group in variants.items():
            saved=next((item for item in group if item in frozen_renders),None)
            if saved is None:
                saved=next((item for item in group if render_status.get(item,{}).get("state")=="done"),None)
            if saved:
                renders[writer]=saved
                gpu_jobs.pop(writer,None)

        for writer,row in writer_status.items():
            if row['state']=='omitted' and json.loads(row['result'] or '{}').get('omission')=='metadata_only':
                gpu_jobs.pop(writer,None)
        gpu_status = lookup(list({job[0] for job in gpu_jobs.values()}))
        queued_gpu = set()
        for gpu_id, gpu_body in gpu_jobs.values():
            if gpu_id in gpu_status or gpu_id in queued_gpu:
                continue
            if len(queued_gpu) >= 12:
                break
            reply = cloud("/worker/production-upscale", {"kind": "colab_upscale", "payload": gpu_body})
            if reply["id"] != gpu_id:
                raise ValueError("Unexpected upscale identity.")
            queued_gpu.add(gpu_id)

        rendered = []
        blocked = False
        new_renders = 0
        for writer in writers:
            row = writer_status.get(writer)
            if row and row['state']=='omitted' and json.loads(row['result'] or '{}').get('omission')=='metadata_only':
                continue
            if row is None or row["state"] != "done":
                blocked = True
                continue
            render = renders[writer]
            old = render_status.get(render)
            if old is None:
                upscale = gpu_jobs[writer][0] if writer in gpu_jobs else None
                if new_renders < 12 and (upscale is None or upscale in gpu_status or upscale in queued_gpu):
                    cloud("/worker/production-render", {"writer": writer, "drive_slot": drive, "upscale": upscale})
                    new_renders += 1
                blocked = True
            elif old["state"] == "done":
                if not blocked:
                    receipt = json.loads(old["result"])
                    rendered.append({**receipt, "id": receipt["unit"], "render": render,
                                     "duration_seconds": receipt["duration"]})
            else:
                blocked = True
        if rendered:
            render_ids = {entry["id"]: entry["render"] for entry in rendered}
            complete = all_downloaded and not blocked
            minimum, maximum = spec.get("part_minutes", [45, 60])
            plan = plan_parts(rendered, complete=complete, frozen=frozen,
                              minimum=minimum, maximum=maximum)
            parts = plan["parts"]
            previous_count = sum(len(part["units"]) for part in frozen)
            if not editorial_ready:
                continue
            for number, part in enumerate(parts[len(frozen):], spec.get("first_part", 1) + len(frozen)):
                control={}
                if spec.get('release_mode')!='full_only' and isinstance(spec.get("editorial"),dict):
                    prior = rendered[previous_count-1].get("recap_tail","") if previous_count else ""
                    final = complete and previous_count+len(part["units"])==len(rendered)
                    control["editorial"] = part_segments(presentation,prior,final)
                    control['card_style'] = presentation.get('card_style','manga')
                cloud("/worker/production-assemble", {
                    "part": f"part-{number:03}", "drive_slot": drive, "title": spec.get("title"),
                    "series": catalog["id"], "scope": part,
                    "renders": [render_ids[unit["id"]] for unit in part["units"]],
                    **control,
                })
                previous_count += len(part["units"])
            if complete and not plan["unassigned_units"] and spec.get("first_part", 1) == 1:
                finished_plans[catalog["id"]] = [part["scope_hash"] for part in parts]
    return finished_plans


if __name__ == "__main__":
    from cloud_runner import cloud
    reconcile(cloud)
