"""Freeze contiguous video parts from accepted, ordered script receipts."""
import argparse
import hashlib
import json
import math
from pathlib import Path

MAX_PART_UNITS = 100

def duration(unit, wpm):
    seconds=unit.get("duration_seconds")
    if seconds is None:
        words=unit.get("words",0)
        seconds=60*words/wpm
    if not isinstance(seconds,(int,float)) or not math.isfinite(seconds) or seconds<=0:
        raise ValueError("Every accepted unit needs a positive duration or word count.")
    return seconds

def plan_parts(units, *, minimum=45, maximum=60, wpm=207, complete=False, frozen=()):
    if not 0<minimum<=maximum or not math.isfinite(wpm) or wpm<=0:
        raise ValueError("Part duration and speaking pace must be positive.")
    keys=[unit["id"] for unit in units]
    if len(keys)!=len(set(keys)):
        raise ValueError("Script units must have unique IDs.")
    output=list(frozen)
    cursor=0
    for part in frozen:
        prior=[(item["id"],item["text_sha256"]) for item in part["units"]]
        available=[(item["id"],item["text_sha256"]) for item in units[cursor:cursor+len(prior)]]
        if prior!=available:
            raise ValueError("An input in a frozen part changed. Create an explicit revision.")
        cursor+=len(prior)
    low,high=minimum*60,maximum*60
    while cursor<len(units):
        next_units=units[cursor:]
        durations=[duration(unit,wpm) for unit in next_units]
        total=sum(durations)
        if not complete and total<=high and len(next_units)<=MAX_PART_UNITS:
            break
        accumulated=0
        candidates=[]
        for i,(unit,seconds) in enumerate(zip(next_units[:MAX_PART_UNITS],durations),1):
            accumulated+=seconds
            if accumulated>high:
                if not candidates:candidates=[(0,max(1,i-1))]
                break
            if accumulated>=low:
                boundary=unit.get("boundary",{}).get("score",2)
                gap=abs(accumulated-(low+high)/2)/(high-low or 1)
                tail=total-accumulated
                short_tail=complete and 0<tail<low
                candidates.append(((not short_tail,2*boundary-gap),i))
        if complete and total<=high and len(next_units)<=MAX_PART_UNITS:
            cut=len(next_units)
        elif candidates:
            cut=max(candidates)[1]
        elif len(next_units)>MAX_PART_UNITS:
            cut=MAX_PART_UNITS
        else:
            break
        selected=next_units[:cut]
        seconds=sum(durations[:cut])
        ordered=[{"id":unit["id"],"text_sha256":unit["text_sha256"],"chapters":unit.get("chapters",[])}
                 for unit in selected]
        part={"id":f"part-{len(output)+1:03}","units":ordered,"duration_seconds":round(seconds,3),
              "duration_basis":"measured" if all("duration_seconds" in unit for unit in selected) else "estimated",
              "target_minutes":[minimum,maximum],
              "duration_exception": "short_remaining_or_boundary" if seconds<low else ("single_unit_over_target" if seconds>high else None)}
        part["scope_hash"]=hashlib.sha256(json.dumps(part,sort_keys=True).encode()).hexdigest()
        output.append(part)
        cursor+=cut
    return {"parts":output,"unassigned_units":keys[cursor:]}

if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("receipts",type=Path,help="JSON list of accepted ordered unit receipts")
    parser.add_argument("--complete",action="store_true")
    parser.add_argument("--frozen",type=Path)
    parser.add_argument("--minimum-minutes",type=float,default=45)
    parser.add_argument("--maximum-minutes",type=float,default=60)
    parser.add_argument("--words-per-minute",type=float,default=207)
    args=parser.parse_args()
    prior=json.loads(args.frozen.read_text(encoding="utf-8-sig"))["parts"] if args.frozen else []
    print(json.dumps(plan_parts(
        json.loads(args.receipts.read_text(encoding="utf-8-sig")),complete=args.complete,frozen=prior,
        minimum=args.minimum_minutes,maximum=args.maximum_minutes,wpm=args.words_per_minute,
    ),indent=2))
