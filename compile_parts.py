"""Join archived parts in story order using their recorded frame ranges."""
import argparse
from fractions import Fraction
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import time

from cloud_media import MediaBlocked, checksum
from drive_retention import Drive, PRIVATE
from render_tasks import inspect_video, media_tools


def story_interval(part):
    timeline=part.get("timeline")
    if timeline is None:
        return None
    stories=[row for row in timeline["ranges"] if row["kind"]=="story"]
    if len(stories)!=1:
        raise ValueError("An archived part must have exactly one story interval.")
    start, end = (stories[0][key] for key in ("start_frame","end_frame"))
    fps=Fraction(timeline["fps"])
    if not (isinstance(start,int) and isinstance(end,int) and 0<=start<end<=timeline["frames"] and fps>0):
        raise ValueError("The archived part contains invalid story frames.")
    return start,end,fps


def execution_timeout(deadline, limit=None):
    remaining = deadline-time.time()
    if remaining <= 0:
        raise TimeoutError("The compilation reached the worker time limit.")
    if limit is not None:
        return min(limit, remaining)
    return None if remaining==float('inf') else remaining


def encode(command, stage, deadline):
    result = subprocess.run(command,capture_output=True,timeout=execution_timeout(deadline))
    if result.returncode==0:
        return
    details = result.stderr.decode(errors='replace').lower()
    reasons = {'no space left':'runner disk full','non-monoton':'invalid video timestamps',
               'cannot allocate memory':'runner memory exhausted','invalid data':'invalid video data'}
    reason = next((label for needle,label in reasons.items() if needle in details),'encoder error')
    print(f'Compilation failed during {stage} ({reason}).',flush=True)
    raise MediaBlocked(f'Compilation failed during {stage} ({reason}).')


def normalize(ffmpeg, source, target, part, deadline=float('inf')):
    interval=story_interval(part)
    video="scale=1920:1080:force_original_aspect_ratio=decrease:flags=lanczos,pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,setpts=N/(30*TB)"
    audio="aresample=48000,asetpts=N/SR/TB"
    if interval:
        start,end,fps=interval
        video=f"trim=start_frame={start}:end_frame={end},setpts=PTS-STARTPTS,"+video
        duration=float((end-start)/fps)
        audio=f"atrim=start={float(start/fps):.9f}:end={float(end/fps):.9f},asetpts=PTS-STARTPTS,{audio},apad,atrim=duration={duration:.9f}"
    encode([ffmpeg,"-v","error","-xerror","-y","-i",str(source),"-map","0:v:0","-map","0:a:0",
                    "-vf",video,"-af",audio,"-c:v","libx264","-preset","veryfast","-crf","17",
                    "-pix_fmt","yuv420p","-bf","0","-video_track_timescale","90000",
                    "-c:a","pcm_s16le","-ac","1",str(target)],
           'part preparation',deadline)


def compile_collection(collection, output, connections, scratch=None, *, deadline=float('inf')):
    parts=collection["parts"]
    if not parts or [part["part"] for part in parts]!=list(range(1,len(parts)+1)):
        raise ValueError("The compilation requires consecutive parts starting at Part 1.")
    if output.exists():
        raise ValueError("Choose a new filename for the compilation.")
    scratch = scratch or output.parent
    original_bytes = sum(part["bytes"] for part in parts)
    final_estimate = 1.1 * original_bytes + 512 * 1024**2
    scratch_estimate = 1.3 * original_bytes + 512 * 1024**2
    if scratch.stat().st_dev == output.parent.stat().st_dev:
        estimate = final_estimate + scratch_estimate
        if shutil.disk_usage(output.parent).free < estimate:
            raise ValueError(f"Choose a drive with {estimate/1024**3:.1f} GiB free or set --scratch to a second drive.")
    elif (shutil.disk_usage(scratch).free < scratch_estimate
          or shutil.disk_usage(output.parent).free < final_estimate):
        raise ValueError(f"Allow {scratch_estimate/1024**3:.1f} GiB on the scratch drive and "
                         f"{final_estimate/1024**3:.1f} GiB on the output drive.")
    ffmpeg,ffprobe=media_tools()
    with TemporaryDirectory(prefix="studio-compilation-",dir=scratch) as temp, \
         TemporaryDirectory(prefix="studio-output-",dir=output.parent) as destination:
        folder=Path(temp)
        normalized=[]
        for part in parts:
            print(f"Preparing Part {part['part']} of {len(parts)}.",flush=True)
            name=part["object"]
            if not name.startswith("finished/") or any(component in ("..",".","") for component in name.split("/")):
                raise ValueError("Unknown archived video address.")
            drive=Drive(connections[str(part["drive_slot"])],"manga-studio-vnext")
            source=folder/"source.mp4"
            drive.run("copyto",drive.root+name,str(source),timeout=execution_timeout(deadline,1800))
            if checksum(source)!=part["sha256"]:
                raise ValueError("Archived input did not match its original SHA-256.")
            # MOV preserves exact video ticks and PCM sample timestamps. Matroska's
            # millisecond timestamps can overlap at a stream-copy concat boundary.
            target=folder/f"part-{part['part']:03}.mov"
            normalize(ffmpeg,source,target,part,deadline)
            normalized.append(target)
            source.unlink()
        listing=folder/"ordered.txt"
        entries=[]
        for part,path in zip(parts,normalized):
            interval=story_interval(part)
            duration=float((interval[1]-interval[0])/interval[2]) if interval else inspect_video(path,ffprobe)['duration']
            entries.append(f"file '{path.name}'\nduration {duration:.9f}\n")
        listing.write_text(''.join(entries),encoding="ascii")
        final=Path(destination)/"compilation.mp4"
        encode([ffmpeg,"-v","error","-xerror","-y","-f","concat","-safe","1","-i",str(listing),
                        "-c:v","copy","-c:a","aac","-b:a","160k","-movflags","+faststart",str(final)],
               'final join',deadline)
        verified=inspect_video(final,ffprobe)
        if verified["width"]!=1920 or verified["height"]!=1080 or verified["duration"]<=0:
            raise ValueError("The compilation did not verify at 1080p.")
        intervals=[story_interval(part) for part in parts]
        if all(interval and interval[2]==30 for interval in intervals):
            expected=sum(end-start for start,end,_ in intervals)
            actual=subprocess.check_output([ffprobe,"-v","error","-select_streams","v:0",
                "-show_entries","stream=nb_frames","-of","csv=p=0",str(final)],
                timeout=execution_timeout(deadline,60),text=True).strip()
            if not actual.isdecimal() or int(actual)!=expected:
                raise MediaBlocked("The full compilation frame count differs from the verified story ranges.")
        final.rename(output)


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("manifest",type=Path)
    cli.add_argument("output",type=Path)
    cli.add_argument("--scratch",type=Path,help="Store temporary clips on a separate drive")
    args=cli.parse_args()
    profiles=json.loads((PRIVATE/"connections.json").read_text(encoding="utf-8-sig"))["drives"]
    compile_collection(json.loads(args.manifest.read_text(encoding="utf-8-sig")),args.output.resolve(),profiles,
                       args.scratch.resolve() if args.scratch else None)
