"""Associate existing deterministic production receipts with their owning projects."""
import hashlib
import json
import sqlite3
from contextlib import closing

from cloud_production import batches, identity, upscale_id


def assign_projects(path):
    with closing(sqlite3.connect(path, timeout=8)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        catalogs = db.execute("""SELECT id,kind,payload,result FROM task
            WHERE kind IN ('archive_catalog','colab_discover')""").fetchall()
        dependencies = db.execute("SELECT task_id,prerequisite FROM dependency").fetchall()
        for project, kind, raw, result in catalogs:
            spec = json.loads(raw)
            drive = spec["drive_slot"]
            members = {project}
            labels = {}
            chapters = json.loads(result or "{}").get("chapters", [])
            manga = None
            for chapter in chapters:
                key = chapter["url"]
                if key.startswith("legacy:"):
                    manga = key.split(":")[1]
                chapter_id = ("archive_chapter:" if kind == "archive_catalog" else "colab_download:") + identity([key, drive])
                members.add(chapter_id)
                labels[chapter_id] = chapter["name"]
                saved = db.execute("SELECT result FROM task WHERE id=? AND state='done'", (chapter_id,)).fetchone()
                if not saved:
                    continue
                artifacts = json.loads(saved[0]).get("artifacts", [])
                prefix = hashlib.sha256(key.encode()).hexdigest()[:24]
                for i, page in enumerate(artifacts, 1):
                    task_id = f"read:{prefix}-p{i:03}:{page['sha256']}"
                    members.add(task_id)
                    labels[task_id] = f"{chapter['name']} / Page {i}"
                if spec.get("upscale_profiles"):
                    for batch in batches(artifacts):
                        unique = list(dict.fromkeys(page["sha256"] for page in batch))
                        members.add(upscale_id(unique,drive,spec.get("upscale_model")))
            if manga:
                members.update(row[0] for row in db.execute(
                    "SELECT id FROM task WHERE kind IN ('render_legacy','assemble_legacy') AND instr(id,?)>0", (":"+manga+":",)))
            changed = True
            while changed:
                size = len(members)
                members.update(task for task, prerequisite in dependencies if prerequisite in members)
                members.update(prerequisite for task, prerequisite in dependencies
                               if task in members and prerequisite.startswith("tts:"))
                changed = len(members) != size
            db.executemany("""INSERT OR IGNORE INTO project_task(project,task_id)
                SELECT ?,id FROM task WHERE id=?""", ((project, task) for task in members))
            db.executemany("""INSERT OR IGNORE INTO project_task_label(project,task_id,label)
                SELECT project,task_id,? FROM project_task WHERE project=? AND task_id=?""",
                ((label,project,task_id) for task_id,label in labels.items()))
            if kind == "archive_catalog" and not spec.get("production"):
                db.execute("INSERT OR IGNORE INTO control(name,value) VALUES(?,'paused')", ("project:"+project,))
