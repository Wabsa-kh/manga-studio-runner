"""Production Charon narration and sample-accurate removal of its lead-in."""
import base64
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path
import re
import subprocess
import wave


MODEL = "gemini-3.8-flash-tts"
VOICE = "Charon"
ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/interactions"
LEAD_IN = "Take a breath and picture the road ahead. Every turn brings something new into view."
STYLE = (
    "One steady conversational English narrator, close and relaxed. Keep the same pitch, accent, "
    "energy and microphone distance throughout. Already mid-story from the first word. "
    "Move briskly at about 207 words per minute, with short natural pauses and room for important beats. "
    "Use the same voice for quoted dialogue."
)
TARGET_WPM = 207
PROFILE = "charon-lead-in-v1"
READY_PROFILE = "charon-prepared-v2"
DIRECT_RETRY = "Narration warm-up could not be verified; retrying with direct Charon speech."


def payload(text, warm=True):
    script = f"{LEAD_IN}\n\n{text}" if warm else text
    return {
        "model":MODEL,
        "input":[{"type":"user_input","content":[{"type":"text","text":script,
            "annotations":[{"type":"speech_metadata","style":STYLE}]}]}],
        "response_format":{"type":"audio"},
        "generation_config":{"speech_config":[{"voice":VOICE}]},
    }


def write_response(result, target):
    clips = [content for step in result.get("steps", []) if step.get("type")=="model_output"
             for content in step.get("content", []) if content.get("type")=="audio"]
    if len(clips)!=1:
        raise ValueError("Speech returned an unexpected number of audio blocks.")
    target.write_bytes(base64.b64decode(clips[0]["data"],validate=True))


def boundary(text, words):
    """Find the real opening using both the end of the lead-in and the script."""
    def normalized(word):
        return re.sub(r"[^a-z0-9]", "", word.lower())

    prefix = [normalized(w) for w in LEAD_IN.split()]
    script = [token for word in text.split()[:18] if (token := normalized(word))]
    spoken = [(normalized(row["word"]),row) for row in words if normalized(row["word"])][:len(prefix)+len(script)+4]
    if not script:
        raise ValueError("Speech script is empty.")
    observed = [word for word,_ in spoken]
    # Gemini sometimes omits the second warm-up sentence. Accept either complete
    # sentence boundary only when the following narration independently matches.
    first_sentence = len(LEAD_IN.split(".",1)[0].split())
    for lead in (prefix,prefix[:first_sentence]):
        matcher = SequenceMatcher(None,lead+script,observed,autojunk=False)
        matches = {i+offset:j+offset for i,j,count in matcher.get_matching_blocks() for offset in range(count)}
        tail = [matches[i] for i in range(len(lead)-5,len(lead)) if i in matches]
        if (len(tail)<3 or len(lead)-1 not in matches or
                sum(i in matches for i in range(len(lead)))<len(lead)-2):
            continue
        if len(lead)<len(prefix) and any(i not in matches for i in range(len(lead))):
            continue
        at = tail[-1]+1
        if at>=len(observed):
            continue
        # Names often have a different spelling in the recognizer. Keep the
        # actual first spoken word when its spelling is close and the remaining
        # opening independently confirms that this is the correct sentence.
        first = script[0]
        seen = observed[at]
        first_matches = first==seen or (min(len(first),len(seen))>=4 and
            SequenceMatcher(None,first,seen,autojunk=False).ratio()>=.75)
        if not first_matches:
            continue
        aligned = SequenceMatcher(None,script,observed[at:at+len(script)+4],autojunk=False)
        opening = {i+offset:j+offset for i,j,count in aligned.get_matching_blocks() for offset in range(count)}
        needed = min(8,len(script))
        if (1+sum(i in opening for i in range(1,needed))<min(6,needed) or
                (first!=seen and len(script)>1 and opening.get(1)!=1)):
            continue
        previous_end = float(spoken[at-1][1]["end"])
        start = float(spoken[at][1]["start"])
        if not 1 < previous_end <= start < 15:
            continue
        # Retain a little of the natural pause before the first narrated word.
        return min(start,max(previous_end+.015,start-.25))
    raise ValueError("Could not verify the narration opening and lead-in boundary.")


@lru_cache(maxsize=2)
def whisper(name):
    from faster_whisper import WhisperModel

    return WhisperModel(name,device="cpu",compute_type="int8",cpu_threads=4,
                        download_root=str(Path("video-preview-v5/local-model-cache").resolve()))


def opening_boundary(raw, text):
    import numpy as np

    pcm = subprocess.check_output(["ffmpeg","-nostdin","-v","error","-i",str(raw),"-t","16",
                                   "-ac","1","-ar","16000","-f","s16le","pipe:1"])
    signal = np.frombuffer(pcm,dtype="<i2").astype(np.float32)/32768
    for name in ("tiny.en","base.en"):
        segments,_ = whisper(name).transcribe(signal,language="en",word_timestamps=True,
                                             beam_size=5,vad_filter=False)
        words = [{"word":w.word,"start":w.start,"end":w.end} for segment in segments for w in segment.words]
        try:
            return boundary(text,words)
        except ValueError as error:
            if name=="base.en":
                raise ValueError("Could not verify the warm-up boundary. The saved speech can be reprocessed.") from error


def pace_factor(wpm):
    # Keep neighboring requests within a narrow range around the reference's
    # typical pace. One uniform factor per clip preserves its internal pauses.
    return 1.0 if 203<=wpm<=212 else max(.90,min(1.15,TARGET_WPM/wpm))


def finish_clip(raw, target, text, trim):
    with wave.open(str(raw),"rb") as source:
        duration = source.getnframes()/source.getframerate()
    seconds = duration-trim
    words = len(text.split())
    if not words or not seconds>0:
        raise ValueError("Speech has no usable duration.")
    natural = words*60/seconds
    if words>=16 and not 105<=natural<=330:
        raise ValueError("Speech duration suggests missing or repeated words.")
    tempo = pace_factor(natural) if words>=16 else 1.0
    subprocess.run(["ffmpeg","-nostdin","-v","error","-y","-ss",f"{trim:.4f}","-i",str(raw),
                    "-af",f"atempo={tempo:.8f},loudnorm=I=-16:TP=-1.5:LRA=10",
                    "-ac","1","-ar","24000","-c:a","pcm_s16le",str(target)],
                   check=True, capture_output=True)
    with wave.open(str(target),"rb") as output:
        final = output.getnframes()/output.getframerate()
    return {"words":words,"trimmed_seconds":round(trim,3),"audio_seconds":round(final,3),
            "before_wpm":round(natural,1),"effective_wpm":round(words*60/final,1),"tempo_factor":round(tempo,4)}


def prepare_narration(raw, target, text, *, warm):
    """Validate and normalize speech before a render can depend on it."""
    trim = opening_boundary(raw,text) if warm else 0
    return finish_clip(raw,target,text,trim)


def restore_narration(archive, receipt, target):
    from cloud_media import MediaBlocked

    profile = receipt.get("speech_profile")
    if not profile or profile==READY_PROFILE:
        archive.get_output("speech",receipt,target,".wav")
        with wave.open(str(target),"rb") as clip:
            seconds = clip.getnframes()/clip.getframerate()
        return {**receipt.get("speech_processing", {}), "audio_seconds":seconds}
    if profile!=PROFILE:
        raise MediaBlocked("Unrecognized narration processing profile.")
    raw = target.with_suffix(".raw.wav")
    archive.get_output("speech",receipt,raw,".wav")
    try:
        text = receipt["speech_text"]
        return prepare_narration(raw,target,text,warm=True)
    except ValueError as error:
        raise MediaBlocked(f"Saved speech verification: {error}") from error
    except (RuntimeError, OSError, subprocess.SubprocessError, wave.Error) as error:
        raise MediaBlocked(f"Saved speech processing failed: {type(error).__name__}.") from error
    finally:
        raw.unlink(missing_ok=True)
