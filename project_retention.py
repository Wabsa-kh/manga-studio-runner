"""Preview and trash only exclusive media from an explicitly archived VNext project."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory

from cloud_media import Archive


HASH = re.compile(r"[a-f0-9]{64}")


def selected_media(db, project, kinds=None):
    rows = db.execute("""SELECT id,kind,payload,result FROM task WHERE id IN(
      SELECT task_id FROM project_task WHERE project=?) AND state IN ('done','archived')
      AND NOT EXISTS(SELECT 1 FROM project_task WHERE task_id=task.id AND project<>?)
      AND NOT EXISTS(SELECT 1 FROM dependency d WHERE d.prerequisite=task.id AND NOT EXISTS(
        SELECT 1 FROM project_task p WHERE p.task_id=d.task_id AND p.project=?))""",(project,project,project)).fetchall()
    cleanup_kinds = {'colab_download','colab_upscale','render_written','tts'} if kinds is None else kinds
    exclusive = {row[0] for row in rows if row[1] in cleanup_kinds}
    protected = {digest for a,b in db.execute("""SELECT payload,result FROM task WHERE NOT EXISTS(
        SELECT 1 FROM project_task WHERE task_id=task.id AND project=?) OR EXISTS(
        SELECT 1 FROM project_task WHERE task_id=task.id AND project<>?)""",(project,project))
        for value in (a,b) if value for digest in HASH.findall(value)}
    assets = {}
    for key,kind,raw,receipt in rows:
        if key not in exclusive or not receipt:
            continue
        spec,result = json.loads(raw),json.loads(receipt)
        candidates = result.get('artifacts',[]) if kind in {'colab_download','colab_upscale'} else [result]
        for item in candidates:
            digest = item.get('sha256','')
            if not HASH.fullmatch(digest) or digest in protected:
                continue
            name = item.get('object')
            expected = (f'objects/{digest[:2]}/{digest[2:]}' if kind.startswith('colab_') else
                        f'renders/{digest[:2]}/{digest}.mp4' if kind=='render_written' else
                        f'speech/{digest[:2]}/{digest}.wav')
            slot = item.get('storage_slot',result.get('drive_slot',spec.get('drive_slot')))
            if name==expected and slot in range(2,9) and isinstance(item.get('bytes'),int) and item['bytes']>0:
                assets[(slot,name)]=item['bytes']
    return sorted((slot,name,size) for (slot,name),size in assets.items())


def selected_metadata(db, project):
    """Return exact cache addresses for tasks owned solely by a retired project."""
    rows = db.execute("""SELECT id,kind,payload,result FROM task WHERE id IN(
      SELECT task_id FROM project_task WHERE project=?) AND state IN ('done','archived')
      AND NOT EXISTS(SELECT 1 FROM project_task WHERE task_id=task.id AND project<>?)
      AND NOT EXISTS(SELECT 1 FROM dependency d WHERE d.prerequisite=task.id AND NOT EXISTS(
        SELECT 1 FROM project_task p WHERE p.task_id=d.task_id AND p.project=?))""",(project,project,project))
    files = set()
    shared_alignment = {row[0] for row in db.execute("""SELECT json_extract(result,'$.alignment_cache') FROM task t
      WHERE kind='render_written' AND (NOT EXISTS(SELECT 1 FROM project_task WHERE task_id=t.id AND project=?)
      OR EXISTS(SELECT 1 FROM project_task WHERE task_id=t.id AND project<>?))""",(project,project))}
    for task,kind,raw,receipt in rows:
        slot = json.loads(raw).get('drive_slot')
        if slot not in range(2,9):
            continue
        if kind in ('colab_discover','colab_download','colab_upscale','render_written','render_legacy'):
            files.add((slot,f'receipts/{hashlib.sha256(task.encode()).hexdigest()}.json',0))
        signature = json.loads(receipt or '{}').get('alignment_cache') if kind=='render_written' else None
        if signature and signature not in shared_alignment and HASH.fullmatch(signature):
            files.add((slot,f'alignment/{signature[:2]}/{signature}.json',0))
    return sorted(files)


def cleanup_project(queue, project, confirmed, checkpoint):
    key='project_cleanup:'+project
    with closing(sqlite3.connect(queue,timeout=8)) as db:
        if db.execute("SELECT 1 FROM control WHERE name IN (?,?)",('release-plan:'+project,'retirement:'+project)).fetchone():
            raise ValueError('This completed production is waiting for its verified full-video upload.')
        state=db.execute("SELECT value FROM control WHERE name='project:'||?",(project,)).fetchone()
        if state!=('archived',):
            raise ValueError('Archive the project before previewing cleanup.')
        prior=db.execute("SELECT value FROM control WHERE name=?",(key,)).fetchone()
        if db.execute("""SELECT 1 FROM project_task p JOIN task t ON t.id=p.task_id
            WHERE p.project=? AND t.state='running' AND t.expires>unixepoch()""",(project,)).fetchone():
            raise ValueError('Wait until the archived project stops running.')
        plan=selected_media(db,project)
    identity=hashlib.sha256(json.dumps(plan,separators=(',',':')).encode()).hexdigest()
    report={'state':'preview','count':len(plan),'bytes':sum(asset[2] for asset in plan),'id':identity}

    def persist(state):
        report['state']=state
        with closing(sqlite3.connect(queue,timeout=8)) as db, db:
            db.execute("INSERT OR REPLACE INTO control(name,value) VALUES(?,?)",(key,json.dumps(report)))

    saved=json.loads(prior[0]) if prior else {}
    if not confirmed:
        if saved.get('state') in {'trashing','trashed'}:
            return saved
        persist('preview')
        return report
    if confirmed!=identity or saved.get('id')!=identity or not plan or checkpoint is None:
        raise ValueError('The approved cleanup no longer matches the current preview.')
    persist('trashing')
    checkpoint()
    with TemporaryDirectory(prefix='studio-project-trash-') as tmp:
        folder=Path(tmp)
        for slot in sorted({asset[0] for asset in plan}):
            archive=Archive(folder,slot)
            files=folder/'trash-files.txt'
            names=[name for drive,name,_ in plan if drive==slot]
            files.write_text(''.join(name+'\n' for name in names),encoding='ascii')
            archive.call(archive.target,['delete',archive.destination,'--files-from-raw',str(files),'--no-traverse',
                         '--drive-use-trash=true','--max-delete',str(len(names)),'--tpslimit','5'],600)
    persist('trashed')
    return report
