"""Recover a frozen legacy part on independent GitHub workers, without mutating it."""
import hashlib
import configparser
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from drive_errors import transient_drive_error

class MediaBlocked(Exception):
    pass

class MediaNotFound(MediaBlocked):
    """Drive confirmed that the requested object does not exist."""

class MissingMediaInput(MediaNotFound):
    """No registered storage contains the content-addressed input."""
    def __init__(self,kind,receipt,slot):
        self.digest=receipt['sha256']
        self.task_id=receipt.get('id')
        super().__init__(f"Verified {kind} input {self.digest[:12]} unavailable (expected Drive {slot}).")


class DriveTransient(MediaBlocked):
    """A Drive transport or service failure that can be retried."""

class DriveRateLimited(DriveTransient):
    """A temporary Drive limit deferred a verified media operation."""

class StorageHold(MediaBlocked):
    """Every registered output Drive is unavailable or below its reserve."""

class DriveCapacityUnavailable(StorageHold):
    """An output Drive could not be checked before writing."""

RESERVE = 1024**3

def checksum(path, algorithm="sha256"):
    with path.open("rb") as handle:return hashlib.file_digest(handle,algorithm).hexdigest()

class Archive:
    def __init__(self, root, dest):
        if dest not in range(2,9):raise MediaBlocked("Choose an additional Drive slot.")
        self.root=root
        self.dest=dest=int(dest)
        self.original=root/"legacy.conf"
        self.target=root/f"destination-{dest}.conf"
        sources=os.environ.get("MANGA_RCLONE_CONFIG")
        destination=os.environ.get(f"MANGA_RCLONE_CONFIG_{dest}")
        remote=os.environ.get(f"MANGA_DRIVE_REMOTE_{dest}")
        if not sources or not destination or not remote:
            raise MediaBlocked("The source and destination Drive slots must be registered.")
        for path,bytes_ in ((self.original,sources),(self.target,destination)):
            path.write_text(bytes_,encoding="utf-8");path.chmod(0o600)
        self.source="gdrive:manga-studio"
        self.remote=remote
        self.destination=remote+"manga-studio-vnext"
    def call(self,config,args,timeout=600):
        from asset_ledger import record

        record(self,config,args)
        return self.run(config,args,timeout)

    def run(self,config,args,timeout=600):
        try:
            result=subprocess.run(["rclone","--config",str(config),*args,"--retries","2",
                               "--contimeout","20s","--timeout","1m"],capture_output=True,timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise DriveTransient(f"Drive operation {args[0]} timed out.") from exc
        if result.returncode:
            text=result.stderr.decode(errors="replace").lower()
            if any(marker in text for marker in ("directory not found", "object not found", "file not found")) and not transient_drive_error(text):
                raise MediaNotFound("Drive could not find the requested object.")
            reason=("rate limit" if any(marker in text for marker in ("ratelimit","rate limit","quota exceeded"))
                    else "authorization" if any(marker in text for marker in ("invalid_client","invalid_grant","unauthorized"))
                    else "transfer or verification error")
            if reason=="rate limit":
                raise DriveRateLimited(f"Drive operation {args[0]} failed: {reason}.")
            if transient_drive_error(text) or (args[0]=="copyto" and reason=="transfer or verification error"):
                raise DriveTransient(f"Drive operation {args[0]} failed: transfer or verification error.")
            raise MediaBlocked(f"Drive operation {args[0]} failed: {reason}.")
        return result.stdout
    def free(self):
        return json.loads(self.call(self.target,["about",self.remote,"--json"],35)).get("free",0)
    def on_slot(self, slot):
        return self if slot==self.dest else Archive(self.root,slot)
    def output_drive(self, required, excluded=()):
        unchecked = False
        slots = [self.dest,*(slot for slot in range(2,9) if slot!=self.dest)]
        if required >= 2*RESERVE:
            def dedicated(slot):
                config = configparser.ConfigParser(interpolation=None)
                try:
                    config.read_string(os.environ.get(f'MANGA_RCLONE_CONFIG_{slot}',''))
                    remote = os.environ.get(f'MANGA_DRIVE_REMOTE_{slot}','').rstrip(':')
                    return bool(config.get(remote,'client_id',fallback=''))
                except configparser.Error:
                    return False
            slots.sort(key=lambda slot: not dedicated(slot))
        for slot in slots:
            if slot in excluded:
                continue
            if not os.environ.get(f"MANGA_RCLONE_CONFIG_{slot}") or not os.environ.get(f"MANGA_DRIVE_REMOTE_{slot}"):
                continue
            candidate=self.on_slot(slot)
            try:
                if candidate.free()>=required:
                    return candidate
            except (MediaBlocked,ValueError,TypeError):
                unchecked = True
        if unchecked:
            raise DriveCapacityUnavailable("Drive capacity could not be verified on every registered output account.")
        raise StorageHold("Reachable output Drives lack the space required for this file and the 1 GiB reserve.")
    def manifest(self,digest):
        output=self.root/"legacy-manifest.json"
        self.call(self.original,["copyto",self.source+"/manifests/"+digest+".json",str(output)],90)
        if checksum(output)!=digest:raise MediaBlocked("Legacy manifest checksum mismatch.")
        return {r["path"]:r for r in json.loads(output.read_text())["files"]}
    def get_many(self,digests):
        items=sorted(set(digests))
        destination=self.root/"inputs"
        destination.mkdir(exist_ok=True)
        needed=[h for h in items if not (destination/h[:2]/h[2:]).exists()]
        if needed:
            listing=self.root/"object-list.txt";listing.write_text("".join(h[:2]+"/"+h[2:]+"\n" for h in needed))
            self.call(self.original,["copy",self.source+"/objects",str(destination),"--files-from-raw",str(listing),"--fast-list",
                                      "--transfers","6","--checkers","6","--tpslimit","8"],120+3*len(needed))
        output={h:destination/h[:2]/h[2:] for h in items}
        if any(not p.is_file() or checksum(p)!=h for h,p in output.items()):
            raise MediaBlocked("An original archive object is missing or corrupted.")
        return output
    def get_output(self,kind,receipt,path,suffix,timeout=900):
        digest=receipt["sha256"]
        name=receipt["object"]
        if name!=f"{kind}/{digest[:2]}/{digest}{suffix}":
            raise MediaBlocked("Invalid output receipt path.")
        preferred=receipt.get("storage_slot",self.dest)
        slots=[preferred,*(slot for slot in range(2,9) if slot!=preferred and
             os.environ.get(f"MANGA_RCLONE_CONFIG_{slot}") and os.environ.get(f"MANGA_DRIVE_REMOTE_{slot}"))]
        unavailable=False
        for slot in slots:
            try:
                storage=self.on_slot(slot)
            except MediaBlocked:
                unavailable=True
                continue
            remote=storage.destination+"/"+name
            for attempt in range(2 if slot==preferred else 1):
                path.unlink(missing_ok=True)
                try:
                    if slot!=preferred:
                        record=json.loads(storage.call(storage.target,["lsjson",remote,"--stat"],45))
                        if receipt.get('bytes') and record.get('Size')!=receipt['bytes']:
                            break
                    storage.call(storage.target,["copyto",remote,str(path)],timeout)
                    if path.is_file() and checksum(path)==digest:
                        if slot!=preferred:
                            print(f"Recovered verified {kind} input {digest[:12]} from Drive {slot}.",flush=True)
                        return path
                except MediaNotFound:
                    pass
                except DriveTransient:
                    unavailable=True
                    break
                except (MediaBlocked,ValueError):
                    unavailable=True
                    break
                if attempt==0 and slot==preferred:
                    time.sleep(2)
        path.unlink(missing_ok=True)
        if unavailable:
            raise DriveTransient(f"Storage lookup for {kind} input {digest[:12]} is temporarily unavailable.")
        raise MissingMediaInput(kind,receipt,preferred)
    def get_page(self,receipt,path):
        digest=receipt["sha256"]
        name=f"/objects/{digest[:2]}/{digest[2:]}"
        if receipt.get("archive")=="vnext":
            storage=self.on_slot(receipt.get("drive_slot",self.dest))
            storage.call(storage.target,["copyto",storage.destination+name,str(path)],180)
        elif receipt.get("drive_slot",1)==1:
            self.call(self.original,["copyto",self.source+name,str(path)],180)
        else:
            raise MediaBlocked("Unsupported page archive.")
        if checksum(path)!=digest:raise MediaBlocked("Page checksum mismatch.")
        return path
    def put_video(self,path,kind,timeout=3600):
        length=path.stat().st_size
        digest=checksum(path);name=f"{kind}/{digest[:2]}/{digest}{path.suffix.lower()}"
        md5=checksum(path,"md5")
        tried=set()
        transfer_error=None
        while True:
            try:
                storage=self.output_drive(length+RESERVE,tried)
            except StorageHold:
                if transfer_error:
                    raise transfer_error
                raise
            try:
                goal=storage.destination+"/"+name
                if kind=="parts":
                    print(f"Assembly uploading {length / RESERVE:.2f} GiB to Drive {storage.dest}.",flush=True)
                # Larger chunks reduce request count; the upload may finish even if its response is lost.
                flags=["--drive-chunk-size","64M","--low-level-retries","10"] if length>=RESERVE else []
                try:
                    storage.call(storage.target,["copyto",str(path),goal,"--immutable","--checksum",*flags],timeout)
                except DriveTransient as upload_error:
                    try:
                        existing=json.loads(storage.call(storage.target,["lsjson",goal,"--stat","--hash"],120))
                    except (MediaBlocked,ValueError):
                        raise upload_error
                    hashes={k.lower():v.lower() for k,v in existing.get('Hashes',{}).items()}
                    if existing.get('Size')!=length or hashes.get('md5')!=md5:
                        raise upload_error
                    return {"object":name,"sha256":digest,"bytes":length,"drive_file_id":existing.get("ID"),"storage_slot":storage.dest}
                for attempt in range(3):
                    try:
                        result=json.loads(storage.call(storage.target,["lsjson",goal,"--stat","--hash"],120))
                        break
                    except (MediaNotFound,DriveTransient) as error:
                        if attempt==2:
                            raise DriveTransient("Uploaded media verification is temporarily unavailable.") from error
                        time.sleep(2*(attempt+1))
                hashes={k.lower():v for k,v in result.get("Hashes",{}).items()}
                if result.get("Size")!=length or hashes.get("md5","").lower()!=md5:
                    raise MediaBlocked("Final upload verification failed.")
                return {"object":name,"sha256":digest,"bytes":length,"drive_file_id":result.get("ID"),"storage_slot":storage.dest}
            except MediaBlocked as exc:
                if "verification failed" in str(exc):
                    raise
                transfer_error=exc if not isinstance(transfer_error,DriveRateLimited) else transfer_error
                tried.add(storage.dest)

def load(archive,rows,*paths):
    wanted={n:rows[n]["sha256"] for n in paths if n in rows}
    data=archive.get_many(wanted.values())
    return {n:json.loads(data[h].read_bytes()) for n,h in wanted.items()}

def chapter(archive,rows,body,progress):
    from manga_bot.camera_v11 import plan
    from manga_bot.media import transcribe
    from cloud_render import render
    from render_tasks import inspect_video, media_tools
    member=body["unit"]
    root=f"manga/{body['manga']}/job/"
    folder=root+"units/"+member+"/"
    scope=root+f"parts/{body['part']}/scope.json"
    previous=folder+"chapter.mp4"
    stored=load(archive,rows,scope,folder+"video.json")
    if member not in {unit["id"] for unit in stored[scope]["units"]}:
        raise MediaBlocked("Unit is outside the frozen part.")
    if previous in rows and folder+"video.json" in stored:
        row=rows[previous]
        info=stored[folder+"video.json"]
        if row["sha256"]==info["sha256"] and info.get("technical_qa"):
            return {"unit":member,"sha256":row["sha256"],"bytes":row["size"],"source":"legacy",
                    "reason":"Reused the verified existing render."}
    archive.output_drive(2*RESERVE)
    progress(15)
    files=load(archive,rows,root+"inventory.json",folder+"draft.json",folder+"source-ledger.json",
               folder+"audio-prepared.json",folder+"speech-timing.json",folder+"focus-timing.json")
    unit=next(u for u in files[root+"inventory.json"]["units"] if u["id"]==member)
    draft=files[folder+"draft.json"]
    index=files[folder+"source-ledger.json"]["index"]
    audio_expected=files[folder+"audio-prepared.json"]
    audio_hash=rows[folder+"narration.wav"]["sha256"]
    if audio_expected["text_sha256"]!=draft["text_sha256"] or audio_expected["audio_sha256"]!=audio_hash:
        raise MediaBlocked("Saved narration differs from the frozen draft.")
    seen={b["page_id"] for b in draft["beats"]}
    media={}
    for page in unit["pages"]:
        pid=page["page_id"]
        if pid not in seen:continue
        path=page["path"].replace("\\","/")
        source=path.rsplit("/source/",1)[-1]
        image=f"manga/{body['manga']}/upscaled/"+str(Path(source).with_suffix(".png")).replace("\\","/")
        receipt=image[:-4]+".upscale.json"
        if image not in rows or receipt not in rows:raise MediaBlocked(f"Missing verified upscale for {pid}.")
        media[pid]=(page,image,receipt)
    meta=load(archive,rows,*[receipt for _,_,receipt in media.values()],
              *[f"{root}visual-layout/{pid}.json" for pid in seen],*[f"{root}pages/{pid}.json" for pid in seen])
    blobs=archive.get_many([audio_hash,*[rows[image]["sha256"] for _,image,_ in media.values()]])
    pages={};panel_bounds={};layouts={}
    for pid,(page,image,receipt) in media.items():
        info=meta[receipt];digest=rows[image]["sha256"]
        if info["source_sha256"]!=page["sha256"] or info["output_sha256"]!=digest or info.get("scale")!=4:
            raise MediaBlocked(f"Upscale receipt mismatch for {pid}.")
        pages[pid]={**page,"path":str(blobs[digest]),"sha256":digest,"size":info["size"]}
        layout=meta.get(f"{root}visual-layout/{pid}.json")
        if layout and layout.get("source_sha256")==page["sha256"]:layouts[pid]=layout
        evidence=meta.get(f"{root}pages/{pid}.json",{}).get("reading",{}).get("pages",[])
        if evidence:panel_bounds[pid]=[obj["region"] for obj in evidence[0]["panels"]]
    progress(35)
    audio=blobs[audio_hash]
    timing=files.get(folder+"speech-timing.json")
    if not timing:
        names=list(dict.fromkeys(e["name"] for e in draft["entities"] if e["name"]))
        (archive.root/"alignment").mkdir()
        timing=transcribe(audio,archive.root/"alignment",draft["beats"],names)
    profile=stored[scope].get("render_profile",{"width":1280,"height":720,"fps":30})
    profile={key:value for key,value in profile.items() if key!="engine"}
    camera=plan(draft["beats"],timing["cues"],index,pages,layouts,profile,
                files.get(folder+"focus-timing.json",{}).get("cues",{}),panel_bounds)
    progress(50)
    target=archive.root/"render"
    receipt=render(camera,audio,target)
    progress(88)
    meta=inspect_video(target/"video.mp4",media_tools()[1])
    return {"unit":member,"source":"vnext",**meta,**archive.put_video(target/"video.mp4","renders"),
            "render_seconds":receipt.get("render_seconds"),"encoder":receipt["encoder"],
            "encoder_check":receipt["encoder_check"],"camera_backend":receipt["camera_backend"],
            "camera_check":receipt["camera_check"]}

def assemble(archive,rows,task,body,progress):
    frozen=f"manga/{body['manga']}/job/parts/{body['part']}/scope.json"
    scope=load(archive,rows,frozen)[frozen]
    order=[item["id"] for item in scope["units"]]
    if body["units"]!=order:raise MediaBlocked("Assembly order differs from the frozen part.")
    return assemble_verified(archive,rows,body,order,task["inputs"],progress)

def stream_signature(path, ffprobe):
    result = subprocess.check_output([
        ffprobe, "-v", "error", "-show_data_hash", "sha256", "-show_entries",
        "stream=codec_type,codec_name,width,height,pix_fmt,time_base,avg_frame_rate,sample_rate,channels,extradata_hash",
        "-of", "json", str(path),
    ], timeout=60)
    streams = json.loads(result)["streams"]
    if [stream.get("codec_type") for stream in streams] != ["video", "audio"]:
        return None
    if any(not stream.get("extradata_hash") for stream in streams):
        return None
    return streams


def join_verified(archive, clips, body, ffmpeg, ffprobe, progress):
    from render_tasks import inspect_video
    started=time.monotonic()
    listing = archive.root / "clips.txt"
    listing.write_text("".join(f"file '{clip.name}'" + chr(10) for clip in clips), encoding="ascii")
    final = archive.root / "video.mp4"
    subprocess.run([ffmpeg,"-v","error","-y","-f","concat","-safe","1","-i",str(listing),"-c","copy",
                    "-movflags","+faststart",str(final)],check=True,capture_output=True,timeout=900)
    progress(82)
    print(f"Assembly joined {len(clips)} clips in {time.monotonic()-started:.1f}s.",flush=True)
    # Inputs were individually verified and the concat is a stream copy. Scan
    # every packet, then decode around each join rather than decoding hours again.
    subprocess.run([ffmpeg,"-v","error","-xerror","-i",str(final),"-map","0:v:0","-map","0:a:0","-c","copy","-f","null","-"],
                   check=True,capture_output=True,timeout=900)
    meta=inspect_video(final,ffprobe)
    position=0.0
    for clip in clips:
        start=max(0.0,position-0.5)
        subprocess.run([ffmpeg,"-v","error","-xerror","-ss",str(start),"-i",str(final),"-t","1.5","-f","null","-"],
                       check=True,capture_output=True,timeout=45)
        position+=inspect_video(clip,ffprobe)["duration"]
    subprocess.run([ffmpeg,"-v","error","-xerror","-ss",str(max(0.0,meta['duration']-1.5)),"-i",str(final),"-t","1.5","-f","null","-"],
                   check=True,capture_output=True,timeout=45)
    timeline=part_timeline(clips,final,body,ffprobe,meta["fps"])
    progress(95)
    print(f"Assembly verified in {time.monotonic()-started:.1f}s.",flush=True)
    return {**meta,**archive.put_video(final,"parts"),"units":len(body.get("units",clips)),"part":body["part"],
            "publication":"private archive","title":body.get("title"),"timeline":timeline}


def part_timeline(clips, final, body, ffprobe, fps):
    from editorial import CLOSING_ROLES, OPENING_ROLES

    def frames(video):
        value=subprocess.check_output([ffprobe,"-v","error","-select_streams","v:0","-show_entries",
             "stream=nb_frames","-of","csv=p=0",str(video)],timeout=60,text=True).strip()
        if not value.isdecimal() or int(value)<1:
            raise MediaBlocked("Final edit could not be verified to the frame.")
        return int(value)

    def segments(roles):
        available = {clip.stem: clip for clip in clips}
        return [(role, frames(available[f'{role}-segment'])) for role in roles if f'{role}-segment' in available]

    prepend = segments(('opening', *OPENING_ROLES))
    append = segments((*CLOSING_ROLES, 'closing'))
    opening = sum(length for _,length in prepend)
    closing = sum(length for _,length in append)
    total=frames(final)
    if opening+closing>=total:
        raise MediaBlocked("Final edit does not contain a verified story interval.")
    ranges = []
    position = 0
    for role,length in [*prepend, ('story', total-opening-closing), *append]:
        entry = {'kind':role, 'start_frame':position, 'end_frame':position+length}
        if role != 'story':
            entry['text'] = body.get('editorial_text',{}).get(role,'')
        ranges.append(entry)
        position += length
    return {"fps":fps,"frames":total,"ranges":ranges}


def presentation_card(path, role, title, width, height):
    from PIL import Image, ImageDraw, ImageFont

    background = Image.new('RGB',(width,height),'#f6f2e9')
    draw = ImageDraw.Draw(background)
    left = round(width*0.116)
    baseline = round(height*0.43)
    ink = '#272522'
    labels = {'opening':'Introduction','intro':'Introduction','recap':'Previously',
              'closing':'Closing','outro':'Closing','credits':'Credits','cta':'Thanks for watching'}
    draw.line((left,baseline,left+width*0.055,baseline),fill='#88694e',width=max(2,height//185))
    draw.text((left,baseline-height*0.055),labels[role],fill=ink,font=ImageFont.load_default(size=max(16,height//30)))
    value = ' '.join((title or 'Manga recap').split())
    size = height//12
    font = ImageFont.load_default(size=size)
    while size>18 and draw.textlength(value,font=font)>width*0.77:
        size -= 2
        font = ImageFont.load_default(size=size)
    while len(value)>1 and draw.textlength(value,font=font)>width*0.77:
        value = value[:-2].rstrip('… ')+'…'
    draw.text((left,baseline+height*0.035),value,fill=ink,font=font)
    background.save(path)


def add_editorial_clips(archive, clips, settings, inputs, ffmpeg, ffprobe, *, normalized=False,
                        card_style='manga',title=None):
    from editorial import CLOSING_ROLES, OPENING_ROLES
    from render_tasks import inspect_video

    sides = []
    for opening, adjacent, roles in ((True, clips[0], ('opening', *OPENING_ROLES)),
                                     (False, clips[-1], (*CLOSING_ROLES, 'closing'))):
        side = []
        sides.append(side)
        used = [role for role in roles if role in settings]
        if not used:
            continue
        info = inspect_video(adjacent,ffprobe)
        still = archive.root/('open-still.png' if opening else 'close-still.png')
        seek = 0 if opening else max(0,info["duration"]-0.25)
        if card_style=='manga':
            subprocess.run([ffmpeg,"-v","error","-y","-ss",str(seek),"-i",str(adjacent),"-frames:v","1",str(still)],
                           check=True,capture_output=True,timeout=120)
            if not still.is_file():
                raise MediaBlocked("Could not extract the frame for a part transition.")
        quality,rate,buffer = ("17","10M","20M") if info["width"]>=1920 else ("19","6M","12M")
        constraints = ["-maxrate",rate,"-bufsize",buffer] if normalized else ["-threads","4"]
        for i,role in enumerate(used):
            if card_style=='paper':
                still = archive.root/f'{role}-card.png'
                presentation_card(still,role,title,info['width'],info['height'])
            receipt = inputs[settings[role]]
            from cloud_narration import restore_narration

            audio = archive.root/f'{role}.wav'
            speech_info = restore_narration(archive,receipt,audio)
            pad = 0.24 if i==0 else 0.10
            duration = speech_info['audio_seconds']+pad+0.20
            effects = []
            if opening and i==0:
                effects = ['-vf','fade=t=in:d=0.18:color=white']
            elif not opening and i==len(used)-1:
                effects = ['-vf',f'fade=t=out:st={max(0,duration-0.22):.3f}:d=0.22:color=white']
            target = archive.root/f'{role}-segment.mp4'
            subprocess.run([ffmpeg,'-v','error','-y','-loop','1','-framerate',info['fps'],'-i',str(still),
                            '-i',str(audio),'-af',f'adelay={round(pad*1000)}:all=1,apad',*effects,
                            '-t',str(duration),'-c:v','libx264','-preset','veryfast','-crf',quality,*constraints,
                            '-pix_fmt','yuv420p','-c:a','aac','-b:a','160k','-ar',str(info['audio_rate']),
                            '-ac',str(info['audio_channels']),str(target)],check=True,capture_output=True,timeout=180)
            side.append(target)
    return [*sides[0], *clips, *sides[1]]


def assemble_verified(archive,rows,body,order,inputs,progress):
    from render_tasks import inspect_video, media_tools
    ffmpeg,ffprobe=media_tools()
    source={item["unit"]:item for item in inputs if "unit" in item}
    editorial=body.get("editorial")
    by_id={item.get("id"):item for item in inputs}
    if set(source)!=set(order) or len(order)!=len(set(order)):
        raise MediaBlocked("Assembly scope differs from the completed unit receipts.")
    preloaded = {}
    size = sum(item.get("bytes", 0) for item in source.values())
    if size and all(item["source"] == "vnext" for item in source.values()) and (
        shutil.disk_usage(archive.root).free > 2.2 * size + 1024 ** 3
    ):
        for i,unit in enumerate(order):
            item = source[unit]
            preloaded[unit] = archive.get_output("renders",item,archive.root/f"input-{i:03}.mp4",".mp4")
            progress(10 + int(60 * (i + 1) / len(order)))
        print(f"Assembly downloaded {len(order)} clips.",flush=True)
        clips=[preloaded[unit] for unit in order]
        if editorial is not None:
            clips=add_editorial_clips(archive,clips,editorial,by_id,ffmpeg,ffprobe,
                                      card_style=body.get('card_style','manga'),title=body.get('title'))
        signatures = [stream_signature(clip,ffprobe) for clip in clips]
        if signatures[0] and all(signature == signatures[0] for signature in signatures):
            try:
                receipt=join_verified(archive,clips,body,ffmpeg,ffprobe,progress)
                return {**receipt,"assembly":"stream copy"}
            except subprocess.CalledProcessError:
                (archive.root/"video.mp4").unlink(missing_ok=True)
    output=[];format=None
    for i,unit in enumerate(order):
        result=source[unit];digest=result["sha256"]
        if result["source"]=="legacy":
            name=f"manga/{body['manga']}/job/units/{unit}/chapter.mp4"
            if rows[name]["sha256"]!=digest:raise MediaBlocked("Legacy render hash changed.")
            path=archive.get_many([digest])[digest]
        else:
            path=preloaded.get(unit) or archive.get_output("renders",result,archive.root/"input.mp4",".mp4")
        chunk=archive.root/f"clip-{i:02}.mp4"
        # Bound assembly disk use and give all clips identical encoding parameters.
        current=inspect_video(path,ffprobe)
        size=(current["width"],current["height"],current["fps"])
        if format is not None and size!=format:raise MediaBlocked("Part units have different render dimensions or frame rates.")
        format=size
        quality,rate,buffer=("17","10M","20M") if size[0]>=1920 else ("19","6M","12M")
        subprocess.run([ffmpeg,"-v","error","-y","-i",str(path),"-map","0:v:0","-map","0:a:0",
                        "-c:v","libx264","-preset","veryfast","-crf",quality,"-maxrate",rate,"-bufsize",buffer,
                        "-pix_fmt","yuv420p","-c:a","aac","-b:a","160k","-ar","48000","-ac","1",str(chunk)],
                        check=True,capture_output=True,timeout=2700)
        path.unlink()
        output.append(chunk)
        progress(10+int(70*(i+1)/len(order)))
    if editorial is not None:
        output=add_editorial_clips(archive,output,editorial,by_id,ffmpeg,ffprobe,normalized=True,
                                   card_style=body.get('card_style','manga'),title=body.get('title'))
    return {**join_verified(archive,output,body,ffmpeg,ffprobe,progress),"assembly":"normalized"}

def process(task,cloud):
    body=json.loads(task["payload"])
    def report(percent):
        cloud("/worker/heartbeat",{"id":task["id"],"lease":task["lease"],"progress":percent})
    try:
        with tempfile.TemporaryDirectory(prefix="vnext-part-") as tmp:
            archive=Archive(Path(tmp),body["drive_slot"])
            if task["kind"]=="render_written":
                from cloud_written_media import render_written
                return "done",render_written(archive,task,body,report),0
            if task["kind"]=="assemble_written":
                return "done",assemble_verified(archive,{},body,body["units"],task["inputs"],report),0
            rows=archive.manifest(body["manifest"])
            result=(chapter(archive,rows,body,report) if task["kind"]=="render_legacy"
                    else assemble(archive,rows,task,body,report))
        return "done",result,0
    except MissingMediaInput as error:
        return "review",{"reason":str(error),"missing_task":error.task_id,"missing_sha256":error.digest},0
    except DriveCapacityUnavailable as error:
        return "deferred",{"reason":str(error)},300
    except StorageHold as error:
        return "deferred",{"reason":str(error)},3600
    except DriveTransient as error:
        return "deferred",{"reason":str(error)},300
    except MediaBlocked as error:
        return "review",{"reason":str(error)},0
