"""Turn ordered AI panel evidence into narration-timed moves over intact pages."""
from collections import defaultdict
import math
import re

from cloud_media import MediaBlocked


def rect(box):
    x, y, width, height = map(float, box)
    return max(0, x), max(0, y), min(1, x + width), min(1, y + height)


def union(a, b):
    return min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])


def panel_bounds(panel, subjects):
    # Protect the panel art and any detected subject extending beyond it.
    bounds = rect(panel['region'])
    subject = panel_subject(panel, subjects)
    return union(bounds, subject) if subject else bounds


def panel_subject(panel, subjects):
    bounds = rect(panel['region'])
    for candidate in subjects:
        if all(abs(a-b) < .004 for a,b in zip(candidate['panel_box'], panel['region'])):
            focus = rect(candidate['subject_box'])
            x,y = (focus[0]+focus[2])/2, (focus[1]+focus[3])/2
            if bounds[0] <= x <= bounds[2] and bounds[1] <= y <= bounds[3]:
                return focus
    return None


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
    compounds = set()
    for pos in range(len(spoken)):
        for length in (2, 3, 4):
            window = spoken[pos:pos+length]
            phrase = tuple(t for t,_ in window)
            compound = length==2 and len(window)==2 and window[0][1]==window[1][1] and sum(map(len,phrase))>=6
            if compound:
                compounds.add(phrase)
            if len(phrase)==length and (compound or sum(len(t)>=4 for t in phrase)>=2):
                phrases[phrase].append(spoken[pos][1])

    def phrase_hits(terms):
        return [(length, matches[0]) for length in (2,3,4) for offset in range(len(terms)-length+1)
                if len(matches := phrases.get(tuple(terms[offset:offset+length]), []))==1]

    anchors = {}
    for i,panel in enumerate(panels[1:],1):
        description = panel.get('description','')
        terms = tokens(' '.join([description,*panel.get('visible_events',[])]))
        hits = phrase_hits(terms)
        if not hits and not panel_context(panel) and re.search(
                r'\b(?:react|thought|think|question|read|speak|look)\w*\b', description.lower()):
            for bubble in panel.get('texts', []):
                if bubble.get('kind') not in ('speech','thought'):
                    continue
                bubble_words = tokens(bubble['text'])
                hits.extend((length,at) for length,at in phrase_hits(bubble_words) if length>=3)
                hits.extend((5,phrases[pair][0]) for pair in zip(bubble_words,bubble_words[1:])
                            if pair in compounds and len(phrases[pair])==1)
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
    minimum = max(1, min(round(.90*fps), (end-start)//len(panels)))
    # A repeated rule, name or reaction in a dense page can be spoken long
    # after the first panel that contains it. Keep tentative phrase matches
    # from forcing the rest of the page into a rapid succession of cuts.
    allowance = max(round(.95*fps), .22*(end-start))
    keys = [(0,start)]
    for i,at in sorted(anchors.items()):
        baseline = start+(end-start)*i/len(panels)
        if (abs(at-baseline) <= allowance and
                keys[-1][1]+minimum*(i-keys[-1][0]) <= at <= end-minimum*(len(panels)-i)):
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


def page_pose(bounds, size, subject=None):
    left, top, right, bottom = bounds
    if right <= left or bottom <= top:
        raise MediaBlocked('A source panel has invalid framing coordinates.')
    paper_width = 1080 * size[0] / size[1]
    zoom = min(1690 / (paper_width * (right-left)), 900 / (1080 * (bottom-top)))
    cx,cy = (left+right)/2, (top+bottom)/2
    if subject:
        for axis, center, target, margin in (
            ('x', cx, (subject[0]+subject[2])/2, (1800/(paper_width*zoom)-(right-left))/2),
            ('y', cy, (subject[1]+subject[3])/2, (1000/(1080*zoom)-(bottom-top))/2),
        ):
            shift = max(-margin, min(margin, (target-center)*.72))
            if axis=='x':
                cx += shift
            else:
                cy += shift
    return {'z':zoom, 'x':zoom*paper_width*(.5-cx), 'y':zoom*1080*(.5-cy)}


def panel_context(panel):
    text = panel.get('description','').lower()
    return bool(re.match(
        r"(?:close.up of hands holding a (?:letter|document)|another section of the document|"
        r"top left corner of the document|continuation of the (?:game rules|document)|"
        r"close.up of a computer screen showing the logo|text on a computer screen)", text))


def group_panels(shots, report):
    """Hold compatible panels together, so a spoken paragraph can share one view."""
    groups = []
    for i,shot in enumerate(shots):
        group = groups[-1] if groups else []
        if group and report[group[0]]['beat']==report[i]['beat']:
            first = shots[group[0]]
            previous = shots[group[-1]]
            _,row_top,_,row_bottom = previous['focus_bounds']
            _,y,_,end = shot['focus_bounds']
            overlap = min(row_bottom,end)-max(row_top,y)
            row = overlap >= .68*min(row_bottom-row_top,end-y)
            tight_timing = first['duration']<=2.8 and shot['duration']<=2.8
            shared = union(first['focus_bounds'],shot['focus_bounds'])
            context = first['context'] and shot['context'] and shared[3]-shared[1]<=.52
            compact = (not first['context'] and not shot['context'] and row and tight_timing
                       and shared[3]-shared[1]<=.44 and len(group)<3
                       and not first['action'] and not shot['action'])
            if context or compact:
                group.append(i)
                continue
        groups.append([i])
    for group in groups:
        bounds = shots[group[0]]['focus_bounds']
        subject = None
        for i in group:
            shot = shots[i]
            bounds = union(bounds,shot['focus_bounds'])
            if shot['subject']:
                subject = union(subject,shot['subject']) if subject else shot['subject']
        for i in group:
            shot = shots[i]
            shot['initial'] = page_pose(bounds,shot['page_size'],subject)
            if len(group)>1:
                report[i]['layout'] = 'shared page view'
            report[i]['subject'] = bool(subject)


def page_change(previous, current):
    # A new event gets a clean reveal. Time changes get a brief dissolve.
    lead = ' '.join(tokens(current['spoken'])[:16])
    if re.search(r'^(?:later|the next morning|the next day|that evening|hours later)\b', lead):
        return 'dissolve_short'
    if re.search(r'\b(?:press|flash|burst|suddenly|sped|speed|racing|chase|lung|smash|clash|attack|grab)\w*\b', lead):
        return 'cut'
    if (previous['focus_bounds'][1] >= .48 and current['focus_bounds'][3] <= .57
            and abs(math.log(current['initial']['z']/previous['initial']['z']))<.45):
        return 'page_slide_up'
    return 'paper_wipe_left'


def camera_coordinates(pose):
    zoom = pose['z']
    return pose['x']/zoom, pose['y']/zoom, math.log(zoom)


def camera_pose(coordinates):
    x,y,log_zoom = coordinates
    zoom = math.exp(log_zoom)
    return {'z':zoom,'x':zoom*x,'y':zoom*y}


def movement_distance(first, last):
    x,y,zoom = camera_coordinates(first)
    end_x,end_y,end_zoom = camera_coordinates(last)
    scale = math.sqrt(first['z']*last['z'])
    return (x-end_x)*scale/1920, (y-end_y)*scale/1080, abs(end_zoom-zoom)


def motion_limits(shot, following):
    dx,dy,zoom = movement_distance(shot['initial'],following['initial'])
    distance = math.hypot(dx,dy)
    # Cubic easing peaks at 1.5 times the average travel speed.
    needed = max(1.5*distance/1.65,1.5*zoom/1.22)
    available = min(2.6,.82*shot['duration'],max(.20,shot['duration']-.36))
    return needed,available


def share_fast_transfers(shots, report):
    """Widen a rapid transfer to show both nearby panels through one view."""
    for i,(first,last) in enumerate(zip(shots,shots[1:])):
        if first['page_id']!=last['page_id'] or first['initial']==last['initial']:
            continue
        needed,available = motion_limits(first,last)
        if needed<=available:
            continue
        start,end = i,i+2
        while start and shots[start-1]['page_id']==first['page_id'] and shots[start-1]['initial']==first['initial']:
            start -= 1
        while end<len(shots) and shots[end]['page_id']==last['page_id'] and shots[end]['initial']==last['initial']:
            end += 1
        bounds = shots[start]['focus_bounds']
        for piece in shots[start+1:end]:
            bounds = union(bounds,piece['focus_bounds'])
        if bounds[3]-bounds[1]>.76:
            continue
        pose = page_pose(bounds,first['page_size'])
        if pose['z'] < .72*min(first['initial']['z'],last['initial']['z']):
            continue
        for j in range(start,end):
            shots[j]['initial'] = pose
            report[j]['layout'] = 'shared page view'


def through_panels(shots, report):
    """Keep a steady scale across secondary panels on the same camera path."""
    passing = set()
    targets = [camera_coordinates(shot['initial']) for shot in shots]
    for i in range(1,len(shots)-1):
        previous,shot,following = shots[i-1:i+2]
        row = report[i]
        if (previous['page_id']!=shot['page_id'] or following['page_id']!=shot['page_id'] or
                row['layout']!='intact page' or shot['action'] or row['sync']=='spoken phrase'):
            continue
        left,center,right = targets[i-1:i+2]
        entry = (center[0]-left[0],center[1]-left[1])
        exit = (right[0]-center[0],right[1]-center[1])
        lengths = math.hypot(*entry)*math.hypot(*exit)
        if not lengths or sum(a*b for a,b in zip(entry,exit)) < .52*lengths:
            continue
        # Widen a passing panel to the approach or exit scale. This adds
        # screen time on both sides of its center even without a stop.
        zoom = min(center[2]-.07,max(left[2],right[2]))
        shot['initial'] = camera_pose((center[0],center[1],zoom))
        passing.add(i)
        row['layout'] = 'passing panel'
    return passing


def motion_pose(move, phase):
    """Sample a monotone cubic path with a shared velocity at passing panels."""
    u = min(1,max(0,phase))
    first = camera_coordinates(move['from'])
    last = camera_coordinates(move['to'])
    entry = move.get('entry_velocity',(0,0,0))
    exit = move.get('exit_velocity',(0,0,0))
    blend = u*u*(3-2*u)
    coordinates = tuple(
        a+(b-a)*blend+move['duration']*(s*u*(1-u)**2-e*u*u*(1-u))
        for a,b,s,e in zip(first,last,entry,exit)
    )
    return camera_pose(coordinates)


def connect_shots(shots, report):
    passing = through_panels(shots,report)
    for i, (outgoing, incoming) in enumerate(zip(shots, shots[1:])):
        if outgoing['page_id'] != incoming['page_id']:
            transition = page_change(outgoing, incoming)
            outgoing['transition'] = transition
            report[i+1]['entry'] = transition
            continue
        first, last = outgoing['initial'], incoming['initial']
        if first == last:
            report[i+1]['entry'] = 'hold'
            continue
        dx,dy,zoom_change = movement_distance(first,last)
        desired = .64 + 1.15*math.hypot(dx,dy) + .60*zoom_change
        needed,available = motion_limits(outgoing,incoming)
        limit = outgoing['duration'] if i in passing else available
        if needed>limit:
            report[i+1]['entry'] = 'cut'
            continue
        travel = limit if i in passing else min(max(needed,desired),limit)
        tilt = 0 if i in passing or i+1 in passing else max(-.7,min(.7,dx+.35*abs(dy)))
        outgoing['moves'].append({'at':outgoing['duration']-travel, 'duration':travel,
                                  'from':first, 'to':last, 'yaw':tilt})
        report[i+1]['entry'] = 'glide'
    for i in passing:
        arriving,departing = shots[i-1]['moves'],shots[i]['moves']
        if not arriving or not departing:
            report[i]['layout'] = 'intact page'
            continue
        incoming,outgoing = arriving[0],departing[0]
        a,b,c = (camera_coordinates(shots[j]['initial']) for j in (i-1,i,i+1))
        velocity = []
        for previous,current,following in zip(a,b,c):
            before = (current-previous)/incoming['duration']
            after = (following-current)/outgoing['duration']
            # The smaller slope keeps the cubic in bounds and avoids a
            # sudden acceleration when the distances on either side differ.
            velocity.append(math.copysign(min(abs(before),abs(after)),before) if before*after>0 else 0)
        incoming['exit_velocity'] = outgoing['entry_velocity'] = velocity
        report[i]['entry'] = 'pass'


def scene_camera(camera, pages, beats):
    """Keep the earlier page-based camera while retaining every timed panel."""
    from manga_bot.camera_v11 import pose, sample
    from cloud_camera import polish_camera

    panels, report = camera['shots'], camera['panel_direction']
    config = camera['config']
    config.update(move_seconds=.82, yaw_degrees=.15, drift=0, zoom_drift=0,
                  transition_seconds=.34, motion_blur=0)
    shots = []
    groups = []
    for i,panel in enumerate(panels):
        if groups and panels[groups[-1][-1]]['page_id']==panel['page_id']:
            group = groups[-1]
            prior = panels[group[-1]]
            shared = panel['focus_bounds']
            for j in group:
                shared = union(shared,panels[j]['focus_bounds'])
            a,b = prior['focus_bounds'],panel['focus_bounds']
            overlap = min(a[3],b[3])-max(a[1],b[1])
            same_row = overlap >= .55*min(a[3]-a[1],b[3]-b[1])
            brief = min(prior['duration'],panel['duration'])<1.35
            very_brief = min(prior['duration'],panel['duration'])<.70
            same_beat = report[group[-1]]['beat']==report[i]['beat']
            # A row can be read in one frame. Avoid splitting a short reaction
            # or a small contextual panel into a separate zoom.
            if (len(group)<4 and (same_row or brief or (same_beat and prior['context'] and panel['context']))
                    and shared[3]-shared[1]<=(.82 if very_brief else .58)):
                group.append(i)
                continue
        groups.append([i])

    for group in groups:
        first,last = panels[group[0]],panels[group[-1]]
        page = pages[first['page_id']]
        bounds = first['focus_bounds']
        subject = None
        for i in group:
            bounds = union(bounds,panels[i]['focus_bounds'])
            if panels[i]['subject']:
                subject = union(subject,panels[i]['subject']) if subject else panels[i]['subject']
        x,y,r,b = bounds
        box = (x,y,r-x,b-y)
        frame = pose(box,box,page,config)
        if subject:
            # The old page-width framing sets the scale. Move the center toward
            # the verified characters only as far as the full art still fits.
            z=frame['z'];pw=1080*page['size'][0]/page['size'][1]
            cx=.5-frame['x']/(z*pw);cy=.5-frame['y']/(z*1080)
            hx=930/(z*pw);hy=510/(z*1080)
            sx,sy=(subject[0]+subject[2])/2,(subject[1]+subject[3])/2
            if r-hx<=x+hx:
                cx=max(r-hx,min(x+hx,.7*cx+.3*sx))
            if b-hy<=y+hy:
                cy=max(b-hy,min(y+hy,.7*cy+.3*sy))
            frame={'z':z,'x':z*pw*(.5-cx),'y':z*1080*(.5-cy)}
        scan_to=None
        if len(group)==1 and b-y>.78 and r-x<.60 and last['end']-first['start']>=2.2:
            # A tall, narrow panel is easier to read with a restrained vertical
            # scan than with the entire page reduced to a small thumbnail.
            pw=1080*page['size'][0]/page['size'][1]
            z=min(1.30,1830/(pw*(r-x)*1.08))
            if z>frame['z']*1.16:
                cx=(x+r)/2;half=.5/z
                frame={'z':z,'x':z*pw*(.5-cx),'y':z*1080*(.5-(y+half-.025))}
                scan_to={**frame,'y':z*1080*(.5-(b-half+.025))}
                report[group[0]]['coverage_type']='vertical scan'
        if not shots or shots[-1]['page_id']!=first['page_id']:
            shots.append({'page_id':first['page_id'],'start':first['start'],'end':last['end'],
                          'initial':frame,'moves':[],'targets':[],'cues':[],
                          'transition':config['transitions'][len(shots)%len(config['transitions'])],
                          'source_path':first['source_path'],'source_sha256':first['source_sha256']})
        shot=shots[-1]
        shot['end']=last['end']
        target={'pose':frame,'subject_box':box,'kind':'character' if subject else 'panel',
                'at':first['start']-shot['start'],'until':last['end']-shot['start'],
                'settled_at':first['start']-shot['start'],'panel_ids':[report[i]['panel'] for i in group],
                'animate_hold':bool(subject) and any(not panels[i]['context'] for i in group)}
        if scan_to:target['scan_to']=scan_to
        shot['targets'].append(target)
        shot['cues'].append({'beat_id':report[group[0]]['beat'],'start':first['start'],'end':last['end']})
        for i in group:
            report[i]['layout']='shared scene' if len(group)>1 else 'page view'
            report[i]['entry']='hold' if i!=group[0] else ('page change' if len(shot['targets'])==1 else 'pan')
    for shot in shots:
        shot['duration']=shot['end']-shot['start']
    camera['shots']=shots
    polish_camera(camera,pages,beats,scene_level=True)
    camera['config']['yaw_degrees']=.15
    camera['version']='vnext-scene-camera-4'
    # Measure actual sampled framing, not just the number of scheduled panels.
    # This provides a coverage receipt even when a fast cue needs a shared view.
    fps=config['fps']
    for panel,row in zip(panels,report):
        shot=next(s for s in shots if s['page_id']==panel['page_id'] and s['start']<=panel['start']<s['end'])
        pw=1080*pages[panel['page_id']]['size'][0]/pages[panel['page_id']]['size'][1]
        x,y,r,b=panel['focus_bounds']
        visible=0
        scan=row.get('coverage_type')=='vertical scan'
        scanned_top,scanned_bottom=1.,0.
        scanned_frames=0
        for frame in range(row['start_frame'],row['end_frame']):
            current=sample(shot,frame/fps-shot['start'],config,drift=False)
            z=current['z'];cx=.5-current['x']/(pw*z);cy=.5-current['y']/(1080*z)
            hx=960/(pw*z);hy=.5/z
            if cx-hx<=x+.002 and cx+hx>=r-.002:
                if cy-hy<=y+.002 and cy+hy>=b-.002:
                    visible+=1
                if scan and cy+hy>y and cy-hy<b:
                    scanned_top=min(scanned_top,cy-hy)
                    scanned_bottom=max(scanned_bottom,cy+hy)
                    scanned_frames+=1
        if scan and scanned_top<=y+.002 and scanned_bottom>=b-.002:
            visible=max(visible,scanned_frames)
        row['visible_frames']=visible
    return camera


def direct_panels(readings, draft, timing, pages, config, *, scene_level=False):
    by_page, assignments = source_panels(readings, draft['beats'])
    cues = {cue['beat_id']:cue for cue in timing['cues']}
    fps = config['fps']
    shots, report = [], []
    for beat in draft['beats']:
        page = pages[beat['page_id']]
        reading = by_page[beat['page_id']]
        panels = assignments[beat['id']]
        timings = panel_starts(panels, cues[beat['id']], timing['words'], fps)
        for panel, (start, end, anchor) in zip(panels, timings):
            bounds = panel_bounds(panel, reading.get('subjects', []))
            description = panel.get('description','').lower()
            shots.append({'page_id':beat['page_id'], 'start':start/fps, 'end':end/fps,
                          'duration':(end-start)/fps, 'moves':[], 'targets':[], 'cues':[],
                          'transition':'cut', 'source_path':page['path'], 'source_sha256':page['sha256'],
                          'focus_bounds':bounds, 'page_size':page['size'],
                          'subject':panel_subject(panel,reading.get('subjects',[])),
                          'context':panel_context(panel),
                          'action':bool(re.search(
                              r'\b(?:press|strik|smash|lung|clash|rush|scream|burst|blinding)\w*\b',
                              description)),
                          'spoken':beat.get('text','')})
            report.append({'page':beat['page_id'], 'panel':panel['id'], 'start_frame':start, 'end_frame':end,
                           'beat':beat['id'], 'sync':anchor, 'entry':'open', 'layout':'intact page'})
    if not shots or shots[0]['start'] != 0 or any(a['end'] != b['start'] for a,b in zip(shots, shots[1:])):
        raise MediaBlocked('Page direction did not cover the narration continuously.')
    required = {panel['id'] for panels in assignments.values() for panel in panels}
    shown = {row['panel'] for row in report}
    camera={'version':'page-direction-v5', 'config':config, 'shots':shots, 'duration':timing['cues'][-1]['end'],
            'panel_direction':report}
    if scene_level:
        scene_camera(camera,pages,draft['beats'])
    else:
        group_panels(shots, report)
        share_fast_transfers(shots, report)
        connect_shots(shots, report)
    return camera, {'in_frame':len(shown), 'known':len(required), 'cited_and_context':True}
