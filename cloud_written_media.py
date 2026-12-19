"""Render an accepted current-generation script using verified source and speech receipts."""
from contextlib import ExitStack
import hashlib
import json
import os
import re
import time
import wave

from animevideo_upscale import ANIME_UPSCALE
from editorial import recap_tail
from cloud_media import MediaBlocked, RESERVE, checksum
from cloud_camera import polish_camera, prefilter_pages
from cloud_narration import MODEL, VOICE, restore_narration


def join_speech(archive, speech, target, processing=None):
    frames = 0
    wanted = None
    with ExitStack() as stack:
        for receipt in speech:
            if receipt.get("voice") != VOICE or receipt.get("model") != MODEL:
                raise MediaBlocked("Speech chunks must share one narrator model and voice.")
            clip = target.with_name("chunk.wav")
            stats = restore_narration(archive, receipt, clip)
            if processing is not None:
                processing.append(stats)
            with wave.open(str(clip), "rb") as segment:
                params = (segment.getnchannels(), segment.getsampwidth(), segment.getframerate())
                if wanted is None:
                    wanted = params
                    output = stack.enter_context(wave.open(str(target), "wb"))
                    output.setnchannels(params[0])
                    output.setsampwidth(params[1])
                    output.setframerate(params[2])
                if params != wanted:
                    raise MediaBlocked("Speech chunks have different PCM formats.")
                frames += segment.getnframes()
                output.writeframesraw(segment.readframes(segment.getnframes()))
            clip.unlink()
    if not frames or wanted is None:
        raise MediaBlocked("Narration contains no samples.")
    return frames / wanted[2]


def match_focus_phrases(beats, timing, index, layouts=None):
    """Precompute exact, unique source phrases present in a beat's narration."""
    cues = {cue["beat_id"]: cue for cue in timing["cues"]}
    result = {}
    for beat in beats:
        cue = cues[beat["id"]]
        spoken = []
        for word in timing["words"]:
            if cue["start"] <= word["start"] < cue["end"]:
                spoken.extend((token.lower(), word["start"]) for token in re.findall(r"[A-Za-z0-9]+", word["word"]))
        trigrams = {}
        for i in range(len(spoken) - 2):
            phrase = tuple(item[0] for item in spoken[i:i + 3])
            trigrams.setdefault(phrase, []).append(spoken[i][1])
        named = []
        required_panels = {tuple(index[ref]["panel"]) for ref in beat["source_ids"]
                           if index[ref]["page_id"] == beat["page_id"]}
        panels = set()
        for ref in beat["source_ids"]:
            source = index[ref]
            if source["page_id"] != beat["page_id"]:
                continue
            panel = tuple(source["panel"])
            if panel in panels:
                continue
            words = re.findall(r"[a-z0-9]+", source["text"].lower())
            matches = []
            for i in range(len(words) - 2):
                phrase = tuple(words[i:i + 3])
                times = trigrams.get(phrase, [])
                if len(times) == 1 and any(len(word) >= 5 for word in phrase):
                    matches.append((times[0], phrase))
            if not matches:
                continue
            at, phrase = min(matches)
            panels.add(panel)
            anchor = next((anchor for anchor in (layouts or {}).get(source['page_id'],{}).get('anchors',[])
                           if ref in anchor['source_ids']), None)
            geometry = anchor or {'subject_box':source['panel'],'panel_box':source['panel'],'kind':'panel'}
            named.append({'at':at,'phrase':' '.join(phrase),'anchor':{**geometry,'source_ids':[ref]}})
        # Keep the lead panel when a single later mention was the only match.
        if len(named) > 1 and panels == required_panels and min(row["at"] for row in named) - cue["start"] < 1.1:
            ordered = sorted(named,key=lambda row:row['at'])
            sequence = [index[row['anchor']['source_ids'][0]]['order'] for row in ordered]
            if sequence == sorted(sequence):
                result[beat["id"]] = ordered
    return result


def subject_layouts(readings, index):
    layouts = {}
    for row in readings:
        anchors = []
        refs = [item for item in index.values() if item['page_id']==row['page_id']]
        for subject in row.get('subjects',[]):
            box = subject['panel_box']
            matched = [item for item in refs if all(abs(left-right)<0.003 for left,right in zip(item['panel'],box))]
            if matched:
                anchors.append({**subject,'panel_box':matched[0]['panel'],'source_ids':[item['id'] for item in matched],
                                'kind':'character','confidence':0.85})
        layouts[row['page_id']] = {'anchors':anchors}
    return layouts


def align_without_prompt(audio, target, beats, signature):
    """Independent recognition pass when prompted transcription cannot align."""
    from camera_engine import align_beats
    from cloud_narration import whisper
    from manga_bot.core import Attention
    import numpy as np
    import subprocess

    pcm = subprocess.check_output(["ffmpeg","-nostdin","-v","error","-i",str(audio),
                                  "-ac","1","-ar","16000","-f","s16le","pipe:1"])
    signal = np.frombuffer(pcm,dtype="<i2").astype(np.float32)/32768
    with wave.open(str(audio),"rb") as clip:
        duration = clip.getnframes()/clip.getframerate()
    for name in ("base.en","small.en"):
        segments,_ = whisper(name).transcribe(signal,language="en",word_timestamps=True,
                                             beam_size=5,vad_filter=False)
        words = [{"word":w.word,"start":w.start,"end":w.end} for segment in segments for w in segment.words]
        try:
            cues,ratio = align_beats(beats,words,duration)
        except ValueError:
            continue
        value = {"signature":signature,"method":"Local Whisper "+name+" (unprompted)","words":words,
                 "cues":cues,"alignment_ratio":ratio}
        (target/"speech-timing.json").write_text(json.dumps(value),encoding="utf-8")
        return value
    raise Attention("Speech alignment failed after independent transcription")


def speech_timing(archive, audio, draft, transcribe, *, require_words=False):
    from manga_bot.core import digest

    names = list(dict.fromkeys(entity["name"] for entity in draft["entities"] if entity["name"]))
    beats = draft["beats"]
    signature = digest({"audio": checksum(audio), "beats": beats, "names": names, "version": 2})
    if len(beats) == 1 and not require_words:
        with wave.open(str(audio), "rb") as clip:
            duration = clip.getnframes() / clip.getframerate()
        if duration <= 0:
            raise MediaBlocked("Narration contains no samples.")
        return {"signature": signature, "method": "Measured single-beat audio", "words": [],
                "cues": [{"beat_id": beats[0]["id"], "start": 0.0, "end": duration}]}
    target = archive.root / "alignment"
    target.mkdir()
    cached = target / "speech-timing.json"
    remote = f"{archive.destination}/alignment/{signature[:2]}/{signature}.json"
    try:
        archive.call(archive.target, ["copyto", remote, str(cached)], 15)
        value = json.loads(cached.read_text(encoding="utf-8"))
        if value["signature"] == signature and value["words"] and (
                [cue["beat_id"] for cue in value["cues"]] == [beat["id"] for beat in beats]):
            return value
    except (MediaBlocked, OSError, ValueError, KeyError, TypeError):
        pass
    cached.unlink(missing_ok=True)
    from manga_bot.core import Attention
    try:
        value = transcribe(audio, target, beats, names)
    except Attention as error:
        if str(error)!="Speech alignment failed after two local models":
            raise
        value = align_without_prompt(audio,target,beats,signature)
    try:
        archive.call(archive.target, ["copyto", str(cached), remote, "--immutable", "--checksum"], 20)
    except MediaBlocked:
        print("Speech alignment cache could not be saved; rendering can continue.", flush=True)
    return value


def panel_coverage(camera, readings, pages):
    """Count panels that fit in a planned hold for at least half a second."""
    viewports = {}
    for shot in camera["shots"]:
        page_id = shot["page_id"]
        width, height = pages[page_id]["size"]
        for target in shot["targets"]:
            if target["until"] - target.get("settled_at", target["at"]) < 0.5:
                continue
            pose = target["pose"]
            page_width = 1080 * width / height * pose["z"]
            page_height = 1080 * pose["z"]
            viewports.setdefault(page_id, []).append((
                0.5 - (960 + pose["x"]) / page_width, 0.5 - (540 + pose["y"]) / page_height,
                0.5 + (960 - pose["x"]) / page_width, 0.5 + (540 - pose["y"]) / page_height,
            ))
    total = visible = 0
    for row in readings:
        for page in row["evidence"].get("pages", []):
            for panel in page.get("panels", []):
                x,y,w,h = panel["region"]
                total += 1
                visible += any(left-.003 <= x and top-.003 <= y and right+.003 >= x+w and bottom+.003 >= y+h
                               for left,top,right,bottom in viewports.get(row["page_id"], ()))
    return {"in_frame": visible, "known": total}


def render_written(archive, task, body, progress):
    from PIL import Image
    from manga_bot.camera_v11 import plan, policy
    from manga_bot.media import transcribe
    from cloud_render import render
    from render_tasks import inspect_video, media_tools
    from series_writing_v9 import ledger

    inputs = {row["id"]: row for row in task["inputs"]}
    draft = inputs[body["writer"]]["draft"]
    if draft["chapter"] != body["unit"]:
        raise MediaBlocked("Writer receipt belongs to a different unit.")
    speech = [inputs[key] for key in body["speech"]]
    expected = hashlib.sha256(" ".join(draft["text"].split()).encode()).hexdigest()
    actual = hashlib.sha256(" ".join(row["speech_text"] for row in speech).encode()).hexdigest()
    if actual != expected:
        raise MediaBlocked("Speech chunk order or content differs from the accepted script.")
    archive.output_drive(2*RESERVE)
    start = time.monotonic()
    audio = archive.root / "voice.wav"
    processing = []
    seconds = join_speech(archive, speech, audio, processing)
    readings = [inputs[key] for key in body["readings"] if "evidence" in inputs[key]]
    _, index = ledger([{"reading": row["evidence"]} for row in readings])
    needed = {beat["page_id"] for beat in draft["beats"]}
    upscaled = {}
    monochrome_pages = set()
    anime = body.get("upscale_model")==ANIME_UPSCALE
    if body.get("upscale"):
        receipt = inputs[body["upscale"]]
        if (receipt.get("scale")!=4 or receipt.get("drive_slot")!=body["drive_slot"]
                or receipt.get("upscale_model")!=body.get("upscale_model")):
            raise MediaBlocked("Upscale receipt format or Drive does not match.")
        upscaled = {item["source_sha256"]: item for item in receipt["artifacts"]}
    pages = {}
    for row in readings:
        page_id = row["page_id"]
        if page_id not in needed:
            continue
        extension = ".png"
        path = archive.root / (page_id + extension)
        source = row
        if body.get("upscale"):
            artifact = upscaled.get(row["sha256"])
            if artifact is None:
                raise MediaBlocked("A referenced original is absent from the upscale receipt.")
            if anime and artifact.get("monochrome"):
                monochrome_pages.add(page_id)
            source = {"archive": "vnext", "drive_slot": artifact.get("storage_slot",body["drive_slot"]), "sha256": artifact["sha256"]}
        archive.get_page(source, path)
        with Image.open(path) as image:
            size = image.size
        pages[page_id] = {"path": str(path), "sha256": checksum(path), "size": size, "page_id": page_id}
    if set(pages) != needed:
        raise MediaBlocked("Accepted script includes a page without a valid source.")
    inputs_ready = time.monotonic()
    progress(35)
    directed = os.environ.get('STUDIO_PANEL_DIRECTION','1')=='1'
    word_cues = directed and any(
        row["page_id"] in needed and len(row["evidence"]["pages"][0]["panels"])>1 for row in readings)
    timing = speech_timing(archive, audio, draft, transcribe, require_words=word_cues)
    settings = {"width": 1920, "height": 1080, "fps": 30, "crf": 17,
                   "drift": 0.0015, "zoom_drift": 0.001, "yaw_degrees": 0.28,
                   "move_seconds": 0.46, "minimum_hold": 1.45, "zoom_relax":0.92,
                   "transitions": ["wipe_right", "dissolve", "wipe_left"]}
    if directed:
        from cloud_panel_direction import direct_panels
        settings.update(drift=0,zoom_drift=0,yaw_degrees=0,motion_blur=0)
        camera, coverage = direct_panels(readings,draft,timing,pages,policy(settings),scene_level=True)
        visible={row['panel'] for row in camera['panel_direction']
                 if row['visible_frames']>=min(round(settings['fps']*.4),row['end_frame']-row['start_frame'])}
        coverage.update(planned_panels=coverage['in_frame'],in_frame=len(visible),geometry_verified=len(visible),
                        geometry_known=coverage['known'],intact_pages=len(pages),
                        connected_moves=sum(move['role']=='panel_transfer' for shot in camera['shots'] for move in shot['moves']),
                        shared_scene_panels=sum(row['layout']=='shared scene' for row in camera['panel_direction']),
                        word_anchors=sum(row['sync']=='spoken phrase' for row in camera['panel_direction']))
        prefilter_pages(camera, archive.root, area_only=anime, monochrome_pages=monochrome_pages)
    else:
        layouts = subject_layouts(readings,index)
        focus = match_focus_phrases(draft["beats"], timing, index, layouts)
        camera = plan(draft["beats"], timing["cues"], index, pages, layouts, settings, focus)
        polish_camera(camera, pages, draft['beats'])
        if anime:
            camera["config"].update(interpolation="cubic",motion_blur=0)
        coverage = panel_coverage(camera, readings, pages)
        prefilter_pages(camera, archive.root, area_only=anime, monochrome_pages=monochrome_pages)
    progress(50)
    target = archive.root / "render"
    render_start = time.monotonic()
    rendered = render(camera, audio, target)
    video = target / "video.mp4"
    meta = inspect_video(video, media_tools()[1])
    progress(88)
    upload_start = time.monotonic()
    saved = archive.put_video(video, "renders")
    elapsed = time.monotonic()
    timings = {"restore": round(inputs_ready-start,1), "prepare": round(render_start-inputs_ready,1),
               "render_and_verify": round(upload_start-render_start,1), "save": round(elapsed-upload_start,1)}
    print(f"{body['unit']} produced {seconds:.1f}s of video in {elapsed-start:.1f}s. "
          + ", ".join(f"{phase} {duration}s" for phase,duration in timings.items()), flush=True)
    return {
        "unit": body["unit"], "source": "vnext", "duration_seconds": seconds,
        "text_sha256": draft["text_sha256"], "boundary": draft["boundary"], "chapters": draft["chapters"],
        "panel_coverage": coverage, "timings_seconds": timings, "encoder": rendered["encoder"],
        "alignment_cache": timing.get('signature'),
        "narration": {"words":len(draft["text"].split()),
                      "effective_wpm":round(len(draft["text"].split())*60/seconds,1),"clips":processing},
        "encoder_check": rendered["encoder_check"], "camera_backend": rendered["camera_backend"],
        "camera_check": rendered["camera_check"],
        "upscale_model": body.get("upscale_model"),
        "recap_tail": recap_tail(draft),
        **meta, **saved,
    }
