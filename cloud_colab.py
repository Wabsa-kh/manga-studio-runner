"""Dispatch a single assigned task to an independently authorized Colab runtime."""
import atexit
import hashlib
import json
import os
import re
import signal
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path

RENDER_UNAVAILABLE = 76
RENDER_KINDS = {"render_written", "render_legacy"}
INTAKE_KINDS = {"colab_discover", "colab_download"}
_intake_sessions = {}
_session_home = None


def session_home():
    global _session_home
    if _session_home is None:
        _session_home = tempfile.TemporaryDirectory(prefix="studio-colab-sessions-")
    return Path(_session_home.name)


@atexit.register
def close_intake_sessions():
    for slot, (name,adc_path,config) in tuple(_intake_sessions.items()):
        try:
            subprocess.run(["colab","--auth","adc","--config",str(config),"stop","-s",name],
                           env={**os.environ,"GOOGLE_APPLICATION_CREDENTIALS":str(adc_path)},
                           capture_output=True,timeout=20)
        except (OSError,subprocess.SubprocessError):
            pass
        finally:
            _intake_sessions.pop(slot,None)

class ColabIssue(Exception):
    def __init__(self,message,retryable=False,gpu_cooldown=600):
        super().__init__(message)
        self.retryable=retryable
        self.gpu_cooldown=gpu_cooldown


def gpu_start_hold(reason):
    """Return safe diagnostics without exposing Colab command output."""
    lower=reason.lower()
    if any(word in lower for word in ("invalid_grant", "refresherror", "unauthenticated", "unauthorized", "401")):
        return "Colab profile authentication failed while starting the T4.", 3600
    if any(word in lower for word in ("400", "403", "quota", "entitlement", "resource_exhausted", "no available gpu")):
        return "Colab declined T4 allocation for this profile.", 1800
    return "Colab could not start a T4 on this profile.", 600


def process(task,cloud,render_slot=0):
    body=json.loads(task["payload"])
    stage=task["kind"]
    rendering=stage in RENDER_KINDS
    intake=stage in INTAKE_KINDS
    slot=render_slot if rendering else int(body["colab_slot"])
    target=int(body["drive_slot"])
    suffix="" if slot==1 else f"_{slot}"
    adc=os.environ.get("COLAB_ADC_JSON"+suffix)
    source=os.environ.get("MANGA_RCLONE_CONFIG")
    target_conf=os.environ.get(f"MANGA_RCLONE_CONFIG_{target}")
    target_name=os.environ.get(f"MANGA_DRIVE_REMOTE_{target}")
    if not all((adc,source,target_conf,target_name)):
        if rendering:
            return "deferred",{"reason":"The selected Colab or Drive profile is unavailable.","colab_render_unavailable":True},60
        return "review",{"reason":"The assigned Colab or Drive profile is not configured."},0
    root=Path(__file__).resolve().parent
    legacy=root/"legacy"
    reusable=_intake_sessions.get(slot) if intake else None
    session=reusable[0] if reusable else "vnext-"+hashlib.sha256((task["id"]+task["lease"]).encode()).hexdigest()[:14]
    receipt_identity=task["id"]+(":repair:"+body["media_repair"] if rendering and body.get("media_repair") else "")
    stable_receipt=hashlib.sha256(receipt_identity.encode()).hexdigest()
    receipt_path=f"{target_name}manga-studio-vnext/receipts/{stable_receipt}.json"
    lease={"id":task["id"],"lease":task["lease"]}
    def pulse(percent):cloud("/worker/heartbeat",{**lease,"progress":percent})
    try:
        with tempfile.TemporaryDirectory(prefix="manga-vnext-colab-") as temp:
            work=Path(temp)
            job={"kind":stage,"body":body,"source_config":source,"dest_config":target_conf,
                 "dest_remote":target_name,"receipt":stable_receipt,"task":task["id"]}
            if rendering:
                job["inputs"]=task.get("inputs",[])
                job["colab_slot"]=slot
                job["panel_direction"]=os.environ.get('STUDIO_PANEL_DIRECTION','1')
            if rendering or stage=="colab_upscale":
                job["drives"]={str(number):{"config":os.environ[f"MANGA_RCLONE_CONFIG_{number}"],
                                            "remote":os.environ[f"MANGA_DRIVE_REMOTE_{number}"]}
                               for number in range(2,9) if os.environ.get(f"MANGA_RCLONE_CONFIG_{number}")
                               and os.environ.get(f"MANGA_DRIVE_REMOTE_{number}")}
            secure={"target.conf":target_conf,"job.json":json.dumps(job)}
            for name,value in secure.items():
                file=work/name
                file.write_text(value,encoding="utf-8");file.chmod(0o600)
            def verify_receipt(document):
                if document.get("task")!=task["id"]:
                    raise ColabIssue("Unexpected Colab receipt for this task.")
                if rendering:
                    media=document.get("render",{})
                    digest=media.get("sha256", "")
                    if (media.get("unit")!=body["unit"] or not re.fullmatch(r"[0-9a-f]{64}",digest)
                            or (media.get("source")!="legacy" and media.get("object")!=f"renders/{digest[:2]}/{digest}.mp4")
                            or (stage=="render_written" and (media.get("width"),media.get("height"),media.get("fps"))!=(1920,1080,"30/1"))):
                        raise ColabIssue("Unexpected video metadata in Colab's render receipt.")
                    print(f"Verified Colab render of {body['unit']} (slot {media.get('colab_slot',slot)}, "
                          f"encoder {media.get('encoder','archive or earlier render')}). "
                          f"{media.get('timings_seconds',{})}",flush=True)
                    if media.get("encoder_check"):
                        print("T4 comparison:", json.dumps(media["encoder_check"]), flush=True)
                    if media.get("camera_check"):
                        print(f"Camera {media['camera_backend']}: {json.dumps(media['camera_check'])}", flush=True)
                    return media
                if not document.get("chapters" if stage=="colab_discover" else "artifacts"):
                    raise ColabIssue("Unexpected Colab receipt for this task.")
                if stage=="colab_upscale" and document.get("upscale_model")!=body.get("upscale_model"):
                    raise ColabIssue("Upscale receipt belongs to a different model.")
                return document

            def receipt():
                try:
                    result=subprocess.run(["rclone","--config",str(work/"target.conf"),"cat",receipt_path,
                        "--retries","1","--low-level-retries","2","--contimeout","10s","--timeout","25s"],
                        capture_output=True,timeout=45)
                except subprocess.TimeoutExpired as exc:
                    raise ColabIssue("Drive receipt lookup timed out.",True) from exc
                if result.returncode:
                    detail=result.stderr.decode(errors="replace").lower()
                    if "not found" in detail:return None
                    raise ColabIssue("Drive receipt lookup failed on the assigned destination.",True)
                return verify_receipt(json.loads(result.stdout))

            try:
                previous=receipt()
            except ColabIssue as exc:
                if stage not in {"colab_discover","colab_download","render_written","render_legacy"} or not exc.retryable:
                    raise
                # Immutable path and checksums protect retries of the inexpensive source stages.
                previous=None
            if previous:return "done",previous,0
            with zipfile.ZipFile(work/"pipeline.zip","w",zipfile.ZIP_DEFLATED) as bundle:
                for module in (legacy/"manga_bot").glob("*.py"):bundle.write(module,"manga_bot/"+module.name)
                if rendering or stage=="colab_upscale":
                    bundle.write(root/"animevideo_upscale.py","animevideo_upscale.py")
                for name in ("cloud_media.py", "drive_errors.py", "asset_ledger.py"):
                    bundle.write(root/name,name)
                if rendering:
                    for module in legacy.glob("*.py"):
                        if not module.name.startswith("test_"):
                            bundle.write(module,module.name)
                    bundle.write(legacy/"manga_bot"/"requirements.txt","requirements.txt")
                    bundle.write(legacy/"narration_style.txt","narration_style.txt")
                    for name in ("cloud_render.py","cloud_written_media.py","cloud_narration.py","cloud_camera.py","cloud_panel_direction.py",
                                 "cloud_camera_cuda.py","render_tasks.py","store.py","editorial.py"):
                        bundle.write(root/name,name)
                else:
                    bundle.write(legacy/"series_inventory.py","series_inventory.py")
            profile=session_home()/f"profile-{slot}" if intake else work
            profile.mkdir(exist_ok=True)
            adc_file=profile/"adc.json"
            adc_file.write_text(adc,encoding="utf-8");adc_file.chmod(0o600)
            config=profile/"sessions.json"
            env={**os.environ,"GOOGLE_APPLICATION_CREDENTIALS":str(adc_file)}
            def command(parts,timeout=180):
                try:
                    result=subprocess.run(["colab","--auth","adc","--config",str(config),*parts],env=env,
                        capture_output=True,timeout=timeout)
                except subprocess.TimeoutExpired as exc:
                    if rendering and parts[0]=="new" and "--gpu" in parts:
                        raise ColabIssue("Colab timed out while allocating a T4.",True) from exc
                    raise ColabIssue(f"Colab {parts[0]} timed out.",True) from exc
                if result.returncode:
                    loc=(result.stdout+result.stderr).decode(errors="replace").lower()
                    if stage=="colab_upscale" and parts[0]=="new":
                        message,cooldown=gpu_start_hold(loc)
                        raise ColabIssue(message,True,cooldown)
                    retry=any(m in loc for m in ("429","503","connection was lost","capacity","temporarily","resource_exhausted","timed out","no available gpu"))
                    if any(m in loc for m in ("rate limit","ratelimit","quota exceeded")):
                        raise ColabIssue("Assigned cloud storage or runtime is rate-limited.",True)
                    raise ColabIssue(f"Colab {parts[0]} failed on assigned profile.",retry)
                return result.stdout.decode(errors="replace")
            problem=None
            started=bool(reusable)
            review=None
            storage_hold=False
            drive_retry=False
            emitted_receipt=None
            interrupted=False
            startup=time.monotonic()
            startup_seconds=None
            def interrupt(_signal,_frame):
                nonlocal interrupted
                interrupted=True
                raise ColabIssue("The Colab task reached the production shutdown window.",True)
            def stop_session(timeout):
                try:command(["stop","-s",session],timeout)
                except ColabIssue:pass
            previous_handler=signal.signal(signal.SIGTERM,interrupt) if rendering or intake else None
            try:
                if rendering:
                    print(f"Requesting a T4 for {body['unit']} on Colab slot {slot}.",flush=True)
                    try:
                        command(["new","-s",session,"--gpu","T4"],90)
                    except ColabIssue:
                        if interrupted:
                            raise
                        stop_session(20)
                        raise
                    else:
                        job["accelerator"]="T4"
                        (work/"job.json").write_text(json.dumps(job),encoding="utf-8")
                elif not reusable:
                    command(["new","-s",session,*(["--gpu","T4"] if stage=="colab_upscale" else [])],200)
                started=True
                startup_seconds=round(time.monotonic()-startup,1)
                pulse(20)
                if not reusable:
                    command(["upload","-s",session,str(work/"pipeline.zip"),"/content/vnext-pipeline.zip"])
                if intake:
                    _intake_sessions[slot]=(session,adc_file,config)
                command(["upload","-s",session,str(work/"job.json"),"/content/vnext-job.json"])
                pulse(40)
                payload=root/"colab_task_payload.py"
                if intake:
                    # The notebook kernel is reused. Run each chapter in a
                    # fresh Python process so task files, imports and credentials
                    # have the same lifetime as that chapter.
                    code=payload.read_text(encoding="utf-8")
                    payload=work/"run-intake.py"
                    payload.write_text("import subprocess, sys\n"
                                       f"sys.exit(subprocess.run([sys.executable, '-c', {code!r}]).returncode)\n",
                                       encoding="utf-8")
                stdout=command(["exec","-s",session,"-f",str(payload),"--timeout","0"],3900 if rendering else 1800)
                storage_hold=any(line.startswith("STUDIO_STORAGE_HOLD") for line in stdout.splitlines())
                drive_retry=any(line.strip()=="STUDIO_DRIVE_RETRY" for line in stdout.splitlines())
                emitted_receipt=next((line.removeprefix("STUDIO_TASK_RECEIPT ") for line in reversed(stdout.splitlines())
                                      if line.startswith("STUDIO_TASK_RECEIPT ")),None)
                if rendering:
                    review=next((line.split("STUDIO_RENDER_HOLD ",1)[1] for line in stdout.splitlines()
                                 if line.startswith("STUDIO_RENDER_HOLD ")),None)
                pulse(90)
            except ColabIssue as exc:
                problem=exc
            finally:
                if rendering or intake:
                    signal.signal(signal.SIGTERM,previous_handler)
                if intake:
                    if problem or storage_hold or drive_retry or not emitted_receipt:
                        _intake_sessions.pop(slot,None)
                        if started or (problem and 'timed out' in str(problem)):
                            stop_session(20)
                elif stage!='colab_upscale':
                    stop_session(25 if rendering else 80)
                elif started or (problem and 'timed out' in str(problem)):
                    stop_session(45 if started else 25)
            if review:
                detail=json.loads(review)
                if isinstance(detail,dict) and isinstance(detail.get('missing_task'),str) and re.fullmatch(r'[a-f0-9]{64}',detail.get('missing_sha256','')):
                    return "review",{"reason":str(detail.get('reason','Missing media input'))[:240],
                                     "missing_task":detail['missing_task'],"missing_sha256":detail['missing_sha256']},0
                return "review",{"reason":str(detail)[:240]},0
            if drive_retry:return "deferred",{"reason":"Temporary Drive transfer failure during Colab rendering."},300
            if storage_hold:return "deferred",{"reason":"Registered output Drives are full or unavailable."},3600
            profiles=body.get("upscale_profiles" if stage=="colab_upscale" else "download_profiles",[])
            if problem and not started and stage=="colab_upscale":
                return "deferred",{"reason":str(problem),"gpu_cooldown":problem.gpu_cooldown,
                                   "rotate_colab":len(profiles)>1},60
            try:
                artifact=verify_receipt(json.loads(emitted_receipt)) if emitted_receipt else (
                    receipt() if started or not problem else None)
            except ColabIssue:
                if problem is None:
                    raise
                # A failed receipt lookup must not hide the runtime error or
                # prevent startup failures rotating to another profile.
                artifact=None
            if artifact:
                if stage=='colab_upscale' and startup_seconds is not None:
                    artifact.setdefault('timings_seconds',{})['runtime_start']=startup_seconds
                return "done",artifact,0
            if problem and not started and not rendering and len(profiles)>1:
                attempted=set(body.get("failed_colab_slots", ())) | {slot}
                more=any(candidate not in attempted for candidate in profiles)
                return "deferred",{"reason":str(problem), "rotate_colab": True},60 if more else 900
            if problem:raise problem
            raise ColabIssue("The runtime returned without a verified output receipt.")
    except ColabIssue as exc:
        if rendering:
            return "deferred",{"reason":str(exc),"colab_render_unavailable":True},60
        return ("deferred",{"reason":str(exc)},900) if exc.retryable else ("review",{"reason":str(exc)},0)
