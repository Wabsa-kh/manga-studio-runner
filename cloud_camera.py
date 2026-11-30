"""Camera motion and antialiasing for scanned page art."""
import math
from pathlib import Path


def projected_page(image, projected_height):
    """Filter once for the widest framing, so texture does not pulse with zoom."""
    import cv2

    height, width = image.shape[:2]
    source_per_pixel = height / max(1, projected_height)
    # A small low-pass is still needed near 1:1, where cubic sampling can
    # animate the apparent shape of dots during fractional-pixel moves.
    sigma = max(0.46, 0.62 * source_per_pixel)
    image = cv2.GaussianBlur(image, (0, 0), sigma, borderType=cv2.BORDER_REPLICATE)
    proxy_height = min(height, max(1, round(projected_height * 1.2)))
    if proxy_height == height:
        return image
    proxy_width = max(1, round(width * proxy_height / height))
    return cv2.resize(image, (proxy_width, proxy_height), interpolation=cv2.INTER_AREA)


def prefilter_pages(camera, folder, *, area_only=False, monochrome_pages=()):
    import cv2
    import numpy as np
    from PIL import Image
    from cloud_media import checksum

    height = camera["config"]["height"]
    scales = {}
    monochrome_paths = set()
    for shot in camera["shots"]:
        poses = [shot["initial"], *(move["to"] for move in shot["moves"])]
        scale = min(pose["z"] for pose in poses)
        path = shot["source_path"]
        scales[path] = min(scales.get(path, math.inf), scale)
        if shot["page_id"] in monochrome_pages:
            monochrome_paths.add(path)

    proxies = {}
    for index, (path, scale) in enumerate(scales.items()):
        with Image.open(path) as original:
            pixels = np.asarray(original.convert("RGB"))
        proxy = Path(folder) / f"render-page-{index:04}.png"
        if area_only:
            original_height, original_width = pixels.shape[:2]
            target_height = min(original_height,max(1,round(height*scale*1.25)))
            if target_height<original_height:
                target_width = max(1,round(original_width*target_height/original_height))
                pixels = cv2.resize(pixels,(target_width,target_height),interpolation=cv2.INTER_AREA)
        else:
            pixels = projected_page(pixels,height*scale)
        image = Image.fromarray(pixels)
        if path in monochrome_paths:
            image = image.convert("L")
        image.save(proxy)
        proxies[path] = str(proxy), checksum(proxy)

    for shot in camera["shots"]:
        shot["source_path"], shot["source_sha256"] = proxies[shot["source_path"]]


def polish_camera(camera, pages):
    """Use deliberate transfers and small, continuous moves during long holds."""
    from manga_bot.camera_v11 import pose

    config = camera["config"]
    config.update(drift=0, zoom_drift=0, yaw_degrees=0)
    camera["version"] = "vnext-paper-camera-2"
    for shot in camera["shots"]:
        targets = shot.get("targets", [])
        moves = []
        current = shot["initial"]
        page = pages[shot["page_id"]]
        prior_frame = None
        for target in targets:
            frame = target["pose"]
            start, stop = target["at"], target["until"]
            distance = math.hypot((frame["x"] - current["x"]) / 1920,
                                  (frame["y"] - current["y"]) / 1080)
            change = frame != prior_frame and (distance > 0.012 or abs(math.log(frame["z"] / current["z"])) > 0.02)
            prior_frame = frame
            arrival = start
            if change:
                travel = min(config["move_seconds"], max(0, stop - start) * 0.27)
                if travel > 0:
                    moves.append({"at": start, "duration": travel, "from": current, "to": frame,
                                  "role": "panel_transfer"})
                    arrival += travel
                    current = frame
            hold = stop - arrival
            if hold < 2.6:
                continue
            # Preserve the subject bounds. The extra margin gives long holds a
            # small forward move without resetting to the start before a cut.
            x, y, width, height = target["subject_box"]
            padding = dict(config, zoom_relax=1.0)
            ceiling = pose((x, y, width, height), (x, y, width, height), page, padding)["z"]
            ratio = min(1.035, ceiling / current["z"])
            if ratio >= 1.006:
                end = {key: value * ratio for key, value in current.items()}
                role = "ken_burns_push"
            else:
                z = current["z"]
                logical_width = 1080 * page["size"][0] / page["size"][1]
                left = 960 + current["x"] + z * logical_width * (x - 0.5)
                top = 540 + current["y"] + z * 1080 * (y - 0.5)
                right = left + z * logical_width * width
                bottom = top + z * 1080 * height
                # Travel one way within a 24px subject guard on the paper canvas.
                room = [(left - 24, "x", -1), (1896 - right, "x", 1),
                        (top - 24, "y", -1), (1056 - bottom, "y", 1)]
                limit, axis, direction = max(room)
                if limit < 10:
                    continue
                end = {**current, axis: current[axis] + direction * min(24, limit)}
                role = "ken_burns_pan"
            moves.append({"at": arrival + 0.12, "duration": hold - 0.24,
                          "from": current, "to": end, "role": role})
            current = end
        shot["moves"] = moves
