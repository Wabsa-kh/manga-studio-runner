"""Tiled CUDA inference for the official Real-ESRGAN AnimeVideo v3 4× weights."""
import hashlib
from pathlib import Path


ANIME_UPSCALE = "animevideo-v3-4x"
WEIGHTS_URL = "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesr-animevideov3.pth"
WEIGHTS_SHA256 = "b8a8376811077954d82ca3fcf476f1ac3da3e8a68a4f4d71363008000a18b75d"


def monochrome(pixels):
    import numpy as np

    sample = pixels[::4, ::4]
    return np.count_nonzero(np.ptp(sample, axis=2)>10) <= 0.0025*sample.shape[0]*sample.shape[1]


def load_model(path, device):
    import torch
    from torch import nn
    from torch.nn import functional as F

    if hashlib.sha256(path.read_bytes()).hexdigest()!=WEIGHTS_SHA256:
        raise ValueError("AnimeVideo v3 weights checksum mismatch.")

    class AnimeVideoV3(nn.Module):
        def __init__(self):
            super().__init__()
            layers = [nn.Conv2d(3, 64, 3, padding=1), nn.PReLU(64)]
            for _ in range(16):
                layers.extend((nn.Conv2d(64, 64, 3, padding=1), nn.PReLU(64)))
            layers.append(nn.Conv2d(64, 48, 3, padding=1))
            self.body = nn.Sequential(*layers)

        def forward(self, pixels):
            residual = F.pixel_shuffle(self.body(pixels), 4)
            return residual+F.interpolate(pixels, scale_factor=4, mode="nearest")

    model = AnimeVideoV3()
    weights = torch.load(path, map_location="cpu", weights_only=True)
    model.load_state_dict(weights.get("params_ema") or weights["params"], strict=True)
    return model.to(device).eval()


def tiled_upscale(pixels, model, device, tile=320):
    import numpy as np
    import torch

    height, width = pixels.shape[:2]
    result = np.empty((height*4, width*4, 3), dtype=np.uint8)
    padding = 24  # More than the convolution stack's input-pixel radius.
    with torch.inference_mode():
        for y in range(0, height, tile):
            for x in range(0, width, tile):
                right, bottom = min(x+tile,width), min(y+tile,height)
                left_pad, top_pad = max(0,x-padding), max(0,y-padding)
                patch = pixels[top_pad:min(bottom+padding,height), left_pad:min(right+padding,width)]
                tensor = torch.from_numpy(patch.copy()).to(device=device,dtype=torch.float32).permute(2,0,1)[None]/255
                expanded = model(tensor)[0]
                x0,y0 = (x-left_pad)*4,(y-top_pad)*4
                central = expanded[:,y0:y0+(bottom-y)*4,x0:x0+(right-x)*4]
                result[y*4:bottom*4,x*4:right*4] = central.clamp(0,1).mul(255).round().byte().permute(1,2,0).cpu().numpy()
    return result


def run_animevideo(source, output, work):
    import numpy as np
    from PIL import Image
    import requests
    import torch

    if not torch.cuda.is_available():
        raise RuntimeError("AnimeVideo v3 requires a Colab GPU.")
    path = Path(work)/"realesr-animevideov3.pth"
    if not path.exists():
        with requests.get(WEIGHTS_URL, timeout=(15,60)) as response:
            response.raise_for_status()
            path.write_bytes(response.content)
    model = load_model(path, "cuda")
    flags = {}
    for page in sorted(Path(source).glob("*.png")):
        with Image.open(page) as original:
            rgb = np.asarray(original.convert("RGB"))
        pixels = tiled_upscale(rgb, model, "cuda")
        flags[page.name] = bool(monochrome(rgb))
        Image.fromarray(pixels).save(Path(output)/page.name, compress_level=2)
    return flags
