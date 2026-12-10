"""Independent GPU smoke test using synthetic art, no production data."""
import subprocess
import time
from pathlib import Path
from PIL import Image, ImageDraw
import torch
import sys

sys.path.insert(0, '/content')
from animevideo_upscale import run_animevideo

assert torch.cuda.is_available(), 'CUDA unavailable'
print('GPU:', torch.cuda.get_device_name(0), flush=True)
root = Path('/content/studio-smoke')
source, output = root/'source', root/'output'
source.mkdir(parents=True, exist_ok=True)
output.mkdir(exist_ok=True)
image = Image.new('RGB', (128,192), 'white')
draw = ImageDraw.Draw(image)
for y in range(0,192,4):
    for x in range(0,128,4):
        draw.point((x,y), fill='black')
draw.ellipse((25,35,100,150), outline='black', width=3)
image.save(source/'001.png')
start = time.monotonic()
run_animevideo(source, output, root)
assert Image.open(output/'001.png').size == (512,768)
print('Upscale verified:', round(time.monotonic()-start,2), 'seconds', flush=True)
subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-y','-loop','1','-i',str(output/'001.png'),'-vf','scale=1920:1080','-t','2','-r','30','-c:v','h264_nvenc','-pix_fmt','yuv420p',str(root/'test.mp4')],check=True)
subprocess.run(['ffprobe','-v','error','-select_streams','v:0','-show_entries','stream=width,height,r_frame_rate','-of','json',str(root/'test.mp4')],check=True)
print('GPU smoke test passed', flush=True)
