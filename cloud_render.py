"""Use T4 encoding only when a sample from the actual camera plan passes QA."""
import math
import os
import re
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory


NVENC = ["-c:v", "h264_nvenc", "-preset", "p6", "-tune", "hq", "-rc", "vbr",
         "-cq", "10", "-b:v", "0", "-profile:v", "high"]


def nvenc_command(command):
    """Swap only the codec options of the raw frame encoder."""
    codec = command.index("-c:v")
    picture = command.index("-pix_fmt", codec)
    return [*command[:codec], *NVENC, *command[picture:picture+2], command[-1]]


def sample_frames(frame_count):
    # A short sequence at each position captures inter-frame compression, including movement.
    starts = [int(frame_count * fraction) for fraction in (0.2, 0.5, 0.8)]
    return sorted({frame for start in starts for frame in range(start, min(start+12, frame_count))})


def reference_scores(input_args, encoded):
    process = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", *input_args,
                              "-i", str(encoded), "-lavfi", "[0:v]format=yuv420p[ref];[1:v][ref]ssim=stats_file=-",
                              "-an", "-f", "null", "-"], check=True, capture_output=True, text=True, timeout=75)
    return [(float(luma), float(all_channels)) for luma, all_channels in
            re.findall(r"\bY:([\d.]+).*?\bAll:([\d.]+)", process.stdout)]


def retains_quality(baseline, accelerated, expected_frames):
    return len(baseline)==len(accelerated)==expected_frames and expected_frames>0 and all(
        min(new)>=min(old) and sum(new)>=sum(old)
        for old, new in zip(zip(*baseline), zip(*accelerated))
    )


def test_encoder(renderer, data, directory):
    config = data["config"]
    fps = config["fps"]
    sample = sample_frames(math.ceil(data["duration"]*fps))
    frames = renderer.Frames(data)
    raw = directory / "sample.rgb"
    with raw.open("wb") as handle:
        for frame in sample:
            handle.write(frames.frame(frame/fps).tobytes())
    input_args = ["-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{config['width']}x{config['height']}",
                  "-r", str(fps), "-i", str(raw)]
    common = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *input_args, "-an"]
    cpu, gpu = (directory / name for name in ("cpu.mp4", "gpu.mp4"))
    baseline = [*common, "-c:v", "libx264", "-preset", "veryfast", "-crf", str(config["crf"]),
                "-pix_fmt", "yuv420p", "-threads", "4", str(cpu)]
    timings = {}
    for name, command in (("gpu", nvenc_command([*baseline[:-1], str(gpu)])), ("cpu", baseline)):
        start = time.monotonic()
        subprocess.run(command, check=True, capture_output=True, timeout=75)
        timings[name] = round(time.monotonic()-start, 3)
    cpu_scores, gpu_scores = (reference_scores(input_args, video) for video in (cpu, gpu))
    passed = retains_quality(cpu_scores, gpu_scores, len(sample))
    print(f"T4 encoder check ({len(sample)} frames): {timings}, quality {'passed' if passed else 'failed'}.", flush=True)
    return {"passed": passed, "frames": len(sample), "encode_seconds": timings}


class NvencSubprocess:
    """Adapt the pinned renderer's frame pipe without changing its camera or other FFmpeg calls."""

    def __getattr__(self, name):
        return getattr(subprocess, name)

    def Popen(self, command, **kwargs):
        if command[0]=="ffmpeg" and "rawvideo" in command and "libx264" in command:
            command = nvenc_command(command)
        return subprocess.Popen(command, **kwargs)


def render(data, audio, target):
    from bisect import bisect_right
    import math

    from manga_bot import render_v11
    from cloud_panel_direction import motion_pose
    import numpy as np

    base_frames = render_v11.Frames

    class DirectedFrames(base_frames):
        def __init__(self, plan):
            super().__init__(plan)
            self.shot_starts = [shot['start'] for shot in plan['shots']]
            self.page_direction = plan.get('version') == 'page-direction-v5'
            self.scene_camera = plan.get('version') == 'vnext-scene-camera-4'
            self.held_frames = {}

        def image(self, shot, elapsed):
            if not self.page_direction and not self.scene_camera:
                return super().image(shot, elapsed)
            pose = shot['initial']
            yaw = 0
            move = next(iter(shot['moves']),None)
            hold = not move or elapsed <= move['at']
            if self.scene_camera:
                pose = render_v11.sample(shot,elapsed,self.cfg,drift=False)
                move = next((m for m in shot['moves'] if m['at']<elapsed<m['at']+m['duration']),None)
                hold = move is None
                if move and move.get('role')=='panel_transfer':
                    phase=(elapsed-move['at'])/move['duration']
                    direction=1 if move['to']['x']>=move['from']['x'] else -1
                    yaw=direction*self.cfg['yaw_degrees']*math.sin(math.pi*phase)**2
            if hold:
                key = (shot['source_path'],*pose.values())
                if key in self.held_frames:
                    return self.held_frames[key]
            elif not self.scene_camera:
                phase = min(1,(elapsed-move['at'])/move['duration'])
                pose = motion_pose(move,phase)
                yaw = move['yaw'] * math.sin(math.pi*phase)**2
            source, paper = self.source(shot)
            width, height = self.cfg['width'], self.cfg['height']
            projection = render_v11.matrix((source.shape[1],source.shape[0]),pose,width,height,yaw)
            frame = self.cv.warpPerspective(source,projection,(width,height),flags=self.cv.INTER_CUBIC,
                borderMode=self.cv.BORDER_CONSTANT,borderValue=tuple(int(value) for value in paper))
            if hold:
                self.held_frames[key] = frame
                if len(self.held_frames)>2:
                    del self.held_frames[next(iter(self.held_frames))]
            return frame

        def page_frame(self, shot, following, moment):
            front = self.image(shot, moment-shot['start'])
            mode = shot['transition']
            span = min(1.20 if mode=='page_slide_up' else .82, shot['duration']*.65)
            remaining = shot['end']-moment
            if following is None or mode=='cut' or remaining>=span:
                return front
            back = self.image(following, 0)
            phase = min(1,max(0,1-remaining/span))
            progress = phase*phase*(3-2*phase)
            if mode=='dissolve_short':
                return self.cv.addWeighted(front,1-progress,back,progress,0)
            height, width = front.shape[:2]
            if mode=='page_slide_up':
                offset = round(height*progress)
                return np.concatenate((front[offset:],back[:offset]),axis=0)
            # A right-to-left paper edge follows the direction of reading.
            edge = width+11-(width+22)*progress
            mask = np.clip((np.arange(width)-edge)/22+.5,0,1)[None,:,None].astype(np.float32)
            return (front*(1-mask)+back*mask).astype(np.uint8)

        def frame(self, moment):
            shots = self.data['shots']
            index = max(0,bisect_right(self.shot_starts,moment)-1)
            shot = shots[index]
            if self.page_direction:
                following = shots[index+1] if index+1<len(shots) else None
                frame = self.page_frame(shot, following, moment)
                active = {shot['source_path'], following['source_path'] if following else shot['source_path']}
                self.cache = {path:value for path,value in self.cache.items() if path in active}
                return frame
            mode = shot['transition']
            span = min(self.cfg['transition_seconds'],shot['duration']/5)
            remaining = shot['end']-moment
            if mode not in ('cut','paper_dip','paper_wipe_down') or not 0<=remaining<span or index+1>=len(shots):
                return super().frame(moment)
            front = self.image(shot,moment-shot['start'])
            if mode=='cut':
                self.cache = {path: value for path,value in self.cache.items() if path==shot['source_path']}
                return front
            following = shots[index+1]
            back = self.image(following,0)
            progress = render_v11.ease(1-remaining/span)
            if mode=='paper_dip':
                _, paper = self.source(following)
                fill = np.empty_like(front)
                fill[:]=paper
                if progress<0.5:
                    return self.cv.addWeighted(front,1-progress*2,fill,progress*2,0)
                return self.cv.addWeighted(fill,2-progress*2,back,progress*2-1,0)
            height = self.cfg['height']
            edge = progress*(height+56)-28
            mask = np.clip((edge-np.arange(height)+28)/56,0,1)[:,None,None].astype(np.float32)
            return (front*(1-mask)+back*mask).astype(np.uint8)

    render_v11.Frames = DirectedFrames
    try:
        return render_with_hardware(data,audio,target,render_v11)
    finally:
        render_v11.Frames = base_frames


def render_with_hardware(data, audio, target, render_v11):
    from manga_bot.core import Attention

    encoder_check = {}
    camera_check = {}
    camera = None
    if os.environ.get("STUDIO_RENDER_GPU")=="T4":
        from cloud_camera_cuda import verify_camera

        try:
            camera, camera_check = verify_camera(render_v11, data)
        except Exception as error:
            camera_check = {"passed": False, "reason": f"CUDA setup or frame check failed ({type(error).__name__})"}
        try:
            with TemporaryDirectory(prefix="encoder-check-", dir=Path(target).parent) as temp:
                encoder_check = test_encoder(render_v11, data, Path(temp))
        except (OSError, subprocess.SubprocessError):
            encoder_check = {"passed": False, "failure": "T4 encoder check could not complete"}
            print("T4 hardware encoder failed its startup check. Using libx264.", flush=True)
        nvenc = encoder_check["passed"]
        if nvenc or camera is not None:
            cpu_process, cpu_frames = render_v11.subprocess, render_v11.Frames

            class AcceleratedFrames(cpu_frames):
                def __init__(self, plan):
                    super().__init__(plan)
                    self.cv = camera

            try:
                if camera is not None:
                    render_v11.Frames = AcceleratedFrames
                if nvenc:
                    render_v11.subprocess = NvencSubprocess()
                result = render_v11.render(data, audio, target)
                return {**result, "encoder": "h264_nvenc" if nvenc else "libx264",
                        "encoder_check": encoder_check, "camera_backend": "cuda" if camera is not None else "cpu",
                        "camera_check": camera_check}
            except (RuntimeError, OSError, Attention, subprocess.SubprocessError):
                if nvenc:
                    encoder_check["failure"] = "T4 render did not complete verification"
                if camera is not None:
                    camera_check["failure"] = "CUDA render did not complete verification"
                print("Accelerated render did not complete verification. Retrying on CPU.", flush=True)
            finally:
                render_v11.subprocess, render_v11.Frames = cpu_process, cpu_frames
    return {**render_v11.render(data, audio, target), "encoder": "libx264", "encoder_check": encoder_check,
            "camera_backend": "cpu", "camera_check": camera_check}
