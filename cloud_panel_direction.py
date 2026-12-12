"""Direct the existing AI page evidence as ordered, narration-timed panel shots."""
from collections import defaultdict
from functools import lru_cache
import math
from pathlib import Path
import re

from cloud_camera import projected_page
from cloud_media import MediaBlocked, checksum


def rect(box):
    x, y, width, height = map(float, box)
    return max(0, x), max(0, y), min(1, x + width), min(1, y + height)


def area(box):
    return max(0, box[2] - box[0]) * max(0, box[3] - box[1])


def intersection(a, b):
    return area((max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])))


def union(a, b):
    return min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])


def crop_bounds(panel, neighbors, subjects):
    """Keep the panel and its dialogue intact. Return None for ambiguous borders."""
    bounds = rect(panel['region'])
    original_area = area(bounds)
    if original_area < .003:
        return None
    for text in panel.get('texts', []):
        bubble = rect(text['region'])
        expanded = union(bounds, bubble)
        if area(expanded) > 1.18 * original_area:
            return None
        bounds = expanded
    for subject in subjects:
        if all(abs(a-b) < .004 for a,b in zip(subject['panel_box'], panel['region'])):
            expanded = union(bounds, rect(subject['subject_box']))
            if area(expanded) > 1.18 * original_area:
                return None
            bounds = expanded
    for neighbor in neighbors:
        if neighbor['id'] == panel['id']:
            continue
        if intersection(bounds, rect(neighbor['region'])) > .085 * area(bounds):
            return None
        for text in neighbor.get('texts', []):
            if text.get('kind') not in ('speech', 'thought', 'caption', 'narration'):
                continue
            other = rect(text['region'])
            if intersection(bounds, other) > max(.0005, .10 * area(other)):
                return None
    return bounds


def source_panels(readings, beats):
    """Allocate every story panel on narrated pages to one accepted beat."""
    by_page = {r['page_id']: r for r in readings}
    beat_groups = defaultdict(list)
    for beat in beats:
        beat_groups[beat['page_id']].append(beat)
    result = {beat['id']: [] for beat in beats}
    for page_id, ordered_beats in beat_groups.items():
        panels = by_page[page_id]['evidence']['pages'][0]['panels']
        visual = [p for p in panels if p.get('visible_events') or p.get('description') or
                  any(t.get('kind') != 'metadata' for t in p.get('texts', []))]
        if not visual:
            raise MediaBlocked('A narrated page has no usable panel evidence.')
        last = 0
        for panel in visual:
            prefix = panel['id'] + '-'
            cited = [i for i,b in enumerate(ordered_beats) if any(ref.startswith(prefix) for ref in b['source_ids'])]
            if cited:
                last = max(last, cited[0])
            result[ordered_beats[last]['id']].append(panel)
        for beat in ordered_beats:
            if not result[beat['id']]:
                # Reuse a cited panel for dialogue that returns to the same view.
                cited = next((p for p in visual if any(ref.startswith(p['id']+'-') for ref in beat['source_ids'])), visual[-1])
                result[beat['id']].append(cited)
    return by_page, result


def tokens(text):
    words = re.findall(r"[a-z0-9]+", text.lower())
    for i,word in enumerate(words):
        for ending in ('ing','ed'):
            if word.endswith(ending) and len(word)-len(ending)>=4:
                words[i]=word[:-len(ending)]
                break
    return words


def panel_starts(panels, cue, words, fps):
    """Use unique spoken phrases as anchors and estimate the remaining cues."""
    start, end = round(cue['start']*fps), round(cue['end']*fps)
    if end - start < len(panels):
        raise MediaBlocked('Narration cue is too short to present each source panel.')
    spoken = [(token, round(w['start']*fps)) for w in words if cue['start'] <= w['start'] < cue['end']
              for token in tokens(w['word'])]
    phrases = defaultdict(list)
    for pos in range(len(spoken)):
        for length in (2, 3, 4):
            phrase = tuple(t for t,_ in spoken[pos:pos+length])
            if len(phrase)==length and sum(len(t)>=4 for t in phrase)>=2:
                phrases[phrase].append(spoken[pos][1])
    anchors = {}
    for i,panel in enumerate(panels[1:],1):
        text = ' '.join([panel.get('description',''),*panel.get('visible_events',[]),
                         *(t['text'] for t in panel.get('texts',[]) if t.get('kind')!='metadata')])
        terms = tokens(text)
        hits = [(length, matches[0]) for length in (2,3,4) for offset in range(len(terms)-length+1)
                if len(matches := phrases.get(tuple(terms[offset:offset+length]), []))==1]
        if hits:
            longest = max(length for length,_ in hits)
            anchors[i] = min(at for length,at in hits if length==longest)
        # A concrete verb can be more accurate than waiting for the spoken
        # reaction bubble, especially for a prop action followed by dialogue.
        action_words = {'press','widen','strike','scream','swing','smash','kneel','leap','slam'}
        action_hits = [at for token,at in spoken if token in action_words and token in terms
                       and sum(value==token for value,_ in spoken)==1]
        if action_hits:
            anchors[i] = min([*action_hits,anchors.get(i,end)])
    minimum = max(1, min(round(.8*fps), (end-start)//len(panels)))
    keys = [(0,start)]
    for i,at in sorted(anchors.items()):
        if keys[-1][1]+minimum*(i-keys[-1][0]) <= at <= end-minimum*(len(panels)-i):
            keys.append((i,at))
    keys.append((len(panels),end))
    starts = []
    for (a,left),(b,right) in zip(keys,keys[1:]):
        weights = [1 + .28*min(5, sum(t.get('kind') in ('speech','thought','caption')
                   for t in p.get('texts',[]))) for p in panels[a:b]]
        extra = right-left-minimum*(b-a)
        cumulative = 0
        for i,weight in enumerate(weights):
            starts.append(left+minimum*i+round(extra*cumulative/sum(weights)))
            cumulative += weight
    measured = {i for i,_ in keys[1:-1]}
    return [(at, next_at, 'spoken phrase' if i in measured else 'beat start' if i==0 else 'paced within beat')
            for i,(at,next_at) in enumerate(zip(starts, starts[1:]+[end]))]


def make_card(source, bounds, folder, number):
    """Build a rectangular opaque plate, with a separate soft shadow in its alpha."""
    import numpy as np
    from PIL import Image, ImageDraw, ImageFilter

    with Image.open(source) as page:
        left, top, right, bottom = bounds
        crop = page.crop((math.floor(left*page.width), math.floor(top*page.height),
                          math.ceil(right*page.width), math.ceil(bottom*page.height))).convert('RGB')
    gray = np.asarray(crop.convert('L'))
    ink = gray < 225
    rows = np.flatnonzero(ink.mean(axis=1)>.012)
    columns = np.flatnonzero(ink.mean(axis=0)>.012)
    if len(rows) and len(columns):
        # Only trim whitespace connected to the outside of the rectangle.
        max_x,max_y=round(crop.width*.08),round(crop.height*.08)
        crop=crop.crop((min(max_x,max(0,columns[0]-2)),min(max_y,max(0,rows[0]-2)),
                        max(crop.width-max_x,min(crop.width,columns[-1]+3)),
                        max(crop.height-max_y,min(crop.height,rows[-1]+3))))
    # Gentle contrast preserves ink tone and the current screentone treatment.
    rgb = np.asarray(crop)
    projected_height = min(870, 1560 * crop.height / crop.width)
    rgb = projected_page(rgb, projected_height)
    if np.mean(np.ptp(rgb, axis=2) > 22) < .025:
        lut = np.clip((np.arange(256)-8) * 255 / 241,0,255).astype('uint8')
        rgb = lut[rgb]
    art = Image.fromarray(rgb)
    border = max(1, round(3 * art.height/projected_height))
    pad = max(border + 4, round(55*art.height/projected_height))
    silhouette = Image.new('L',(art.width+2*pad,art.height+2*pad))
    box = (pad,pad,pad+art.width-1,pad+art.height-1)
    offset = max(2, round(12*art.height/projected_height))
    draw = ImageDraw.Draw(silhouette)
    draw.rectangle((box[0]+offset//2,box[1]+offset,box[2]+offset//2,box[3]+offset),fill=66)
    silhouette = silhouette.filter(ImageFilter.GaussianBlur(max(1, 20*art.height/projected_height)))
    plate = Image.new('RGBA', silhouette.size, (0,0,0,0))
    plate.putalpha(silhouette)
    plate.paste(art,(pad,pad))
    ImageDraw.Draw(plate).rectangle(box, outline=(17,17,17,255), width=border)
    path = folder / f'panel-card-{number:04}.png'
    plate.save(path)
    return str(path), checksum(path), art.size, pad


def page_pose(bounds, size):
    x1,y1,x2,y2=bounds
    paper_width=1080*size[0]/size[1]
    zoom=min(1730/(paper_width*(x2-x1)), 970/(1080*(y2-y1)))
    return {'z':zoom,'x':zoom*paper_width*(.5-(x1+x2)/2),'y':zoom*1080*(.5-(y1+y2)/2)}


def direct_panels(readings, draft, timing, pages, folder, config):
    by_page, assignments = source_panels(readings,draft['beats'])
    cues = {cue['beat_id']:cue for cue in timing['cues']}
    fps=config['fps']; shots=[]; report=[]; assets={}
    for beat in draft['beats']:
        page = pages[beat['page_id']]
        reading = by_page[beat['page_id']]
        panels = assignments[beat['id']]
        timings = panel_starts(panels, cues[beat['id']], timing['words'], fps)
        for panel,(start,end,anchor) in zip(panels,timings):
            bounds=crop_bounds(panel,reading['evidence']['pages'][0]['panels'],reading.get('subjects',[]))
            length=(end-start)/fps
            shot={'page_id':beat['page_id'],'start':start/fps,'end':end/fps,'duration':length,
                  'moves':[],'targets':[],'cues':[],'transition':'cut'}
            if bounds:
                if panel['id'] not in assets:
                    assets[panel['id']]=make_card(page['path'],bounds,folder,len(assets)+1)
                path, digest, size, pad=assets[panel['id']]
                role='reveal' if length<2.8 or any(word in panel.get('description','').lower() for word in ('charging','racing','speeding','clash')) else 'hold'
                if size[0]/size[1]<.44 and length>=2.25:
                    role='track'
                shot.update(source_path=path,source_sha256=digest,card={'size':size,'pad':pad,'role':role})
                previous = shots[-1] if shots else None
                if (previous and 'card' in previous and previous['page_id']==shot['page_id'] and length>=1.45
                        and previous['duration']>=1.15 and 'prior' not in previous['card']
                        and previous['card']['role']!='track' and role!='track'):
                    shot['card']['prior']=len(shots)-1
            else:
                # Ambiguous spillovers retain the original page, with safe framing.
                context=rect(panel['region'])
                for text in panel.get('texts', []):
                    if text.get('kind')!='metadata':
                        context=union(context,rect(text['region']))
                initial=page_pose(context,page['size'])
                end_pose={**initial,'y':initial['y']+min(17,length*4)}
                shot.update(source_path=page['path'],source_sha256=page['sha256'],initial=initial,
                            moves=[{'at':0,'duration':length,'from':initial,'to':end_pose}])
            shots.append(shot)
            report.append({'page':shot['page_id'],'panel':panel['id'],'start_frame':start,'end_frame':end,
                           'beat':beat['id'],'sync':anchor,'layout':'paired' if shot.get('card',{}).get('prior') is not None
                           else 'card' if bounds else 'page fallback'})
    if not shots or shots[0]['start']!=0 or any(a['end']!=b['start'] for a,b in zip(shots,shots[1:])):
        raise MediaBlocked('Panel direction did not cover the narration continuously.')
    required={p['id'] for panels in assignments.values() for p in panels}
    shown={row['panel'] for row in report}
    return {'version':'panel-direction-v1','config':config,'shots':shots,'duration':timing['cues'][-1]['end'],
            'panel_direction':report}, {'in_frame':len(shown),'known':len(required),'cited_and_context':True}


def stamp(canvas, image, x, y, scale):
    """Composite one premultiplied plate inside its actual screen bounds."""
    import cv2
    import numpy as np

    height,width=image.shape[:2]
    origin_x,origin_y=x-width*scale/2,y-height*scale/2
    left=max(0,math.floor(origin_x)); top=max(0,math.floor(origin_y))
    right=min(canvas.shape[1],math.ceil(origin_x+width*scale)); bottom=min(canvas.shape[0],math.ceil(origin_y+height*scale))
    if right<=left or bottom<=top:
        return
    transform=np.array([[scale,0,origin_x-left],[0,scale,origin_y-top]],dtype=np.float32)
    if image.shape[2]==3:
        canvas[top:bottom,left:right]=cv2.warpAffine(image,transform,(right-left,bottom-top),
            flags=cv2.INTER_LINEAR,borderValue=(255,255,255))
        return
    warped=cv2.warpAffine(image,transform,(right-left,bottom-top),flags=cv2.INTER_LINEAR)
    alpha=warped[:,:,3:4].astype(np.uint16)
    region=canvas[top:bottom,left:right]
    region[:]=warped[:,:,:3]+((region.astype(np.uint16)*(255-alpha)+127)//255).astype(np.uint8)


class PanelCompositor:
    def __init__(self, plan):
        self.plan=plan
        self.asset=lru_cache(maxsize=4)(self.load)

    def load(self, path, digest):
        import numpy as np
        from PIL import Image

        if checksum(Path(path))!=digest:
            raise MediaBlocked('The extracted panel changed before rendering.')
        with Image.open(path) as image:
            rgba=np.asarray(image.convert('RGBA')).copy()
        rgba[:,:,:3]=((rgba[:,:,:3].astype(np.uint16)*rgba[:,:,3:4]+127)//255).astype(np.uint8)
        on_white = rgba[:,:,:3] + (255-rgba[:,:,3:4])
        return rgba,on_white

    def frame(self, shot, time):
        import numpy as np

        cfg=self.plan['config']; width,height=cfg['width'],cfg['height']
        canvas=np.full((height,width,3),255,dtype=np.uint8)
        card=shot['card']; elapsed=max(0,time-shot['start']); fraction=min(1,elapsed/shot['duration'])
        entrance=1-(1-min(1,elapsed/.32))**3
        scale_unit=height/1080

        def place(piece, x, y, w, h, change, *, foreground=False):
            cw,ch=piece['card']['size']
            scale=scale_unit*min(w/cw,h/ch)*change
            rgba,on_white=self.asset(piece['source_path'],piece['source_sha256'])
            stamp(canvas,rgba if foreground else on_white,x*width/1920,y*height/1080,scale)

        if 'prior' in card:
            previous=self.plan['shots'][card['prior']]
            previous_w,previous_h=previous['card']['size']
            current_w,current_h=card['size']
            rear_width=min(800,655*previous_w/previous_h)
            front_width=min(965,745*current_w/current_h)
            rear_x=960+(front_width+20)/2
            front_x=960-(rear_width+20)/2
            prior_scale=1.002 if previous['card']['role']=='reveal' else 1.044
            place(previous,978+(rear_x-978)*entrance,528-80*entrance,
                  1560-760*entrance,870-215*entrance,prior_scale+(1-prior_scale)*entrance+.014*fraction)
            place(shot, -540+(540+front_x)*entrance+9*fraction,575+7*fraction,965,745,1+.04*fraction,foreground=True)
        elif card['role']=='track':
            # Scroll a tall rectangular panel through the frame from top to bottom.
            # The cards are opaque and the full panel remains in the asset.
            smooth=fraction*fraction*(3-2*fraction)
            place(shot,960+9*fraction,725-370*smooth,1560,1370,1)
        else:
            drift=1.035-.033*fraction if card['role']=='reveal' else 1+.044*fraction
            place(shot,960+18*fraction,540-12*fraction,1560,870,drift)
        return canvas
