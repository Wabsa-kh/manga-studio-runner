"""Preview and permanently clear only already-trashed Studio working files."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import configparser
import hashlib
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import time

import requests

from drive_retention import PRIVATE
from hosted_job import DriveQueue


API = "https://www.googleapis.com/drive/v3/files"
FOLDER = "application/vnd.google-apps.folder"
WORKING = {"objects": "", "renders": ".mp4", "speech": ".wav"}
FIELDS = "id,name,size,parents,mimeType,trashed,explicitlyTrashed,ownedByMe,capabilities(canDelete)"


def provider_reason(response):
    try:
        errors=response.json().get("error",{}).get("errors",[])
        known={"rateLimitExceeded","userRateLimitExceeded","dailyLimitExceeded","quotaExceeded",
               "insufficientPermissions","forbidden","accessNotConfigured"}
        return next((item.get("reason") for item in errors if item.get("reason") in known),"")
    except (ValueError,AttributeError):
        return ""


def call(client, method, url, **options):
    for delay in (0,2,5,12):
        if delay:
            time.sleep(delay)
        response=client.request(method,url,**options)
        if response.status_code not in (429,500,502,503,504) and provider_reason(response) not in {
            "rateLimitExceeded","userRateLimitExceeded",
        }:
            return response
    return response


def entries(client, query):
    args = {"q":query, "fields":f"nextPageToken,files({FIELDS})", "pageSize":1000}
    while True:
        response = call(client,"GET",API,params=args,timeout=25)
        response.raise_for_status()
        page = response.json()
        yield from page.get("files",[])
        if not page.get("nextPageToken"):
            return
        args["pageToken"] = page["nextPageToken"]


def metadata(client, identifier):
    if not re.fullmatch(r"[A-Za-z0-9_-]+",identifier):
        raise ValueError("Unexpected Drive object ID.")
    response=call(client,"GET",f"{API}/{identifier}",params={"fields":FIELDS},timeout=20)
    if response.status_code == 404:
        return {}
    response.raise_for_status()
    return response.json()


def studio_account(settings, folder):
    remote=settings["remote"]
    connection=DriveQueue(folder,Path(settings["config"]).read_text(encoding="utf-8-sig"),remote)
    connection.refresh_access_token()
    capacity=json.loads(connection.run("about",remote,"--json"))
    parser=configparser.ConfigParser(interpolation=None)
    parser.read(connection.config,encoding="utf-8")
    access=json.loads(parser[remote.removesuffix(":")]["token"])["access_token"]
    client=requests.Session()
    client.headers["Authorization"]="Bearer "+access
    return client,capacity


def candidate_rows(client):
    roots=list(entries(client,f"'root' in parents and name='manga-studio-vnext' and trashed=false and mimeType='{FOLDER}'"))
    if len(roots)!=1:
        return []
    root=roots[0]["id"]
    working={row["id"]:row["name"] for row in entries(client,f"'{root}' in parents and trashed=false and mimeType='{FOLDER}'")
             if row["name"] in WORKING}
    prefixes={}
    for folder,bucket in working.items():
        for shard in entries(client,f"'{folder}' in parents and trashed=false and mimeType='{FOLDER}'"):
            if re.fullmatch(r"[a-f0-9]{2}",shard['name']):
                prefixes[shard['id']]=(bucket,shard['name'])
    selected=[]
    for row in entries(client,"trashed=true and 'me' in owners"):
        parents=row.get('parents',[])
        name=row.get('name','')
        if (len(parents)!=1 or not row.get('explicitlyTrashed') or not row.get('ownedByMe')
                or not row.get('capabilities',{}).get('canDelete') or not row.get('size')
                or not re.fullmatch(r"[0-9a-f]{62,64}(?:\.mp4|\.wav)?",name)):
            continue
        parent=parents[0]
        if parent not in prefixes:
            continue
        bucket,shard=prefixes[parent]
        pattern=r"[a-f0-9]{62}" if bucket=="objects" else shard+r"[a-f0-9]{62}"+re.escape(WORKING[bucket])
        if re.fullmatch(pattern,name):
            selected.append({"id":row["id"],"name":name,"parent":parent,"bytes":int(row["size"])})
    return sorted(selected,key=lambda row:row["id"])


def purge(client, rows):
    count=0
    for row in rows:
        current=metadata(client,row["id"])
        if not current:
            continue
        if (current.get('name')!=row['name'] or current.get('parents')!=[row['parent']]
                or not current.get('trashed') or not current.get('explicitlyTrashed')
                or not current.get('ownedByMe') or not current.get('capabilities',{}).get('canDelete')):
            raise ValueError("Drive Trash changed during cleanup. Preview again.")
        response=call(client,"DELETE",f"{API}/{row['id']}",timeout=25)
        if response.status_code not in (204,404):
            response.raise_for_status()
            raise ValueError("Drive did not confirm deletion.")
        count+=1
    return count


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("slots",nargs="+",type=int,choices=range(2,9))
    parser.add_argument("--apply",metavar="PLAN")
    args=parser.parse_args()
    config=json.loads((PRIVATE/"connections.json").read_text(encoding="utf-8-sig"))["drives"]
    def audit(slot):
        with TemporaryDirectory(prefix="studio-trash-") as temp:
            client,capacity=studio_account(config[str(slot)],Path(temp))
            with client:
                rows=candidate_rows(client)
                key=hashlib.sha256(json.dumps([slot,rows],sort_keys=True).encode()).hexdigest()[:16]
                report={"drive":slot,"count":len(rows),"bytes":sum(row["bytes"] for row in rows),
                        "free_before":capacity.get("free"),"total_trashed":capacity.get("trashed"),"plan":key}
                if args.apply==key:
                    report["deleted"]=purge(client,rows)
                return report
    if args.apply and len(set(args.slots))!=1:
        parser.error("Apply one Drive plan at a time.")
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            for report in pool.map(audit,sorted(set(args.slots))):
                print(json.dumps(report),flush=True)
                if args.apply and "deleted" not in report:
                    raise ValueError("The approved plan changed. No files were removed.")
    except requests.HTTPError as error:
        reason=provider_reason(error.response) or "request rejected"
        raise SystemExit(f"Google Drive HTTP {error.response.status_code} ({reason}). Preview again before retrying.") from None


if __name__=="__main__":
    main()
