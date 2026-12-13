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
    script = [normalized(w) for w in text.split()[:18]]
    spoken = [(normalized(row["word"]),row) for row in words if normalized(row["word"])][:len(prefix)+len(script)+4]
    if not script:
        raise ValueError("Speech script is empty.")
    match = SequenceMatcher(None,prefix+script,[word for word,_ in spoken],autojunk=False)
    indices = {i+offset:j+offset for i,j,count in match.get_matching_blocks() for offset in range(count)}
    if not all(i in indices for i in (len(prefix)-2,len(prefix)-1,len(prefix))):
        raise ValueError("Could not verify the narration opening and lead-in boundary.")
    at = indices[len(prefix)]
    if (at!=indices[len(prefix)-1]+1 or match.ratio()<.68 or
            sum(i in indices for i in range(len(prefix),len(prefix)+min(8,len(script))))<min(6,len(script))):
        raise ValueError("The narration opening was ambiguous.")
    previous_end = float(spoken[at-1][1]["end"])
    start = float(spoken[at][1]["start"])
    if not 1 < previous_end <= start < 15:
        raise ValueError("No clean separation between the lead-in and narration.")
    # Word onset timestamps may be late on a short initial word. Keep a
    # little of the inter-sentence pause when the recognizer finds one.
    return min(start,max(previous_end+.015,start-.25))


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


def restore_narration(archive, receipt, target):
    from cloud_media import MediaBlocked

    profile = receipt.get("speech_profile")
    if not profile:
        archive.get_output("speech",receipt,target,".wav")
        with wave.open(str(target),"rb") as clip:
            seconds = clip.getnframes()/clip.getframerate()
        return {"audio_seconds":seconds}
    if profile!=PROFILE:
        raise MediaBlocked("Unrecognized narration processing profile.")
    raw = target.with_suffix(".raw.wav")
    archive.get_output("speech",receipt,raw,".wav")
    try:
        text = receipt["speech_text"]
        return finish_clip(raw,target,text,opening_boundary(raw,text))
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError, wave.Error) as error:
        raise MediaBlocked("Saved speech needs local lead-in verification before it can be used.") from error
    finally:
        raw.unlink(missing_ok=True)
