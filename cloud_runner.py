"""GitHub worker for D1 tasks. Credentials remain in GitHub environment secrets."""
import base64
from copy import deepcopy
import json
import mimetypes
import os
import tempfile
import time
import hashlib
import threading
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from cloud_keys import KEY_SWEEP_EXHAUSTED, READER_COOLDOWN, candidates, independent_google_keys, retry_after
from drive_errors import transient_drive_error

BASE=os.environ["STUDIO_URL"].rstrip("/")
TOKEN=os.environ["STUDIO_WORKER_TOKEN"]
WORKER="github-"+os.environ.get("GITHUB_RUN_ID","manual")+"-"+os.environ.get("GITHUB_RUN_ATTEMPT","1")+"-"+os.environ.get("STUDIO_SLOT","1")

class CloudCapacityHold(Exception):
    """The control database is past its daily capacity."""


def cloud(route,body,operator=None):
    auth="Bearer "+TOKEN if not operator else "Basic "+base64.b64encode(("operator:"+operator).encode()).decode()
    response=requests.post(BASE+route,json=body,headers={"Authorization":auth,
               "Origin":BASE,"X-Studio-Control":"1"},timeout=25,allow_redirects=False)
    if response.status_code == 503:
        try:
            retry_at = response.json().get("retry_at")
        except ValueError:
            retry_at = None
        if retry_at:
            when = datetime.fromtimestamp(retry_at, ZoneInfo("UTC"))
            raise CloudCapacityHold(f"Control database capacity held until {when:%Y-%m-%d %H:%M} UTC.")
    response.raise_for_status()
    return response.json()

def register(resource_id,kind,details,provider=None,quota_group=None):
    cloud("/worker/resource",dict(id=resource_id,kind=kind,details=details,provider=provider,quota_group=quota_group))

def usage(task,route,row):
    return {"id":task["id"],"lease":task["lease"],"credential":row["id"],
            "quota_group":route["provider"]+"-"+row["quota_group"],"model":route["id"],
            "quota_day":datetime.now(ZoneInfo("America/Los_Angeles")).date().isoformat(),
            "rpm":route["rpm"],"rpd":route["rpd"]}

class SourceUnavailable(Exception):
    """A storage operation may be retried without replaying a model request."""


def restore_original(task,body,folder):
    digest=body["sha256"]
    config=folder/"remote.conf"
    slot=int(body.get("drive_slot",1))
    suffix="" if slot==1 else f"_{slot}"
    secret=os.environ.get("MANGA_RCLONE_CONFIG"+suffix)
    if not secret:return None
    config.write_text(secret,encoding="utf-8")
    config.chmod(0o600)
    remote=((os.environ.get("MANGA_STORE_REMOTE") or "gdrive:manga-studio") if slot==1 else (os.environ.get("MANGA_DRIVE_REMOTE"+suffix) or "gdrive:")+"manga-studio").rstrip("/")
    if body.get("archive") == "vnext":
        remote = (os.environ.get("MANGA_DRIVE_REMOTE"+suffix) or "gdrive:") + "manga-studio-vnext"
    path=folder/"page.bin"
    path.unlink(missing_ok=True)
    try:
        run=subprocess.run(["rclone","--config",str(config),"copyto",
                            f"{remote}/objects/{digest[:2]}/{digest[2:]}",str(path),
                            "--retries","2","--timeout","30s"],capture_output=True,timeout=120)
    except subprocess.TimeoutExpired as error:
        raise SourceUnavailable("Storage transfer timed out before generation.") from error
    if run.returncode:
        details=run.stderr.decode(errors="replace").lower()
        if transient_drive_error(details) or not any(marker in details for marker in ('object not found','file not found','directory not found')):
            raise SourceUnavailable("Storage is temporarily unavailable before generation.")
        return None
    if not path.is_file():return None
    data=path.read_bytes()
    if hashlib.sha256(data).hexdigest()!=digest:return None
    return data

def read_page(task,body,credentials):
    from PIL import Image
    import io
    from manga_bot.stages import READ, reader_schema
    from efficient_pipeline import schema_errors
    from series_video_v9 import candidate_from_output

    with tempfile.TemporaryDirectory(prefix="studio-task-") as temporary:
        root=Path(temporary)
        old=body.get("evidence_sha256")
        if old:
            record=restore_original(task,{**body,"sha256":old},root)
            if record:
                saved=json.loads(record)
                if saved.get("source_sha256")==body["sha256"]:
                    if saved.get("status")=="omitted_content_rejection":
                        return "omitted",{"reason":"Retained archived content rejection.","page_id":body["page_id"],
                                          "sha256":body["sha256"]},0
                    if saved.get("status")=="read_complete" and saved.get("reading",{}).get("pages"):
                        page=saved["reading"]["pages"][0]
                        page["page_id"]=body["page_id"]
                        return "done",{"page_id":body["page_id"],"sha256":body["sha256"],
                              "archive":"legacy","drive_slot":1,"model":"legacy checkpoint",
                              "page_kind":saved["page_kind"],"story":saved["story_content_present"],
                              "evidence":saved["reading"],"warnings":saved.get("warnings",[])},0
        data=restore_original(task,body,root)
    if data is None:
        return "review",{"reason":"Source could not be downloaded and hash-verified."},0
    with Image.open(io.BytesIO(data)) as photo:
        photo.verify()
        mime=Image.MIME[photo.format]
    schema=reader_schema()
    google_schema = deepcopy(schema)
    panel_schema = google_schema['properties']['pages']['items']['properties']['panels']['items']['properties']
    panel_schema['subject_region'] = panel_schema['region']
    model_routes=[dict(provider="google",id="gemini-3.1-flash-lite",rpm=4,rpd=100),
                  dict(provider="google",id="gemini-3.5-flash-lite",rpm=4,rpd=100)]
    if body.get("prefer_alternate_reader"):
        model_routes.reverse()
    model_routes.append(dict(provider="openrouter",id="nvidia/nemotron-3.5-super-vl:free",rpm=4,rpd=50))
    page=body["page_id"]
    payload={"task":"Extract this one original manga page","page_ids":[page]}
    image=base64.b64encode(data).decode()
    transient=False
    local_wait=False
    validation_rejected=False
    for route in model_routes:
        provider=route["provider"]
        # Only repair a technically rejected extraction. Service trouble waits
        # on Gemini and a content refusal returns before this route is reached.
        if provider=="openrouter" and (not validation_rejected or transient or local_wait):
            continue
        blocked=set()
        for row in candidates(credentials,route,cloud):
            if row["quota_group"] in blocked:continue
            reserved=cloud("/worker/reserve",usage(task,route,row))["reserved"]
            if not reserved:
                local_wait=True
                continue
            key=row["api_key"]
            started=time.monotonic()
            receipt=dict(id=task["id"],lease=task["lease"],reservation=reserved)
            try:
                if provider=="google":
                    url=f"https://generativelanguage.googleapis.com/v1beta/models/{route['id']}:generateContent"
                    headers={"x-goog-api-key":key}
                    request={"systemInstruction":{"parts":[{"text":READ+
                            "\nExtract author recaps, previews, side stories, and bonus scenes fully. "
                            "Use uncertainties to label their editorial role when the page establishes it. "
                            "Only non-story credits and advertisements are metadata. When visible, include "
                            "subject_region as a box around the main face or interacting characters, including "
                            "their complete heads. Keep it inside the panel and omit it when uncertain. "
                            "Do not use a speech bubble as the subject region."}]},
                        "contents":[{"role":"user","parts":[{"text":json.dumps(payload)},
                        {"inlineData":{"mimeType":mime,"data":image}}]}],
                        "generationConfig":{"responseMimeType":"application/json",
                            "responseJsonSchema":google_schema,"maxOutputTokens":12000}}
                else:
                    url="https://openrouter.ai/api/v1/chat/completions"
                    headers={"Authorization":"Bearer "+key}
                    request={"model":route["id"],"messages":[{"role":"system","content":READ},
                        {"role":"user","content":[{"type":"text","text":json.dumps({"task":payload,"schema":schema})},
                        {"type":"image_url","image_url":{"url":f"data:{mime};base64,{image}"}}]}],
                        "max_tokens":12000,"temperature":.2,"stream":False,
                        "provider":{"require_parameters":True},
                        "response_format":{"type":"json_schema","json_schema":{"name":"manga_page","strict":True,"schema":schema}}}
                response=requests.post(url,headers=headers,json=request,timeout=(15,75),allow_redirects=False)
            except requests.RequestException:
                cloud("/worker/settle",{**receipt,"status":"unknown","elapsed_ms":round((time.monotonic()-started)*1000)})
                return "review",{"reason":"Provider acceptance is unknown. Inspect the request before retrying."},0
            status=response.status_code
            if not response.ok:
                outage=status in (502,503,504)
                cloud("/worker/settle",{**receipt,"status":str(status),"retry_seconds":retry_after(response),"elapsed_ms":round((time.monotonic()-started)*1000)})
                if status==429:blocked.add(row["quota_group"]);transient=True;continue
                if outage:
                    transient=True
                    continue
                if status in (401,403):continue
                return "review",{"reason":f"Reader request returned HTTP {status}."},0
            doc=response.json()
            if provider=="google":
                parts=doc.get("candidates",[])
                selected=parts[0] if parts else {}
                finish=selected.get("finishReason","")
                rejected=bool(doc.get("promptFeedback",{}).get("blockReason")) or finish in {"SAFETY","PROHIBITED_CONTENT","BLOCKLIST","RECITATION"}
                raw="".join(p.get("text","") for p in selected.get("content",{}).get("parts",[]) if not p.get("thought"))
                tokens=doc.get("usageMetadata",{})
                counts={"input_tokens":tokens.get("promptTokenCount"),"output_tokens":(tokens.get("candidatesTokenCount") or 0)+(tokens.get("thoughtsTokenCount") or 0)}
            else:
                selected=(doc.get("choices") or [{}])[0]
                rejected=selected.get("finish_reason")=="content_filter"
                raw=selected.get("message",{}).get("content") or ""
                tokens=doc.get("usage",{})
                counts={"input_tokens":tokens.get("prompt_tokens"),"output_tokens":tokens.get("completion_tokens")}
            cloud("/worker/settle",{**receipt,"status":"omitted" if rejected else "200",**counts,
                  "elapsed_ms":round((time.monotonic()-started)*1000)})
            if rejected:
                return "omitted",{"reason":"Provider content rejection. Page withheld and marked as an evidence gap.",
                                  "page_id":page,"sha256":body["sha256"]},0
            try:parsed=json.loads(raw.removeprefix("```json").removesuffix("```").strip())
            except ValueError:
                validation_rejected=True
                break
            if schema_errors(google_schema if provider=='google' else schema,parsed) or [x["page_id"] for x in parsed["pages"]]!=[page]:
                validation_rejected=True
                break
            original=parsed["pages"][0]
            kind=original.pop("page_kind");story=original.pop("story_content_present")
            subjects = []
            for panel in original['panels']:
                subject = panel.pop('subject_region',None)
                box = panel['region']
                if (subject and box['left']<=subject['left']<subject['right']<=box['right']
                        and box['top']<=subject['top']<subject['bottom']<=box['bottom']):
                    subjects.append({'panel_box': normalized_box(box), 'subject_box':normalized_box(subject)})
            evidence,errors,warnings=candidate_from_output({"pages":[original]}, {"page_id":page},1000)
            if errors:
                validation_rejected=True
                break
            return "done",{"page_id":page,"sha256":body["sha256"],"model":route["id"],
                           "drive_slot":body.get("drive_slot",1),"archive":body.get("archive","legacy"),
                           "page_kind":kind,"story":story,"evidence":evidence,"warnings":warnings,
                           "subjects":subjects},0
    if transient:return "deferred",{"reason":"Gemini returned temporary rate limits or service errors; reader will retry after cooldown.", "reader_cooldown":True},180
    if local_wait:return "deferred",{"reason":"Reader reservations are temporarily blocked by cooldowns or request budgets.", "reader_cooldown":True},180
    if validation_rejected:return "review",{"reason":"Reader candidates failed evidence validation."},0
    return "deferred",{"reason":"No configured Gemini reader key could authorize the request.", "key_sweep_exhausted":True},900

def normalized_box(box):
    x,y,right,bottom = (box[key] for key in ('left','top','right','bottom'))
    return [x/1000,y/1000,(right-x)/1000,(bottom-y)/1000]


def write_editorial(task, body, credentials):
    """Draft reusable spoken clips from the owner's directions, without story inputs."""
    roles = list(body['directions'])
    schema = {'type':'object','properties':{role:{'type':'string'} for role in roles},
              'required':roles,'additionalProperties':False}
    request = {
        'systemInstruction': {'parts':[{'text':
            'Write only the requested short voiceover clips for a manga recap channel. Each clip must '
            'stand on its own. Follow the supplied direction in simple, spoken language. At most '
            'two short sentences per clip. Do not add any story events, details, claims about the '
            'chapter, links, names or rewards absent from the title or directions. Do not write '
            'stage directions or labels. These clips may be reused across parts, including the final '
            'part, so avoid promising a next part. Return only the requested JSON fields.'}]},
        'contents':[{'role':'user','parts':[{'text':json.dumps({'title':body['title'],'directions':body['directions']},ensure_ascii=False)}]}],
        'generationConfig':{'responseMimeType':'application/json','responseJsonSchema':schema,'maxOutputTokens':500},
    }
    for model in ('gemini-3.8-flash','gemini-3.5-flash-lite'):
        route = dict(provider='google',id=model,rpm=2,rpd=12)
        for row in candidates(credentials,route,cloud):
            reservation = cloud('/worker/reserve',usage(task,route,row))['reserved']
            if not reservation:
                continue
            receipt = dict(id=task['id'],lease=task['lease'],reservation=reservation)
            started = time.monotonic()
            try:
                response = requests.post(f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent',
                    headers={'x-goog-api-key':row['api_key']},json=request,timeout=(15,45),allow_redirects=False)
            except requests.RequestException:
                cloud('/worker/settle',{**receipt,'status':'unknown','elapsed_ms':round((time.monotonic()-started)*1000)})
                return 'omitted',{'reason':'Presentation draft timed out. Using the built-in messages.'},0
            try:
                data = response.json() if response.ok else {}
            except ValueError:
                data = {}
            counts = data.get('usageMetadata',{})
            cloud('/worker/settle',{**receipt,'status':str(response.status_code),'retry_seconds':retry_after(response),
                  'input_tokens':counts.get('promptTokenCount'),'output_tokens':counts.get('candidatesTokenCount'),
                  'elapsed_ms':round((time.monotonic()-started)*1000)})
            if response.status_code in (401,403,404,429,502,503,504):
                continue
            candidate = (data.get('candidates') or [{}])[0]
            parts = candidate.get('content',{}).get('parts',[])
            try:
                output = json.loads(''.join(part.get('text','') for part in parts if not part.get('thought')))
            except ValueError:
                output = None
            if candidate.get('finishReason')=='STOP' and isinstance(output,dict) and set(output)==set(roles) and all(
                    isinstance(text,str) and 0<len(text.strip())<=360 for text in output.values()):
                return 'done',{'messages':{key:value.strip() for key,value in output.items()},'model':model},0
            return 'omitted',{'reason':'Presentation draft did not validate. Using the built-in messages.'},0
    return 'deferred',{'reason':'Presentation writer keys are unavailable. Story renders can continue.',
                       'key_sweep_exhausted':True},180


def transcribe_audio(task,body,credentials):
    """Transcribe a verified archive WAV and retain the word timestamps."""
    import io
    import wave
    with tempfile.TemporaryDirectory(prefix="studio-speech-") as temporary:
        data=restore_original(task,body,Path(temporary))
    if data is None:
        return "review",{"reason":"Audio could not be retrieved and hash-verified."},0
    if len(data)>25_000_000:
        return "review",{"reason":"Split the WAV into verified files below 25 MB first."},0
    try:
        with wave.open(io.BytesIO(data),"rb") as wav:
            seconds=wav.getnframes()/wav.getframerate()
    except (wave.Error,EOFError):
        return "review",{"reason":"The verified artifact is not a PCM WAV file."},0
    candidates=[c for c in credentials if c["provider"]=="groq"]
    if not candidates:
        return "review",{"reason":"No Groq credential configured."},0
    route=dict(provider="groq",id="whisper-large-v3-turbo",rpm=4,rpd=50)
    # Groq slots in this pool share a conservative group until their org scopes are known.
    for row in candidates:
        reserved=cloud("/worker/reserve",usage(task,route,row))["reserved"]
        if not reserved:break
        receipt=dict(id=task["id"],lease=task["lease"],reservation=reserved)
        started=time.monotonic()
        try:
            reply=requests.post("https://api.groq.com/openai/v1/audio/transcriptions",
                headers={"Authorization":"Bearer "+row["api_key"]},
                files={"file":("narration.wav",data,"audio/wav")},
                data=[("model",route["id"]),("response_format","verbose_json"),
                      ("timestamp_granularities[]","word"),("language","en")],
                timeout=(15,95),allow_redirects=False)
        except requests.RequestException:
            cloud("/worker/settle",{**receipt,"status":"unknown","elapsed_ms":round((time.monotonic()-started)*1000)})
            return "review",{"reason":"Groq acceptance is unknown. Inspect before retrying."},0
        retry=reply.headers.get("Retry-After","")
        cloud("/worker/settle",{**receipt,"status":str(reply.status_code),"retry_seconds":int(retry) if retry.isdigit() else 120,
                                "elapsed_ms":round((time.monotonic()-started)*1000)})
        if reply.status_code in (429,502,503,504):break
        if reply.status_code in (401,403):continue
        if not reply.ok:return "review",{"reason":f"Groq returned HTTP {reply.status_code}."},0
        result=reply.json()
        if not isinstance(result.get("text"),str):return "review",{"reason":"Groq response contained no transcript."},0
        return "done",{"model":route["id"],"sha256":body["sha256"],"audio_seconds":seconds,
                       "text":result["text"],"words":result.get("words",[])},0
    return "deferred",{"reason":"Groq quota or temporary availability limit."},900

def synthesize(task,body,credentials):
    import wave
    from cloud_media import Archive, MediaBlocked, MediaNotFound, DriveTransient, RESERVE, StorageHold
    from cloud_narration import ENDPOINT, MODEL, READY_PROFILE, DIRECT_RETRY, VOICE, payload, write_response, prepare_narration
    text=body["text"]
    route=dict(provider="google",id=MODEL,rpm=2,rpd=9)
    with tempfile.TemporaryDirectory(prefix="studio-tts-") as temporary:
        folder=Path(temporary)
        archive=Archive(folder,body["drive_slot"])
        try:
            archive.output_drive(RESERVE+128*1024**2)
        except StorageHold as error:
            return "deferred",{"reason":str(error)},3600
        raw_audio=folder/"raw.wav"
        audio=folder/"narration.wav"
        def commit_audio(stats):
            try:
                artifact=archive.put_video(audio,"speech")
            except MediaBlocked as exc:
                return "review",{"reason":"Speech prepared but the archive could not be committed: "+str(exc)},0
            return "done",{**artifact,"model":MODEL,"voice":VOICE,"audio_seconds":stats["audio_seconds"],
                           "speech_profile":READY_PROFILE,"speech_processing":stats,"speech_text":" ".join(text.split())},0

        direct=bool(body.get("direct_speech"))
        saved=body.get("repair_speech")
        if saved and not direct:
            try:
                archive.get_output("speech",saved,raw_audio,".wav")
            except DriveTransient as error:
                return "deferred",{"reason":str(error)},180
            except MediaBlocked as error:
                if isinstance(error,MediaNotFound) or str(error)=="Media checksum mismatch.":
                    return "deferred",{"reason":DIRECT_RETRY},60
                return "deferred",{"reason":"Saved speech could not be retrieved: "+str(error)},300
            try:
                stats=prepare_narration(raw_audio,audio,text,warm=True)
            except (ValueError, RuntimeError, OSError, subprocess.SubprocessError, wave.Error, EOFError):
                # Preserve the old receipt. The next request has no literal warm-up
                # to trim and uses the very same narrator and pace instructions.
                return "deferred",{"reason":DIRECT_RETRY},60
            return commit_audio(stats)

        held=set()
        for row in candidates(credentials,route,cloud):
            if row["quota_group"] in held:continue
            reserved=cloud("/worker/reserve",usage(task,route,row))["reserved"]
            if not reserved:continue
            receipt={"id":task["id"],"lease":task["lease"],"reservation":reserved}
            start=time.monotonic()
            try:
                response=requests.post(ENDPOINT,headers={"x-goog-api-key":row["api_key"]},
                    json=payload(text,warm=not direct),timeout=(15,380),allow_redirects=False)
            except requests.RequestException:
                cloud("/worker/settle",{**receipt,"status":"unknown","elapsed_ms":round((time.monotonic()-start)*1000)})
                return "review",{"reason":"Speech request acceptance is unknown. One retry is eligible after cooldown."},0
            elapsed=round((time.monotonic()-start)*1000)
            if not response.ok:
                code=response.status_code
                cloud("/worker/settle",{**receipt,"status":str(code),"elapsed_ms":elapsed,
                            "retry_seconds":retry_after(response)})
                if code==429:held.add(row["quota_group"]);continue
                if code in (401,403,502,503,504):continue
                return "review",{"reason":f"Speech provider returned HTTP {code}."},0
            result=response.json()
            counts=result.get("usage",{})
            cloud("/worker/settle",{**receipt,"status":"200","elapsed_ms":elapsed,
                    "input_tokens":counts.get("total_input_tokens"),"output_tokens":counts.get("total_output_tokens")})
            try:
                write_response(result,raw_audio)
                stats=prepare_narration(raw_audio,audio,text,warm=not direct)
            except (ValueError, RuntimeError, OSError, subprocess.SubprocessError, wave.Error, EOFError):
                if not direct:
                    return "deferred",{"reason":DIRECT_RETRY},60
                if int(body.get("direct_validation_retries",0))<2:
                    return "deferred",{"reason":"Direct Charon speech failed audio validation; retrying."},180
                return "review",{"reason":"Direct Charon speech failed audio validation after three attempts."},0
            return commit_audio(stats)
    return "deferred",{"reason":"All Gemini speech keys failed or are on cooldown.", "key_sweep_exhausted":True},180

def check_profiles(credentials):
    for row in credentials:
        provider=row["provider"];key=row["api_key"]
        endpoint={"google":"https://generativelanguage.googleapis.com/v1beta/models?pageSize=1",
                  "openrouter":"https://openrouter.ai/api/v1/key","nim":"https://integrate.api.nvidia.com/v1/models",
                  "groq":"https://api.groq.com/openai/v1/models"}[provider]
        headers={"x-goog-api-key":key} if provider=="google" else {"Authorization":"Bearer "+key}
        try:
            checked=requests.get(endpoint,headers=headers,timeout=12,allow_redirects=False)
            status=str(checked.status_code)
        except requests.RequestException:status="unreachable"
        register(row["id"],"api",{"status":status},provider,row["quota_group"])
    for n in ("",*(f"_{slot}" for slot in range(2,9))):
        drive=os.environ.get("MANGA_RCLONE_CONFIG"+n)
        if drive:
            with tempfile.TemporaryDirectory(prefix="studio-drive-") as folder:
                path=Path(folder)/"rclone.conf";path.write_text(drive,encoding="utf-8");path.chmod(0o600)
                name=os.environ.get("MANGA_DRIVE_REMOTE"+n) or "gdrive:"
                try:
                    run=subprocess.run(["rclone","--config",str(path),"about",name,"--json","--retries","1","--timeout","20s"],
                                       capture_output=True,timeout=45)
                    details={"status":"reachable" if run.returncode==0 else "check failed"}
                    if run.returncode==0:details["free_bytes"]=json.loads(run.stdout).get("free")
                except (OSError,ValueError,subprocess.TimeoutExpired):
                    details={"status":"storage check unavailable"}
                register("drive"+(n or "_1"),"drive",details)
        adc=os.environ.get("COLAB_ADC_JSON"+n)
        if adc:
            try:
                profile=json.loads(adc)
                fields={k:profile[k] for k in ("client_id","client_secret","refresh_token")}
                response=requests.post("https://oauth2.googleapis.com/token",
                           data={**fields,"grant_type":"refresh_token"},timeout=20,allow_redirects=False)
                status=f"OAuth HTTP {response.status_code}; GPU untested"
            except (requests.RequestException,KeyError,ValueError):
                status="OAuth check unavailable"
            register("colab"+(n or "_1"),"colab",{"status":status})

def finish_task(payload):
    """Retry the same completion receipt without replaying an AI request."""
    for delay in (0, 2, 6):
        if delay:
            time.sleep(delay)
        try:
            cloud("/worker/finish", payload)
            return True
        except requests.HTTPError as error:
            status = error.response.status_code
            if status == 409:
                return False
            retry_after = error.response.headers.get("Retry-After", "")
            if retry_after.isdecimal() and int(retry_after) > 150:
                raise RuntimeError("Cloud database capacity is held until its next reset.") from None
            if status not in (429, 500, 502, 503, 504):
                raise
        except (requests.ConnectionError, requests.Timeout):
            continue
    raise RuntimeError("Completion receipt could not be committed after three attempts.")


def main():
    from google_allocation import reserve_for_manhwa
    from manga_bot.credentials import load_credentials
    reserve_for_manhwa()
    raw=json.loads(os.environ.get("MODEL_CREDENTIALS_JSON","{}")).get("credentials",[])
    if not raw:raise ValueError("No configured credentials.")
    groq=[{**row,"quota_group":"global"} for row in raw if row.get("provider")=="groq" and row.get("enabled",True)]
    legacy=[row for row in raw if row.get("provider")!="groq"]
    os.environ["MODEL_CREDENTIALS_JSON"]=json.dumps({"credentials":legacy})
    credentials=independent_google_keys(load_credentials())+groq
    operator=os.environ.get("STUDIO_OPERATOR_PASSWORD")
    if os.environ.get("STUDIO_PROBE")=="true" and operator:
        cloud("/api/queue",{"kind":"probe","payload":{}},operator)
    kinds=os.environ.get("STUDIO_KINDS","probe,read_page,transcribe,tts,write_unit").split(",")
    deadline=time.monotonic()+int(os.environ.get("STUDIO_ACTIVE_MINUTES","19"))*60
    idle_since=time.monotonic()
    claim_until=int(os.environ.get("STUDIO_CLAIM_UNTIL","0"))
    for _ in range(int(os.environ.get("STUDIO_JOB_LIMIT", "50"))):
        if time.monotonic()>=deadline or (claim_until and time.time()>=claim_until):break
        task=cloud("/worker/claim",{"worker":WORKER,"kinds":kinds,"profile":int(os.environ.get("STUDIO_COLAB_PROFILE","0"))})["task"]
        if task is None:
            if "read_page" not in kinds or time.monotonic()-idle_since>=80:break
            time.sleep(8)
            continue
        idle_since=time.monotonic()
        stopped=threading.Event()
        lease={"id":task["id"],"lease":task["lease"]}
        def heartbeat():
            while not stopped.wait(30):
                try:cloud("/worker/heartbeat",{**lease,"progress":0 if task['kind']=='colab_upscale' else 25})
                except (OSError, CloudCapacityHold):break
        pulse=threading.Thread(target=heartbeat,daemon=True);pulse.start()
        from asset_ledger import owner

        asset_owner = owner.set(task["id"])
        try:
            cloud("/worker/heartbeat",{**lease,"progress":10})
            if task["kind"]=="probe":
                check_profiles(credentials)
                outcome,result,delay="done",{"reason":"Resource checks recorded."},0
            elif task["kind"]=="read_page":
                outcome,result,delay=read_page(task,json.loads(task["payload"]),credentials)
            elif task["kind"]=="transcribe":
                outcome,result,delay=transcribe_audio(task,json.loads(task["payload"]),credentials)
            elif task["kind"]=="write_unit":
                from cloud_writer import process
                outcome,result,delay=process(task,json.loads(task["payload"]),credentials,cloud,usage,restore_original)
            elif task["kind"]=="write_editorial":
                outcome,result,delay=write_editorial(task,json.loads(task['payload']),credentials)
            elif task["kind"]=="publish_private":
                from cloud_publish import publish_verified
                from cloud_media import MediaBlocked
                from manga_bot.core import Attention, Pending
                from youtube_metadata import chapters_in_scope
                body=json.loads(task["payload"])
                release=task.get("release",{})
                try:
                    video=publish_verified(task["inputs"][0],body["drive_slot"],body["title"],
                                           series=release.get("title"),chapters=chapters_in_scope(release.get("scope")),
                                           deadline=float(os.environ.get("STUDIO_MEDIA_DEADLINE","inf")))
                    outcome,result,delay="done",{"youtube_id":video,"privacy":"private"},0
                except Pending as error:
                    outcome,result,delay="deferred",{"reason":error.reason},max(60,int(error.resume-time.time()))
                except (requests.RequestException, MediaBlocked):
                    outcome,result,delay="deferred",{"reason":"YouTube or Drive transfer will be retried from its saved state."},600
                except Attention as error:
                    outcome,result,delay="review",{"reason":str(error)},0
            elif task["kind"]=="tts":
                outcome,result,delay=synthesize(task,json.loads(task["payload"]),credentials)
            elif task["kind"] in ("colab_upscale","colab_download","colab_discover"):
                from cloud_colab import process
                outcome,result,delay=process(task,cloud)
            elif task["kind"] in ("render_written","render_legacy") and os.environ.get("STUDIO_RENDER_COLAB"):
                from cloud_colab import process
                outcome,result,delay=process(task,cloud,int(os.environ["STUDIO_RENDER_COLAB"]))
            else:
                from cloud_media import process
                outcome,result,delay=process(task,cloud)
        except CloudCapacityHold:
            stopped.set()
            pulse.join()
            raise
        except SourceUnavailable as exc:
            outcome,result,delay="deferred",{"reason":str(exc)},120
        except subprocess.TimeoutExpired:
            outcome,result,delay="deferred",{"reason":"A local media or Drive operation timed out. Saved work will be reused."},300
        except Exception as exc:
            from manga_bot.core import Attention
            if isinstance(exc, Attention) and task['kind'] in ('render_written','render_legacy','assemble_written','assemble_legacy'):
                outcome,result,delay="review",{"reason":"Media validation: "+str(exc)[:400]},0
            else:
                outcome,result,delay="review",{"reason":"Worker error: "+type(exc).__name__},0
        finally:
            owner.reset(asset_owner)
        try:
            committed=finish_task({**lease,"state":outcome,"result":result,"delay":delay})
            print(task["kind"],outcome if committed else "lease expired",flush=True)
        finally:
            stopped.set()
            pulse.join()
        if committed and outcome=="deferred" and result.get("reader_cooldown"):
            return READER_COOLDOWN
        if committed and outcome=="deferred" and result.get("key_sweep_exhausted"):
            return KEY_SWEEP_EXHAUSTED
        if committed and outcome=="deferred" and result.get("rotate_colab") and task["kind"] in (
                "colab_download","colab_discover"):
            # Let the scheduler give this profile a breather. Other configured
            # download profiles can claim the rotated chapter meanwhile.
            break
        if committed and outcome=="deferred" and result.get("colab_render_unavailable"):
            from cloud_colab import RENDER_UNAVAILABLE

            return RENDER_UNAVAILABLE

if __name__=="__main__":
    try:
        sys.exit(main() or 0)
    except CloudCapacityHold as hold:
        print(hold, flush=True)
