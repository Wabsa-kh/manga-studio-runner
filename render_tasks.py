"""Queue and execute a frozen set of V11 render units and join their receipts."""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from store import Store

ROOT = Path(__file__).resolve().parent
ROLES = ("render_unit", "assemble_part", "archive_part")

class MediaError(ValueError):
    pass

def hash_file(path):
    with Path(path).open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()

def media_tools():
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise MediaError("Install ffmpeg and ffprobe before running media tasks.")
    return ffmpeg, ffprobe

def enqueue_part(store, path, archive_resource=None):
    manifest = json.loads(path.read_text(encoding="utf-8-sig"))
    units = manifest["units"]
    if not units:
        raise MediaError("A part needs at least one render unit.")
    if archive_resource:
        remote=store.resource(archive_resource)
        if not remote or remote["kind"]!="drive" or not remote["enabled"]:
            raise MediaError("Select an enabled Drive profile for the archive.")
    specs = []
    for row in units:
        plan = (path.parent / row["plan"]).resolve(strict=True)
        audio = (path.parent / row["audio"]).resolve(strict=True)
        data = json.loads(plan.read_text(encoding="utf-8-sig"))
        if not data.get("shots") or data.get("duration", 0) <= 0:
            raise MediaError("Each render unit needs a valid frozen camera plan.")
        sources = {}
        for shot in data["shots"]:
            source = (plan.parent / shot["source_path"]).resolve(strict=True)
            if source not in sources:
                sources[source] = hash_file(source)
            if sources[source] != shot["source_sha256"]:
                raise MediaError("A source image differs from the camera plan checksum.")
        specs.append({"plan": str(plan), "audio": str(audio), "plan_sha":hash_file(plan),
                      "audio_sha":hash_file(audio)})
    key = hashlib.sha256(json.dumps(specs, sort_keys=True).encode()).hexdigest()
    task_ids = [store.enqueue(f"render:{key}:{index}", "render_unit", spec, priority=0)
                for index, spec in enumerate(specs)]
    assembly=store.enqueue(f"assembly:{key}", "assemble_part",
                           {"title":str(manifest.get("title","Part"))[:100],"ordered":task_ids},
                           priority=0, depends=task_ids)
    if archive_resource:
        store.enqueue(f"archive:{key}:{archive_resource}", "archive_part", {"assembly":assembly},
                      resource=archive_resource, priority=1, depends=(assembly,))
    return assembly

def inspect_video(path, ffprobe):
    output = subprocess.check_output([ffprobe,"-v","error","-show_streams","-show_format",
                                      "-of","json",str(path)],timeout=45)
    data = json.loads(output)
    video = next((s for s in data["streams"] if s["codec_type"]=="video"), None)
    audio = next((s for s in data["streams"] if s["codec_type"]=="audio"), None)
    if not video or not audio:
        raise MediaError("The video must have picture and narration.")
    return {"width":video["width"],"height":video["height"],"fps":video["r_frame_rate"],
            "video_codec":video["codec_name"],"pixel_format":video["pix_fmt"],
            "audio_codec":audio["codec_name"],"audio_rate":audio["sample_rate"],
            "audio_channels":audio["channels"],"duration":float(data["format"]["duration"])}

def render_unit(spec, target):
    plan=Path(spec["plan"])
    audio=Path(spec["audio"])
    if hash_file(plan)!=spec["plan_sha"] or hash_file(audio)!=spec["audio_sha"]:
        raise MediaError("The frozen camera plan or narration changed. Queue a new revision.")
    legacy=Path(os.environ.get("MANGA_STUDIO_LEGACY_REPO", ROOT.parent/"manga-studio-public"))
    if not (legacy/"manga_bot/render_v11.py").is_file():
        raise MediaError("Set MANGA_STUDIO_LEGACY_REPO to the existing renderer checkout.")
    code = """import json,sys
from pathlib import Path
from manga_bot.render_v11 import render
plan,audio,target=map(Path,sys.argv[1:])
data=json.loads(plan.read_text(encoding='utf-8-sig'))
for shot in data['shots']:
    shot['source_path']=str((plan.parent/shot['source_path']).resolve())
render(data,audio,target)
"""
    env={**os.environ,"PYTHONPATH":str(legacy)}
    python=os.environ.get("MANGA_STUDIO_RENDER_PYTHON",sys.executable)
    with (target/"render.log").open("wb") as log:
        result=subprocess.run([python,"-c",code,str(plan),str(audio),str(target)],env=env,
                              stdout=log,stderr=log,timeout=4*3600)
    if result.returncode:
        raise MediaError("V11 render failed. See render.log in this attempt folder.")
    if hash_file(plan)!=spec["plan_sha"] or hash_file(audio)!=spec["audio_sha"]:
        raise MediaError("An input changed while rendering.")
    return target/"video.mp4"

def assemble_part(store,task,spec,target,ffmpeg):
    outputs=store.prerequisite_outputs(task)
    videos=[]
    format_keys=("width","height","fps","video_codec","pixel_format","audio_codec","audio_rate","audio_channels")
    formats=set()
    for ident in spec["ordered"]:
        row=outputs[ident]
        path=Path(row["path"])
        if hash_file(path)!=row["sha256"]:
            raise MediaError("A rendered unit failed verification before assembly.")
        videos.append(path)
        formats.add(tuple(row[key] for key in format_keys))
    if len(formats)!=1:
        raise MediaError("Rendered units have different audio or video formats.")
    file_list=target/"segments.txt"
    def entry(path):
        return "file '"+path.as_posix().replace("'", "'\\''")+"'\n"
    file_list.write_text("".join(entry(p) for p in videos),encoding="utf-8")
    result=target/"video.mp4"
    with (target/"assemble.log").open("wb") as log:
        command=[ffmpeg,"-v","error","-f","concat","-safe","0","-i",str(file_list),
                 "-map","0:v:0","-map","0:a:0","-c","copy","-movflags","+faststart",str(result)]
        if subprocess.run(command,stdout=log,stderr=log,timeout=1800).returncode:
            raise MediaError("Assembly failed. See assemble.log in this attempt folder.")
    return result

def archive_part(store,task):
    from workers import rclone_path, execute as check_drive
    spec=json.loads(task["payload"])
    asset=store.prerequisite_outputs(task)[spec["assembly"]]
    source=Path(asset["path"])
    if hash_file(source)!=asset["sha256"]:
        raise MediaError("The local video checksum changed. Archive upload cancelled.")
    remote=store.resource(task["resource_id"])
    capacity=check_drive(remote)
    required=asset["bytes"]+1024**3
    if capacity.get("free",0)<required:
        raise MediaError(f"Drive needs {required/1024**3:.2f} GiB free with the reserve. The verified video remains local.")
    conf=remote["reference"]
    name=json.loads(remote["settings"])["remote"]
    digest=asset["sha256"]
    target=f"{name}manga-studio-vnext/artifacts/{digest[:2]}/{digest}.mp4"
    base=[rclone_path(),"--config",conf,"--retries","2","--timeout","1m"]
    copy=subprocess.run([*base,"copyto",str(source),target,"--immutable","--checksum"],
                        capture_output=True,timeout=3600)
    if copy.returncode:raise MediaError("Drive transfer failed. The verified video remains local.")
    stat=subprocess.run([*base,"lsjson",target,"--stat","--hash"],capture_output=True,timeout=45)
    if stat.returncode:raise MediaError("Drive copy could not be verified.")
    row=json.loads(stat.stdout)
    with source.open("rb") as stream:
        md5=hashlib.file_digest(stream,"md5").hexdigest()
    if row.get("Size")!=asset["bytes"] or {k.lower():v for k,v in row.get("Hashes",{}).items()}.get("md5","").lower()!=md5:
        raise MediaError("Drive copy checksum could not be confirmed.")
    return {"drive":remote["name"],"object":target.split(":",1)[1],"sha256":digest,"bytes":asset["bytes"]}

def execute(store, task):
    if task["kind"]=="archive_part":return archive_part(store,task)
    ffmpeg,ffprobe=media_tools()
    target=store.path.parent/"artifacts"/task["id"]/task["lease"]
    target.mkdir(parents=True,exist_ok=False)
    spec=json.loads(task["payload"])
    start=time.monotonic()
    try:
        path=(render_unit(spec,target) if task["kind"]=="render_unit"
              else assemble_part(store,task,spec,target,ffmpeg))
        return {"path":str(path),"sha256":hash_file(path),"bytes":path.stat().st_size,
                "elapsed_seconds":round(time.monotonic()-start,2),**inspect_video(path,ffprobe)}
    except MediaError as exc:
        raise MediaError(f"{exc} Attempt {task['lease'][:8]}.") from exc

if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("manifest",type=Path)
    parser.add_argument("--db",type=Path,default=ROOT/"state/studio.sqlite")
    args=parser.parse_args()
    print("Assembly task",enqueue_part(Store(args.db),args.manifest.resolve()))
