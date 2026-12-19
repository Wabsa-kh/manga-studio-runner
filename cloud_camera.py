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


def polish_camera(camera, pages, beats=(), *, scene_level=False):
    """Use deliberate transfers and small, continuous moves during long holds."""
    from manga_bot.camera_v11 import pose

    config = camera["config"]
    config.update(drift=0, zoom_drift=0, yaw_degrees=0.18, motion_blur=0)
    camera["version"] = "vnext-story-camera-3"
    intent = {beat['id']:beat.get('intent') for beat in beats}
    shots = camera['shots']
    for number,shot in enumerate(shots):
        targets = shot.get("targets", [])
        moves = []
        current = shot["initial"]
        page = pages[shot["page_id"]]
        prior_frame = None
        for target_number,target in enumerate(targets):
            frame = target["pose"]
            start, stop = target["at"], target["until"]
            distance = math.hypot((frame["x"] - current["x"]) / 1920,
                                  (frame["y"] - current["y"]) / 1080)
            change = frame != prior_frame and (distance > 0.012 or abs(math.log(frame["z"] / current["z"])) > 0.02)
            prior_frame = frame
            arrival = start
            if change:
                travel = min(config['move_seconds'], max(0,stop-start)*0.23, 0.19+distance*0.55)
                move_start=start
                if scene_level:
                    travel=min(config['move_seconds'],max(0,stop-start)*.32,.42+distance*.38)
                    previous_end=moves[-1]['at']+moves[-1]['duration'] if moves else 0
                    move_start=max(previous_end,start-min(.22,travel*.42))
                if travel > 0:
                    moves.append({"at": move_start, "duration": travel, "from": current, "to": frame,
                                  "role": "panel_transfer"})
                    arrival = move_start + travel
                    current = frame
            if scene_level:
                target['settled_at']=arrival
            hold = stop - arrival
            if scene_level and target.get('scan_to') and hold>.8:
                end=target['scan_to']
                moves.append({'at':arrival+.10,'duration':hold-.32,'from':current,'to':end,'role':'scene_scan'})
                current=end
                continue
            if hold < (4.0 if scene_level else 1.8) or (scene_level and not target.get('animate_hold')):
                continue
            # Preserve the subject bounds. The extra margin gives long holds a
            # small forward move without resetting to the start before a cut.
            x, y, width, height = target["subject_box"]
            padding = dict(config, zoom_relax=1.0)
            ceiling = pose((x, y, width, height), (x, y, width, height), page, padding)["z"]
            z = current['z']
            logical_width = 1080 * page['size'][0] / page['size'][1]
            left = 960 + current['x'] + z * logical_width * (x - 0.5)
            top = 540 + current['y'] + z * 1080 * (y - 0.5)
            right = left + z * logical_width * width
            bottom = top + z * 1080 * height
            horizontal = [(left - 30,'x',-1),(1890 - right,'x',1)]
            vertical = [(top - 30,'y',-1),(1050 - bottom,'y',1)]
            fit = min(930/max(1,960-left,right-960),510/max(1,540-top,bottom-540))
            ratio = min(1.044, 1+hold*0.007, ceiling/z, fit)
            if scene_level:
                ratio=min(ratio,1.023)
            if ratio >= 1.009 and (target.get('kind')=='character' or (not scene_level and target_number % 3==0)):
                end = {key: value * ratio for key, value in current.items()}
                role = "ken_burns_push"
            else:
                x_room, _, x_direction = max(horizontal)
                y_room, _, y_direction = max(vertical)
                if max(x_room,y_room)<10:
                    continue
                travel = min(18,hold*4) if scene_level else min(34,hold*6)
                x_move = x_direction*min(max(0,x_room),travel*(0.45 if height>width else 1))
                y_move = y_direction*min(max(0,y_room),travel*(1 if height>width else 0.45))
                if max(abs(x_move),abs(y_move)) < 8:
                    continue
                end = {**current,'x':current['x']+x_move,'y':current['y']+y_move}
                role = 'ken_burns_track'
            moves.append({"at": arrival + 0.12, "duration": hold - (0.38 if scene_level else 0.24),
                          "from": current, "to": end, "role": role})
            current = end
        shot["moves"] = moves
        if number+1<len(shots):
            following = shots[number+1]
            entrance = following.get('cues',[])
            scene_intent = intent.get(entrance[0]['beat_id']) if entrance else None
            if shot['duration']<2.7 or following['duration']<2.0:
                shot['transition']='cut'
            elif scene_intent=='transition' and targets and targets[-1]['subject_box'][3]>0.36:
                shot['transition']='paper_wipe_down'
            elif scene_intent=='transition' and shot['duration']>=5:
                shot['transition']='paper_dip'
            elif scene_intent=='dialogue':
                shot['transition']='cut' if shot['duration']<5 else 'dissolve'
